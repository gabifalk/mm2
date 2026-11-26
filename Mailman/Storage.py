# Copyright (C) 2026 by the Free Software Foundation, Inc.
#
# This program is free software; you can redistribute it and/or
# modify it under the terms of the GNU General Public License
# as published by the Free Software Foundation; either version 2
# of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301, USA.

"""Read and write the pickle and marshal data of Python 2.

Mailman 2.1 keeps its state in files written by Python 2's cPickle and
marshal.  Python 3 must read all of them, and what it writes must load
in an unmodified Mailman 2.1 on Python 2.7 as the values Mailman itself
would have stored.  Python 3's own modules cannot do this: its unpickler
merges Python 2's str and unicode (or, with encoding='bytes', makes
attribute names bytes), its pickler cannot write classic instances and
writes bytes through _codecs.encode, and its marshal cannot read
Python 2's interned string references ('R').

This module works on a "raw" form in which the Python 2 types stay apart:

    Python 2                Python 3 raw form
    str                     bytes
    unicode                 str
    int, long               int (at most MAX_INT_BITS bits)
    bool, float, None       bool, float, None
    tuple, list, dict       tuple, list, dict
    classic instance        Instance(module, name, state)

Only the classes in WHITELIST are accepted and none is ever imported, so
a pickle cannot run code.  Before unpickling, the opcodes are prescanned
so that corrupt memo indices or frame lengths cannot make Python 3's
unpickler allocate huge amounts of memory.  Whatever cannot be read
raises CorruptDataError.
"""

from __future__ import annotations

import binascii
import codecs
import io
import marshal
import pickle
import pickletools
import random
import re
import reprlib
import struct
from collections.abc import (
    Buffer, Callable, Iterable, Iterator, Mapping, Sequence)
from typing import IO, TYPE_CHECKING, Any, NoReturn

if TYPE_CHECKING:
    import email.message

    from Mailman.Bouncer import _BounceInfo
    from Mailman.MailList import MailList
    from Mailman.Message import Message
    from Mailman.UserDesc import UserDesc

__all__ = [
    'CorruptDataError', 'Instance', 'MAX_DEPTH', 'MAX_INT_BITS',
    'WHITELIST', 'dump_marshal', 'dump_pickle', 'dumps_marshal',
    'dumps_pickle', 'load_marshal', 'load_pickle', 'load_pickles',
    'loads_marshal', 'loads_pickle',
    'message_from_raw', 'message_to_raw',
]

# Deepest container nesting read or written; Python 2 itself could not
# write much deeper (recursion limit).
MAX_DEPTH = 1000

# Largest int read or written, in bits: keeps the decimal form protocols
# 0 and 1 use far below Python 3's int/str conversion limit.
MAX_INT_BITS = 1024


def _email_classes() -> list[tuple[str, str]]:
    # Classes of pickled messages: email 2.5/3.0 use capitalised modules
    # (email.Message, email.Errors), email 4 lower-case ones; pickles name
    # the defining module, so email 4's capitalised aliases never occur.
    names = [
        ('email.Message', 'Message'),
        ('email.Header', 'Header'),
        ('email.Charset', 'Charset'),
        ('email.message', 'Message'),
        ('email.header', 'Header'),
        ('email.charset', 'Charset'),
    ]
    for cls in ('Base', 'NonMultipart', 'Multipart', 'Text', 'Message',
                'Image', 'Audio'):
        names.append(('email.MIME' + cls, 'MIME' + cls))
        names.append(('email.mime.' + cls.lower(), 'MIME' + cls))
    names.append(('email.mime.application', 'MIMEApplication'))
    for defect in ('MessageDefect', 'NoBoundaryInMultipartDefect',
                   'StartBoundaryNotFoundDefect',
                   'FirstHeaderLineIsContinuationDefect',
                   'MisplacedEnvelopeHeaderDefect', 'MalformedHeaderDefect',
                   'MultipartInvariantViolationDefect'):
        names.append(('email.Errors', defect))
        names.append(('email.errors', defect))
    return names


# The (module, name) of every class whose instances may be read and
# written: all classic classes without __getinitargs__, pickled as the
# class plus a state dict.  Message and Article have a __setstate__ that
# callers converting the raw form must emulate.
WHITELIST = frozenset([
    ('Mailman.Bouncer', '_BounceInfo'),             # config.pck
    ('Mailman.UserDesc', 'UserDesc'),               # pending.pck
    ('Mailman.Message', 'Message'),                 # messages
    ('Mailman.Message', 'UserNotification'),
    ('Mailman.Message', 'OwnerNotification'),
    ('Mailman.Archiver.HyperArch', 'Article'),      # archive databases
] + _email_classes())


class CorruptDataError(Exception):
    """The data is not a pickle or marshal blob that can be read."""


class Instance:
    """Stands in for an instance of a Python 2 class in the raw form.

    state is normally a dict of attributes (names as str), but as read
    from a pickle it may be anything: callers must check it.  Do not
    compare untrusted values structurally: shared subvalues can make
    __eq__ exponential in depth.
    """

    __slots__ = ('module', 'name', 'state')

    def __init__(self, module: str, name: str, state: Any) -> None:
        self.module = module
        self.name = name
        self.state = state

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Instance):
            return NotImplemented
        return ((self.module, self.name, self.state)
                == (other.module, other.name, other.state))

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return 'Instance(%r, %r, %r)' % (self.module, self.name, self.state)

    def __reduce__(self) -> tuple[type[Instance], tuple[str, str, Any]]:
        # Keep copy/deepcopy away from __setstate__, which is for BUILD.
        return (Instance, (self.module, self.name, self.state))

    def __setstate__(self, state: Any) -> None:
        # BUILD: merge a dict into the attributes as Python 2 does for a
        # classic instance; keep anything else as the state.
        if type(state) is not dict:
            self.state = state
            return
        names: dict[str, Any] = {}
        for key, value in state.items():
            if type(key) is not bytes:
                raise pickle.UnpicklingError(
                    'attribute name %s of %s.%s is not a str'
                    % (_short(key), self.module, self.name))
            try:
                names[key.decode('ascii')] = value
            except UnicodeDecodeError:
                raise pickle.UnpicklingError(
                    'attribute name %s of %s.%s is not ASCII'
                    % (_short(key), self.module, self.name)) from None
        if type(self.state) is dict:
            self.state.update(names)
        else:
            self.state = names


class Unicode(str):
    """A str to be pickled as a Python 2 unicode, lone surrogates included.

    A plain str with surrogates is refused, since a surrogate normally
    stands for an undecodable byte (surrogateescape).  But Python 2
    unicode can hold lone surrogates (Utils.canonstr('&#55357;')); wrap
    such text in Unicode to write it as cPickle did.  Not for marshal.
    """

    __slots__ = ()


class _Global:
    # find_class's stand-in for a whitelisted class: INST, OBJ and REDUCE
    # call it; not a type, so NEWOBJ refuses it.

    __slots__ = ('_module', '_name')

    def __init__(self, module: str, name: str) -> None:
        self._module = module
        self._name = name

    def __call__(self, *args: Any) -> Instance:
        if args:
            raise pickle.UnpicklingError(
                '%s.%s called with arguments' % (self._module, self._name))
        return Instance(self._module, self._name, {})

    def __setstate__(self, state: Any) -> NoReturn:
        raise pickle.UnpicklingError(
            'BUILD on the class %s.%s' % (self._module, self._name))


class _Unpickler(pickle.Unpickler):
    def __init__(self, fp: IO[bytes]) -> None:
        super().__init__(fp, fix_imports=False, encoding='bytes')

    def find_class(self, module: str, name: str) -> _Global:
        if (module, name) in WHITELIST:
            return _Global(module, name)
        raise pickle.UnpicklingError(
            'global %s.%s is not allowed' % (module, name))


_repr = reprlib.Repr()
_repr.maxstring = _repr.maxother = 40


def _short(value: Any) -> str:
    # For error messages; repr() of a huge int would raise.
    if type(value) is int and value.bit_length() > 64:
        return '<int of %d bits>' % value.bit_length()
    try:
        return _repr.repr(value)
    except Exception:
        return '<%s>' % type(value).__name__


def _as_bytes(data: Buffer) -> bytes:
    if type(data) is bytes:
        return data
    return memoryview(data).tobytes()


def _py2_key(key: Any) -> Any:
    # A dict key as Python 2 compares it: an ASCII str equals the
    # unicode of the same characters, also inside tuples.
    t = type(key)
    if t is bytes:
        try:
            return key.decode('ascii')
        except UnicodeDecodeError:
            return key
    if t is tuple:
        return tuple(map(_py2_key, key))
    return key


_SCALARS = frozenset([type(None), bool, int, float, bytes, str, Unicode])


class _Frame:
    # children of a dict are key, value, key, value, ...; height is that
    # of the tallest child container done so far.
    __slots__ = ('obj', 'kind', 'children', 'i', 'n', 'height')

    def __init__(self, obj: Any, kind: type, children: Sequence[Any]
                 ) -> None:
        self.obj = obj
        self.kind = kind
        self.children = children
        self.i = 0
        self.n = len(children)
        self.height = 0


class _Walker:
    """Checks a raw value without recursion, visiting each container once.

    Shared containers count towards MAX_DEPTH wherever they occur.
    for_writing adds the Python 2 writability checks and raises
    TypeError/ValueError instead of CorruptDataError.  _Pickler writes
    through the hooks at the end.
    """

    frames: list[_Frame]
    active: set[int]
    heights: dict[int, int]

    def __init__(self, for_writing: bool, instances: bool = True) -> None:
        self.for_writing = for_writing
        self.instances = instances

    def fail(self, exc: type[Exception] | None, message: str) -> NoReturn:
        message = '%s at %s' % (message, self.where())
        if self.for_writing:
            assert exc is not None
            raise exc(message)
        raise CorruptDataError(message)

    def where(self) -> str:
        steps = ['value']
        for f in self.frames:
            c = f.i - 1
            if f.kind is dict:
                key = _short(f.children[c - c % 2])
                steps.append(('[%s]' if c % 2 else '<key %s>') % key)
            elif f.kind is Instance:
                steps.append('.state')
            else:
                steps.append('[%d]' % c)
        return ''.join(steps)

    def walk(self, value: Any) -> None:
        frames: list[_Frame] = []
        self.frames = frames
        self.active = set()     # ids of the containers being walked
        self.heights = {}       # id -> height of a container done
        self.enter(value)
        while frames:
            f = frames[-1]
            self.step(f)
            if f.i < f.n:
                f.i += 1
                self.enter(f.children[f.i - 1])
                continue
            frames.pop()
            oid = id(f.obj)
            self.active.discard(oid)
            height = self.heights[oid] = f.height + 1
            self.closed(f)
            if frames and frames[-1].height < height:
                frames[-1].height = height

    def enter(self, value: Any) -> None:
        t = type(value)
        if t in _SCALARS:
            if t is Unicode and not self.instances:
                self.fail(TypeError, 'cannot store a Unicode in marshal '
                          'data')
            self.scalar(value, t)
            return
        oid = id(value)
        frames = self.frames
        if oid in self.active:
            self.fail(ValueError, 'value that contains itself')
        height = self.heights.get(oid)
        if height is not None:
            if len(frames) + height > MAX_DEPTH:
                self.fail(ValueError, 'nested deeper than %d levels'
                          % MAX_DEPTH)
            if frames and frames[-1].height < height:
                frames[-1].height = height
            self.shared(value)
            return
        if len(frames) >= MAX_DEPTH:
            self.fail(ValueError, 'nested deeper than %d levels' % MAX_DEPTH)
        if t is list or t is tuple:
            f = _Frame(value, t, value)
        elif t is dict:
            if self.for_writing and len(value) > 1:
                self.check_keys(value)
            f = _Frame(value, dict, [x for kv in value.items() for x in kv])
        elif t is Instance and self.instances:
            f = _Frame(value, Instance, [self.state_of(value)])
        else:
            self.refuse(value, t)
        self.opened(f)
        frames.append(f)
        self.active.add(oid)

    def refuse(self, value: Any, t: type) -> NoReturn:
        if not self.for_writing:
            if t is _Global:
                what = 'a class object'
            else:
                what = 'a %s' % t.__name__
            self.fail(None, '%s, which Python 2 does not store,' % what)
        if t is Instance:
            what = 'an Instance (marshal has no instances)'
        else:
            what = 'a %s' % t.__name__
        self.fail(TypeError, 'cannot store %s for Python 2' % what)

    def check_int(self, value: int) -> None:
        if value.bit_length() > MAX_INT_BITS:
            self.fail(ValueError, 'int of %d bits (more than %d)'
                      % (value.bit_length(), MAX_INT_BITS))

    def check_str(self, value: str) -> bytes:
        try:
            return value.encode('utf-8')
        except UnicodeEncodeError:
            self.fail(TypeError, 'str %s with surrogates (bytes that did '
                      'not decode?)' % _short(value))

    def check_keys(self, value: dict[Any, Any]) -> None:
        try:
            merged = len(set(map(_py2_key, value))) < len(value)
        except RecursionError:
            self.fail(ValueError, 'dict key nested too deeply')
        if merged:
            self.fail(ValueError, 'dict keys that are equal in Python 2 '
                      '(str and unicode)')

    def state_of(self, inst: Instance) -> Any:
        if not self.for_writing:
            return inst.state
        if (inst.module, inst.name) not in WHITELIST:
            self.fail(TypeError, 'Instance of %s.%s, which is not in '
                      'WHITELIST,' % (inst.module, inst.name))
        state = inst.state
        if type(state) is not dict:
            self.fail(TypeError, 'Instance state %s that is not a dict'
                      % _short(state))
        for k in state:
            if type(k) is not str or not k.isascii():
                self.fail(TypeError, 'attribute name %s that is not an '
                          'ASCII str' % _short(k))
        return state

    # Hooks for the pickler.

    def scalar(self, value: Any, t: type) -> None:
        if t is int:
            self.check_int(value)
        elif t is str and self.for_writing:
            self.check_str(value)

    def opened(self, frame: _Frame) -> None:
        pass

    def step(self, frame: _Frame) -> None:
        pass

    def closed(self, frame: _Frame) -> None:
        pass

    def shared(self, value: Any) -> None:
        pass


# Reading pickles

_PUTS = frozenset(['PUT', 'BINPUT', 'LONG_BINPUT'])
_GETS = frozenset(['GET', 'BINGET', 'LONG_BINGET'])


def _prescan(data: bytes, start: int) -> int:
    """Return the end of the pickle in data that begins at start.

    Python 3's unpickler grows its memo to the largest PUT index and
    trusts frame lengths, so a few corrupt bytes could make it allocate
    gigabytes; refuse PUT indices beyond the opcode count, GETs of unset
    indices and frames longer than the data.
    """
    fp = io.BytesIO(data)
    fp.seek(start)
    memo: set[int] = set()
    count = 0
    arg: Any        # an int for the opcodes looked at
    pos: Any
    try:
        for op, arg, pos in pickletools.genops(fp):
            count += 1
            name = op.name
            if name in _PUTS:
                if not 0 <= arg <= count:
                    raise CorruptDataError('memo index %d at %d' % (arg, pos))
                memo.add(arg)
            elif name == 'MEMOIZE':
                memo.add(len(memo))
            elif name in _GETS:
                if arg not in memo:
                    raise CorruptDataError('memo index %d not set at %d'
                                           % (arg, pos))
            elif name == 'FRAME':
                if arg > len(data) - fp.tell():
                    raise CorruptDataError('frame of %d bytes at %d'
                                           % (arg, pos))
    except CorruptDataError:
        raise
    except Exception as e:
        raise CorruptDataError('cannot read the pickle: %s: %s'
                               % (e.__class__.__name__, e)) from e
    return fp.tell()


def _load(data: bytes, start: int) -> tuple[Any, int]:
    end = _prescan(data, start)
    fp = io.BytesIO(data)
    fp.seek(start)
    try:
        value = _Unpickler(fp).load()
        if fp.tell() != end:
            raise CorruptDataError('the pickle ends at %d, not at %d'
                                   % (fp.tell(), end))
        _Walker(for_writing=False).walk(value)
    except (CorruptDataError, MemoryError):
        raise
    except Exception as e:
        raise CorruptDataError('cannot read the pickle: %s: %s'
                               % (e.__class__.__name__, e)) from e
    return value, end


def loads_pickle(data: Buffer) -> Any:
    """Return the value of the one pickle in data (bytes-like), in the
    raw form.

    Any protocol is read as far as the values fit the raw form.  Raises
    CorruptDataError for anything that cannot be read, including
    trailing data; a MemoryError is raised as it is.
    """
    data = _as_bytes(data)
    value, end = _load(data, 0)
    if end != len(data):
        raise CorruptDataError('%d bytes after the pickle'
                               % (len(data) - end))
    return value


def load_pickle(fp: IO[bytes]) -> Any:
    """Read one pickle from the seekable binary file fp, as loads_pickle(),
    leaving fp at the end of the pickle (queue entries hold two).

    Each call reads the whole rest of the file: use load_pickles() for a
    stream of many pickles.
    """
    start = fp.tell()
    data = _as_bytes(fp.read())
    value, end = _load(data, 0)
    fp.seek(start + end)
    return value


def load_pickles(fp: IO[bytes]) -> Iterator[Any]:
    """Read the rest of the binary file fp now and return an iterator over
    the raw values of the pickles in it (bounce events are such a stream).
    """
    return _iter_pickles(_as_bytes(fp.read()))


def _iter_pickles(data: bytes) -> Iterator[Any]:
    start = 0
    while start < len(data):
        value, start = _load(data, start)
        yield value


# Writing pickles

def _repr_str(data: bytes) -> bytes:
    # Python 2's repr() of a str, as protocol 0 writes it after 'S'.
    quote = b"'"
    if b"'" in data and b'"' not in data:
        quote = b'"'
    table = _REPR_TABLES[quote]
    return quote + b''.join([table[c] for c in data]) + quote


def _repr_table(quote: bytes) -> list[bytes]:
    table = []
    for c in range(256):
        b = bytes([c])
        if b == quote or b == b'\\':
            table.append(b'\\' + b)
        elif b == b'\t':
            table.append(b'\\t')
        elif b == b'\n':
            table.append(b'\\n')
        elif b == b'\r':
            table.append(b'\\r')
        elif c < 32 or c >= 127:
            table.append(b'\\x%02x' % c)
        else:
            table.append(b)
    return table


_REPR_TABLES = {q: _repr_table(q) for q in (b"'", b'"')}


def _raw_unicode_escape(text: str) -> bytes:
    # As cPickle protocol 0: backslash and newline escaped too.
    return (text.replace('\\', '\\u005c').replace('\n', '\\u000a')
            .encode('raw_unicode_escape'))


_pack_i = struct.Struct('<i').pack
_pack_I = struct.Struct('<I').pack
_pack_H = struct.Struct('<H').pack
_pack_d = struct.Struct('>d').pack


# Shorter strings are not memoised: beyond 255 memo entries each PUT and
# GET costs 5 bytes.  8 shares addresses and header names but not
# language codes and flags (measured on a 100,000-member list).
_MIN_SHARED = 8


class _Pickler(_Walker):
    """Writes a raw value with the opcodes of Python 2.7's cPickle at
    protocol 0 or 1.

    Unlike cPickle, strings of at least _MIN_SHARED characters are
    memoised by value, not identity (Python 2 shared equal strings in
    many places, so its files mostly share them too).
    """

    def __init__(self, protocol: int) -> None:
        _Walker.__init__(self, for_writing=True)
        self.binary = protocol == 1
        self.buf = bytearray()
        self.count = 0          # memo indices handed out
        self.memo: dict[Any, int] = {}  # id or (module, name) -> index
        self.bytes_memo: dict[bytes, int] = {}  # bytes value -> index
        self.str_memo: dict[str, int] = {}  # str value -> index
        self.keep: list[Any] = []   # objects made here, alive while memoised

    def dump(self, value: Any) -> bytes:
        self.walk(value)
        self.buf += b'.'
        return bytes(self.buf)

    def put(self, key: Any, memo: dict[Any, int] | None = None) -> None:
        self.count += 1
        index = self.count
        (self.memo if memo is None else memo)[key] = index
        if not self.binary:
            self.buf += b'p%d\n' % index
        elif index < 256:
            self.buf += b'q%c' % index
        else:
            self.buf += b'r' + _pack_i(index)

    def get(self, index: int) -> None:
        if not self.binary:
            self.buf += b'g%d\n' % index
        elif index < 256:
            self.buf += b'h%c' % index
        else:
            self.buf += b'j' + _pack_i(index)

    def scalar(self, value: Any, t: type) -> None:
        buf = self.buf
        if t is bytes:
            shared = len(value) >= _MIN_SHARED
            if shared:
                index = self.bytes_memo.get(value)
                if index is not None:
                    self.get(index)
                    return
            if not self.binary:
                buf += b'S'
                buf += _repr_str(value)
                buf += b'\n'
            elif len(value) < 256:
                buf += b'U%c' % len(value)
                buf += value
            else:
                buf += b'T' + _pack_i(len(value))
                buf += value
            if shared:
                self.put(value, self.bytes_memo)
        elif t is str or t is Unicode:
            shared = len(value) >= _MIN_SHARED
            if shared:
                index = self.str_memo.get(value)
                if index is not None:
                    self.get(index)
                    return
            if t is Unicode:
                data = value.encode('utf-8', 'surrogatepass')
            else:
                data = self.check_str(value)
            if self.binary:
                buf += b'X' + _pack_I(len(data))
                buf += data
            else:
                buf += b'V'
                buf += _raw_unicode_escape(value)
                buf += b'\n'
            if shared:
                self.put(value, self.str_memo)
        elif t is int:
            self.check_int(value)
            if self.binary and 0 <= value < 256:
                buf += b'K%c' % value
            elif self.binary and 0 <= value < 65536:
                buf += b'M' + _pack_H(value)
            elif self.binary and -2**31 <= value < 2**31:
                buf += b'J' + _pack_i(value)
            elif -2**63 <= value < 2**63:
                # an int for Python 2 on a 64-bit machine (a long on 32)
                buf += b'I%d\n' % value
            else:
                buf += b'L%dL\n' % value
        elif t is float:
            if self.binary:
                buf += b'G' + _pack_d(value)
            else:
                buf += b'F%.17g\n' % value
        elif t is bool:
            buf += b'I01\n' if value else b'I00\n'
        else:
            buf += b'N'

    def state_of(self, inst: Instance) -> dict[bytes, Any]:
        # A new dict: kept alive so that no later container reuses its id.
        state = {k.encode('ascii'): v
                 for k, v in _Walker.state_of(self, inst).items()}
        self.keep.append(state)
        return state

    def opened(self, f: _Frame) -> None:
        buf = self.buf
        kind = f.kind
        if kind is list:
            buf += b']' if self.binary else b'(l'
            self.put(id(f.obj))
        elif kind is dict:
            buf += b'}' if self.binary else b'(d'
            self.put(id(f.obj))
        elif kind is tuple:
            if f.n:
                buf += b'('
            else:
                buf += b')' if self.binary else b'(t'
        else:
            # A classic instance: MARK class OBJ (protocol 1, class
            # memoised) or INST (protocol 0); BUILD comes in closed().
            inst = f.obj
            buf += b'('
            if self.binary:
                key = (inst.module, inst.name)
                if key in self.memo:
                    self.get(self.memo[key])
                else:
                    buf += b'c%s\n%s\n' % (inst.module.encode(),
                                           inst.name.encode())
                    self.put(key)
                buf += b'o'
            else:
                buf += b'i%s\n%s\n' % (inst.module.encode(),
                                       inst.name.encode())
            self.put(id(inst))

    def step(self, f: _Frame) -> None:
        # APPEND/SETITEM one by one at protocol 0; batches of up to 1000
        # at protocol 1 (a batch of one without MARK), as cPickle does.
        kind = f.kind
        if kind is list:
            i, n = f.i, f.n
            one, many = b'a', b'e'
        elif kind is dict:
            if f.i % 2:
                return
            i, n = f.i // 2, f.n // 2
            one, many = b's', b'u'
        else:
            return
        if not self.binary:
            if i:
                self.buf += one
            return
        if i:
            j = i - 1
            first = j - j % 1000
            if j == min(first + 1000, n) - 1:
                self.buf += one if j == first else many
        if i < n and i % 1000 == 0 and n - i > 1:
            self.buf += b'('

    def closed(self, f: _Frame) -> None:
        if f.kind is tuple:
            if f.n:
                self.buf += b't'
                self.put(id(f.obj))
        elif f.kind is Instance:
            self.buf += b'b'

    def shared(self, value: Any) -> None:
        index = self.memo.get(id(value))
        if index is not None:
            self.get(index)
        else:
            # the empty tuple, which is not memoised
            self.buf += b')' if self.binary else b'(t'


def dumps_pickle(value: Any, protocol: int) -> bytes:
    """Return the raw value pickled for Python 2 at protocol 0 or 1.

    Only the exact raw-form types are accepted (no subclasses except
    Unicode).  Raises ValueError for a value that contains itself, is
    too deep, has a too large int or dict keys that Python 2 would merge
    (b'a' and 'a'); TypeError for other types, a str with surrogates,
    or an Instance outside WHITELIST or with a bad state.
    """
    if type(protocol) is not int or protocol not in (0, 1):
        raise ValueError('pickle protocol %r: only 0 and 1 are written'
                         % (protocol,))
    return _Pickler(protocol).dump(value)


def dump_pickle(value: Any, fp: IO[bytes], protocol: int) -> None:
    fp.write(dumps_pickle(value, protocol))


# Marshal

# The most 15-bit digits a long of MAX_INT_BITS bits has.
_MAX_LONG_DIGITS = -(-MAX_INT_BITS // 15)


class _MarshalReader:
    """Python 2's marshal format, versions 0 to 2, for the types Mailman
    stores; code objects and the rest are refused.  Nothing is
    allocated from a length before the data for it has been seen.
    """

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0
        self.interned: list[bytes] = []

    def read(self, n: int) -> bytes:
        if n < 0 or self.pos + n > len(self.data):
            raise CorruptDataError('marshal data truncated at %d'
                                   % self.pos)
        data = self.data[self.pos:self.pos + n]
        self.pos += n
        return data

    def int32(self) -> int:
        return struct.unpack('<i', self.read(4))[0]

    def count(self) -> int:
        n = self.int32()
        if n < 0:
            raise CorruptDataError('negative length at %d' % (self.pos - 4))
        return n

    def scalar(self, code: bytes) -> Any:
        if code == b'N':
            return None
        if code == b'T':
            return True
        if code == b'F':
            return False
        if code == b'i':
            return self.int32()
        if code == b'I':
            return struct.unpack('<q', self.read(8))[0]
        if code == b'l':
            n = self.int32()
            if abs(n) > _MAX_LONG_DIGITS:
                raise CorruptDataError('long of %d digits (more than %d '
                                       'bits)' % (abs(n), MAX_INT_BITS))
            digits = self.read(2 * abs(n))
            value: Any = 0
            for i in range(abs(n) - 1, -1, -1):
                digit = digits[2 * i] | digits[2 * i + 1] << 8
                if digit >= 1 << 15:
                    raise CorruptDataError('bad digit in long')
                value = value << 15 | digit
            if value.bit_length() > MAX_INT_BITS:
                raise CorruptDataError('long of more than %d bits'
                                       % MAX_INT_BITS)
            return -value if n < 0 else value
        if code == b'f':
            text = self.read(self.read(1)[0])
            try:
                return float(text.decode('ascii'))
            except ValueError:
                raise CorruptDataError('bad float %r' % text) from None
        if code == b'g':
            return struct.unpack('<d', self.read(8))[0]
        if code == b's':
            return self.read(self.count())
        if code == b't':
            value = self.read(self.count())
            self.interned.append(value)
            return value
        if code == b'R':
            index = self.int32()
            if not 0 <= index < len(self.interned):
                raise CorruptDataError('bad string reference %d' % index)
            return self.interned[index]
        if code == b'u':
            try:
                return self.read(self.count()).decode('utf-8',
                                                      'surrogatepass')
            except UnicodeDecodeError as e:
                raise CorruptDataError('bad unicode: %s' % e) from e
        if code == b'c':
            raise CorruptDataError('code objects are not read')
        raise CorruptDataError('unknown or unsupported marshal type %r at %d'
                               % (code, self.pos - 1))

    def load(self) -> Any:
        # Frames: (kind, items, count) or (dict, dict, [pending key]).
        stack: list[Any] = []
        while True:
            code = self.read(1)
            if code in b'([{':
                if len(stack) >= MAX_DEPTH:
                    raise CorruptDataError('nested deeper than %d levels'
                                           % MAX_DEPTH)
                if code == b'{':
                    stack.append((dict, {}, [_NO_KEY]))
                    continue
                n = self.count()
                kind = tuple if code == b'(' else list
                if n:
                    stack.append((kind, [], n))
                    continue
                value: Any = kind()
            elif code == b'0':
                if not stack or stack[-1][0] is not dict \
                        or stack[-1][2][0] is not _NO_KEY:
                    raise CorruptDataError('unexpected NULL at %d'
                                           % (self.pos - 1))
                value = stack.pop()[1]
            else:
                value = self.scalar(code)
            while stack:
                kind, items, extra = stack[-1]
                if kind is dict:
                    if extra[0] is _NO_KEY:
                        try:
                            hash(value)
                        except TypeError:
                            raise CorruptDataError(
                                'unhashable dict key') from None
                        extra[0] = value
                    else:
                        items[extra[0]] = value
                        extra[0] = _NO_KEY
                    break
                items.append(value)
                if len(items) < extra:
                    break
                stack.pop()
                value = kind(items)
            else:
                return value


_NO_KEY: Any = object()


def loads_marshal(data: Buffer) -> Any:
    """Return the raw value of the Python 2 marshal blob data (bytes-like,
    version 0 to 2).  Raises CorruptDataError if it cannot be read.
    """
    reader = _MarshalReader(_as_bytes(data))
    value = reader.load()
    if reader.pos != len(reader.data):
        raise CorruptDataError('%d bytes after the marshal data'
                               % (len(reader.data) - reader.pos))
    return value


def load_marshal(fp: IO[bytes]) -> Any:
    return loads_marshal(fp.read())


def dumps_marshal(value: Any) -> bytes:
    """Return the raw value (without Instances) marshalled for Python 2.

    Python 3's marshal at version 2 is what Python 2.7 writes, except
    for interning.  Raises as dumps_pickle() does.
    """
    _Walker(for_writing=True, instances=False).walk(value)
    return marshal.dumps(value, 2)


def dump_marshal(value: Any, fp: IO[bytes]) -> None:
    fp.write(dumps_marshal(value))


# Messages
#
# Pickled message objects (queue entries, held messages, bounce probes)
# hold the internals of Python 2's email package (2.5, 3.0 or 4), which
# Python 3's cannot rebuild faithfully (its Header folds differently).
# So the state is flattened to the text Python 2.7's generator, as
# Mailman used it, would have written, and that text is parsed.

def message_from_raw(obj: Any) -> Message:
    """Return the Mailman.Message.Message for a stored message in the raw
    form: its text (bytes) or an Instance of a message class.

    The notification class and its recips and _sender are kept.
    Unknown attributes (a site's handler may have added some) are
    dropped and logged, as Python 2 wrote the text without them.
    Raises CorruptDataError for anything Python 2 could not have
    stored or flattened.
    """
    if type(obj) is not bytes and not (isinstance(obj, Instance)
                                       and _is_message(obj)):
        raise CorruptDataError('not a stored message: %s' % _short(obj))
    try:
        if type(obj) is bytes:
            return _parse(obj)
        assert isinstance(obj, Instance)
        top = _Py2Message(obj, _MessageContext())
        msg = _parse(_flatten(top))
    except RecursionError as e:
        raise CorruptDataError('message parts nested too deeply for the '
                               'stack') from e
    if obj.name in ('UserNotification', 'OwnerNotification'):
        from Mailman import Message
        msg.__class__ = getattr(Message, obj.name)
    msg.__dict__.update(top.extra)
    if top.context.dropped:
        from Mailman.Logging.Syslog import syslog
        syslog('error', 'stored message (%s.%s): attributes dropped: %s',
               obj.module, obj.name,
               ', '.join(sorted(set(top.context.dropped))))
    return msg


def _parse(text: bytes) -> Message:
    # The parser raises on some undecodable parameters (e.g. an RFC 2231
    # boundary in a non-ASCII charset name).
    from Mailman import Message
    try:
        return Message.message_from_bytes(text)
    except RecursionError:
        raise
    except (ValueError, LookupError) as e:
        raise CorruptDataError('cannot parse the message: %s: %s'
                               % (e.__class__.__name__, e)) from e


def message_to_raw(msg: object) -> bytes:
    """Return the text (bytes) to store for a message, as
    as_stored_bytes() makes it, also for a plain email.message.Message.
    """
    if hasattr(msg, 'as_stored_bytes'):
        return msg.as_stored_bytes()
    import email.message
    if not isinstance(msg, email.message.Message):
        raise TypeError('cannot store a %s as a message'
                        % type(msg).__name__)
    from Mailman import Message
    fp = io.StringIO()
    g = Message.Generator(fp, mangle_from_=False)
    g.policy = Message.mailman_policy
    g.flatten(msg, unixfrom=msg.get_unixfrom() is not None)
    return fp.getvalue().encode('ascii', 'surrogateescape')


_MESSAGE_MODULES = frozenset(['Mailman.Message', 'email.Message',
                              'email.message'])
_HEADER_CLASSES = frozenset([('email.Header', 'Header'),
                             ('email.header', 'Header')])
_CHARSET_CLASSES = frozenset([('email.Charset', 'Charset'),
                              ('email.charset', 'Charset')])


def _is_message(inst: Instance) -> bool:
    return ((inst.module, inst.name) in WHITELIST
            and (inst.module in _MESSAGE_MODULES
                 or inst.module.startswith(('email.MIME', 'email.mime.'))))


def _is_defect(inst: Any) -> bool:
    return (isinstance(inst, Instance)
            and (inst.module, inst.name) in WHITELIST
            and inst.module in ('email.Errors', 'email.errors'))


def _state(inst: Instance, required: Sequence[str],
           optional: Sequence[str]) -> dict[str, Any]:
    state = inst.state
    what = '%s.%s' % (inst.module, inst.name)
    if type(state) is not dict:
        raise CorruptDataError('%s with the state %s' % (what, _short(state)))
    missing = [k for k in required if k not in state]
    if missing:
        raise CorruptDataError('%s without %s' % (what, ', '.join(missing)))
    unknown = sorted(set(state) - set(required) - set(optional), key=repr)
    if unknown:
        raise CorruptDataError('%s with the unknown attributes %s'
                               % (what, ', '.join(map(_short, unknown))))
    return state


def _py2_str(value: Any) -> bytes:
    # As Python 2 wrote it: unicode only if ASCII (implicit encoding).
    if type(value) is bytes:
        return value
    if type(value) is str:
        if value.isascii():
            return value.encode('ascii')
        raise CorruptDataError('non-ASCII unicode %s that Python 2 could not '
                               'write' % _short(value))
    raise CorruptDataError('%s where Python 2 wrote a string'
                           % _short(value))


def _text(value: Any) -> str:
    if type(value) is bytes:
        return value.decode('ascii', 'surrogateescape')
    if type(value) is str:
        return value
    raise CorruptDataError('%s where a string was expected' % _short(value))


# Python 2.7 could not pickle messages nested deeper than about 197 levels.
_MAX_PARTS_DEPTH = 200

_MESSAGE_ATTRIBUTES = ('_headers', '_unixfrom', '_payload', 'preamble',
                       'epilogue')
# Of these, only _default_type (absent before email 2.2) affects the
# text; recips and _sender are carried over.
_MESSAGE_OPTIONAL = ('__version__', '_charset', '_default_type', 'defects',
                     'postamble', 'recips', '_sender')
# Refused rather than dropped: no Python 2 message had them.
_MESSAGE_RESERVED = frozenset(['policy'])


class _MessageContext:
    def __init__(self) -> None:
        self.seen: set[int] = set()
        self.dropped: list[str] = []


class _Py2Message:
    """A checked message of Python 2's email package."""

    def __init__(self, inst: Instance, context: _MessageContext,
                 depth: int = 0) -> None:
        if depth > _MAX_PARTS_DEPTH:
            raise CorruptDataError('message parts nested deeper than %d '
                                   'levels' % _MAX_PARTS_DEPTH)
        self.context = context
        seen = context.seen
        # Shared parts could make the text grow exponentially with depth.
        if id(inst) in seen:
            raise CorruptDataError('a message part occurs twice')
        seen.add(id(inst))
        state = inst.state
        if type(state) is dict:
            known = set(_MESSAGE_ATTRIBUTES) | set(_MESSAGE_OPTIONAL)
            unknown = [k for k in state if k not in known]
            for name in sorted(unknown, key=repr):
                if name in _MESSAGE_RESERVED or (
                        name.startswith('__') and name.endswith('__')):
                    raise CorruptDataError('%s.%s with the attribute %s'
                                           % (inst.module, inst.name,
                                              _short(name)))
            if unknown:
                context.dropped.extend(unknown)
                state = {k: v for k, v in state.items() if k in known}
                inst = Instance(inst.module, inst.name, state)
        state = _state(inst, _MESSAGE_ATTRIBUTES, _MESSAGE_OPTIONAL)
        headers = state['_headers']
        if type(headers) is not list:
            raise CorruptDataError('message headers %s' % _short(headers))
        self.headers: list[tuple[Any, Any]] = []
        for item in headers:
            if type(item) is not tuple or len(item) != 2:
                raise CorruptDataError('message header %s' % _short(item))
            name, value = item
            _py2_str(name)
            if isinstance(value, Instance):
                if (value.module, value.name) not in _HEADER_CLASSES:
                    raise CorruptDataError('header value %s.%s'
                                           % (value.module, value.name))
                value = _Py2Header.from_state(value)
            elif value is not None and type(value) not in (bytes, str, int,
                                                           bool):
                raise CorruptDataError('header value %s' % _short(value))
            self.headers.append((name, value))
        self.unixfrom = state['_unixfrom']
        if self.unixfrom is not None:
            _py2_str(self.unixfrom)
        payload = state['_payload']
        if isinstance(payload, Instance):
            payload = self.part(payload, context, depth)
        elif type(payload) is list:
            if id(payload) in seen:
                raise CorruptDataError('a list of message parts occurs '
                                       'twice')
            seen.add(id(payload))
            payload = [self.part(p, context, depth) for p in payload]
        elif payload is not None and type(payload) not in (bytes, str):
            raise CorruptDataError('message payload %s' % _short(payload))
        self.payload = payload
        self.default_type = state.get('_default_type', b'text/plain')
        _py2_str(self.default_type)
        self.preamble = state['preamble']
        self.epilogue = state['epilogue']
        for value in (self.preamble, self.epilogue,
                      state.get('postamble')):
            if value is not None:
                _text(value)
        # Only the type is checked: the codecs it names are not used.
        charset = state.get('_charset')
        if charset is not None and not (
                isinstance(charset, Instance)
                and (charset.module, charset.name) in _CHARSET_CLASSES):
            raise CorruptDataError('message charset %s' % _short(charset))
        defects = state.get('defects', [])
        if type(defects) is not list:
            raise CorruptDataError('message defects %s' % _short(defects))
        for defect in defects:
            if not _is_defect(defect):
                raise CorruptDataError('message defect %s' % _short(defect))
            _state(defect, (), ('line',))
        self.extra: dict[str, Any] = {}
        if 'recips' in state:
            recips = state['recips']
            if type(recips) not in (list, tuple):
                raise CorruptDataError('recips %s' % _short(recips))
            self.extra['recips'] = [_text(r) for r in recips]
        if '_sender' in state:
            self.extra['_sender'] = _text(state['_sender'])

    @staticmethod
    def part(inst: Any, context: _MessageContext, depth: int
             ) -> _Py2Message:
        if not isinstance(inst, Instance) or not _is_message(inst):
            raise CorruptDataError('message part %s' % _short(inst))
        return _Py2Message(inst, context, depth + 1)

    def handler(self) -> bytes:
        # As Python 2.7's Generator._dispatch().
        main, sub = self.content_type().split(b'/')
        specific = (main + b'_' + sub).replace(b'-', b'_')
        if specific in (b'multipart_signed', b'message_delivery_status'):
            return specific
        return main.replace(b'-', b'_')

    def flattened_parts(self) -> list[_Py2Message]:
        handler = self.handler()
        payload = self.payload
        if handler in (b'multipart', b'multipart_signed'):
            if isinstance(payload, _Py2Message):
                return [payload]
            return payload if type(payload) is list else []
        if handler == b'message_delivery_status':
            return payload if type(payload) is list else []
        if handler == b'message':
            return payload[:1] if type(payload) is list else []
        return []

    def get(self, name: bytes, failobj: Any = None) -> Any:
        name = name.lower()
        for h, v in self.headers:
            if _py2_str(h).lower() == name:
                return v
        return failobj

    def content_type(self) -> bytes:
        # Python 2.7's get_content_type(), which failed on a non-string.
        missing = object()
        value = self.get(b'content-type', missing)
        if value is missing:
            value = self.default_type
        elif type(value) not in (bytes, str):
            raise CorruptDataError('a Content-Type header %s'
                                   % _short(value))
        value = value.partition(b';' if type(value) is bytes else ';')[0]
        ctype = _py2_str(value.strip().lower())
        if ctype.count(b'/') != 1:
            return b'text/plain'
        return ctype

    def boundary(self) -> bytes | None:
        # Python 2.7's get_boundary() with collapse_rfc2231_value(), as
        # bytes.
        from email.utils import unquote
        missing = object()
        value = self._with_ctype(
            lambda helper: helper.get_param('boundary', missing))
        if value is missing:
            return None
        if type(value) is tuple:
            charset, language, text = value
            raw = _param_bytes(unquote(text))
            try:
                boundary = raw.decode(charset or 'us-ascii', 'replace')
            except (LookupError, ValueError, TypeError):
                boundary = raw.decode('us-ascii', 'replace')
            return _py2_str(boundary.rstrip())
        if type(self.get(b'content-type')) is bytes:
            return _param_bytes(unquote(value)).rstrip()
        return _py2_str(unquote(value).rstrip())

    def set_boundary(self, boundary: bytes) -> None:
        # Like Message.set_boundary(), every Content-Type header gets
        # the first one's parameters with the new boundary.
        def set_boundary(helper: email.message.Message) -> Any:
            helper.set_boundary(boundary.decode('ascii'))
            return helper.get('content-type')
        value = self._with_ctype(set_boundary)
        if type(self.get(b'content-type')) is bytes:
            value = self._encode(value)
        self.headers = [(h, value if _py2_str(h).lower() == b'content-type'
                         else v) for h, v in self.headers]

    def _with_ctype(self, function: Callable[[email.message.Message], Any]
                    ) -> Any:
        # Python 3's parameter parsing is the same as Python 2's.
        import email.errors
        import email.message
        from Mailman.Message import mailman_policy
        helper = email.message.Message(policy=mailman_policy)
        helper.set_raw('Content-Type', _text(self.get(b'content-type')))
        try:
            return function(helper)
        except (ValueError, LookupError, email.errors.MessageError) as e:
            raise CorruptDataError('cannot read the parameters of %s: %s'
                                   % (_short(self.get(b'content-type')), e)
                                   ) from e

    @staticmethod
    def _encode(value: str) -> bytes:
        try:
            return value.encode('ascii', 'surrogateescape')
        except UnicodeEncodeError:
            raise CorruptDataError('Content-Type parameter %s that is not '
                                   'text of bytes' % _short(value)) from None


def _param_bytes(text: str) -> bytes:
    # Python 3 gives %-escaped RFC 2231 bytes as Latin-1 characters.
    try:
        return text.encode('latin-1', 'surrogateescape')
    except UnicodeEncodeError:
        raise CorruptDataError('Content-Type parameter %s that is not text '
                               'of bytes' % _short(text)) from None


# Python 2.7's email.charset, quoprimime and base64mime, as far as
# Header.encode() uses them.
_QP, _BASE64, _SHORTEST = 1, 2, 3
_MISC_LEN = 7
_HEADER_QP_SAFE = frozenset(b'-abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRS'
                            b'TUVWXYZ0123456789!*+/ ')
_EMBEDDED_HEADER = re.compile(rb'\n[^ \t]+:')


def _fix_eols(s: bytes) -> bytes:
    s = re.sub(rb'(?<!\r)\n', b'\r\n', s)
    return re.sub(rb'\r(?!\n)', b'\r\n', s)


def _base64_len(s: bytes) -> int:
    groups, leftover = divmod(len(s), 3)
    return groups * 4 + (4 if leftover else 0)


def _header_quopri_len(s: bytes) -> int:
    return sum([1 if c in _HEADER_QP_SAFE else 3 for c in s])


def _max_append(lines: list[bytes], s: bytes, maxlen: int,
                extra: bytes = b'') -> None:
    if not lines:
        lines.append(s.lstrip())
    elif len(lines[-1]) + len(s) <= maxlen:
        lines[-1] += extra + s
    else:
        lines.append(s.lstrip())


def _qp_header_encode(header: bytes, charset: bytes) -> bytes:
    if not header:
        return header
    quoted: list[bytes] = []
    for c in _fix_eols(header):
        if c == 32:
            piece = b'_'
        elif c in _HEADER_QP_SAFE:
            piece = bytes([c])
        else:
            piece = b'=%02X' % c
        _max_append(quoted, piece, 100000)
    return b'\n '.join([b'=?%s?q?%s?=' % (charset, line) for line in quoted])


def _base64_header_encode(header: bytes, charset: bytes) -> bytes:
    if not header:
        return header
    header = _fix_eols(header)
    size = (76 - len(charset) - _MISC_LEN) * 3 // 4
    if not size:
        raise CorruptDataError('charset name %s too long to encode a header'
                               % _short(charset))
    lines = []
    for i in range(0, len(header), size):
        encoded = binascii.b2a_base64(header[i:i + size], newline=False)
        lines.append(b'=?%s?b?%s?=' % (charset, encoded))
    return b'\n '.join(lines)


# email's pseudo charset 8bit: Python 2 left such strings alone.
_NO_CODEC: Any = object()
# Codecs of the JapaneseCodecs and KoreanCodecs packages that early 2.1
# releases installed, mapped to Python 3's codecs of the same names.
_PACKAGE_CODECS = ('japanese.', 'korean.')


def _codec(value: Any) -> str | None:
    if value is None:
        return None
    name = _ascii_charset_name(value)
    if name.lower() == '8bit':
        return _NO_CODEC
    if name.lower().startswith(_PACKAGE_CODECS):
        name = name.split('.', 1)[1]
    try:
        codecs.lookup(name)
    except (LookupError, ValueError):
        raise CorruptDataError('unknown charset %s' % _short(name)) from None
    return name


def _py2_utf8_errors(exc: UnicodeError) -> tuple[str | bytes, int]:
    # Python 2's UTF-8 codec took encoded surrogates for characters and
    # wrote lone surrogates; anything else that does not decode becomes
    # U+FFFD, as with 'replace'.
    if isinstance(exc, UnicodeDecodeError):
        data = exc.object[exc.start:exc.start + 3]
        try:
            char = data.decode('utf-8', 'surrogatepass')
        except UnicodeDecodeError:
            return '\ufffd', exc.end
        if len(char) == 1 and '\ud800' <= char <= '\udfff':
            return char, exc.start + 3
        return '\ufffd', exc.end
    if isinstance(exc, UnicodeEncodeError):
        return (exc.object[exc.start:exc.end].encode('utf-8',
                                                     'surrogatepass'),
                exc.end)
    raise exc


codecs.register_error('mailman.storage.py2utf8', _py2_utf8_errors)


def _ascii_charset_name(value: Any) -> str:
    try:
        return _py2_str(value).decode('ascii')
    except UnicodeDecodeError:
        raise CorruptDataError('charset name %s' % _short(value)) from None


class _Py2Charset:
    """A Charset of Python 2's email package."""

    def __init__(self, inst: Instance) -> None:
        state = _state(inst, ('input_charset', 'header_encoding',
                              'body_encoding', 'output_charset',
                              'input_codec', 'output_codec'), ())
        self.input_charset = _ascii_charset_name(state['input_charset'])
        self.header_encoding = state['header_encoding']
        if self.header_encoding not in (None, _QP, _BASE64, _SHORTEST) \
                or type(self.header_encoding) is bool:
            raise CorruptDataError('header encoding %s'
                                   % _short(self.header_encoding))
        output_charset = state['output_charset']
        self.output_charset = (None if output_charset is None
                               else _ascii_charset_name(output_charset))
        self.input_codec = _codec(state['input_codec'])
        self.output_codec = _codec(state['output_codec'])

    def __eq__(self, other: object) -> bool:
        return self.input_charset.lower() == other

    def get_output_charset(self) -> bytes:
        return (self.output_charset or self.input_charset).encode('ascii')

    def to_splittable(self, s: Any) -> bytes | str:
        codec = self.input_codec
        if type(s) is str or codec is None or codec is _NO_CODEC:
            return s
        return self._recode(s.decode, codec)

    def from_splittable(self, ustr: bytes | str, to_output: bool = True
                        ) -> bytes | str:
        codec = self.output_codec if to_output else self.input_codec
        if type(ustr) is not str or codec is None or codec is _NO_CODEC:
            return ustr
        return self._recode(ustr.encode, codec)

    @staticmethod
    def _recode(method: Callable[[str, str], bytes | str], codec: str
                ) -> bytes | str:
        errors = 'replace'
        if codecs.lookup(codec).name == 'utf-8':
            errors = 'mailman.storage.py2utf8'
        try:
            return method(codec, errors)
        except (LookupError, UnicodeError) as e:
            raise CorruptDataError('cannot recode a header in %s: %s'
                                   % (codec, e)) from e

    def encoded_header_len(self, s: bytes | str) -> int:
        s = _py2_str(s)
        cset = self.get_output_charset()
        if self.header_encoding == _BASE64:
            return _base64_len(s) + len(cset) + _MISC_LEN
        elif self.header_encoding == _QP:
            return _header_quopri_len(s) + len(cset) + _MISC_LEN
        elif self.header_encoding == _SHORTEST:
            return (min(_base64_len(s), _header_quopri_len(s)) + len(cset)
                    + _MISC_LEN)
        return len(s)

    def header_encode(self, s: bytes | str) -> bytes:
        s = _py2_str(s)
        cset = self.get_output_charset()
        if self.header_encoding == _BASE64:
            return _base64_header_encode(s, cset)
        elif self.header_encoding == _QP:
            return _qp_header_encode(s, cset)
        elif self.header_encoding == _SHORTEST:
            if _base64_len(s) < _header_quopri_len(s):
                return _base64_header_encode(s, cset)
            return _qp_header_encode(s, cset)
        return s


_USASCII = {'input_charset': b'us-ascii', 'header_encoding': None,
            'body_encoding': None, 'output_charset': None,
            'input_codec': None, 'output_codec': None}
_UTF8 = {'input_charset': b'utf-8', 'header_encoding': _SHORTEST,
         'body_encoding': _BASE64, 'output_charset': b'utf-8',
         'input_codec': b'utf-8', 'output_codec': b'utf-8'}


# Python 2 recursed once for every line of a Header chunk it split.
_MAX_HEADER_LINES = 1000


def _split_ascii(s: bytes, firstlen: int, restlen: int, cws: bytes,
                 splitchars: str) -> list[bytes]:
    # Mailman.Message._split_ascii() on bytes, minus the empty last line
    # it gives where Python 2's str.splitlines() gives none.
    from Mailman.Message import _split_ascii as split_text
    if not s:
        return []
    lines = split_text(s.decode('ascii', 'surrogateescape'), firstlen,
                       restlen, cws.decode('ascii', 'replace'), splitchars)
    if s.endswith((b'\n', b'\r')) and lines and lines[-1] == '':
        del lines[-1]
    return [line.encode('ascii', 'surrogateescape') for line in lines]


class _Py2Header:
    """A Header of Python 2's email package, with Python 2.7's encode()
    (Python 3's Header joins and folds the chunks differently).
    """

    def __init__(self, chunks: list[tuple[bytes | str, _Py2Charset]],
                 firstlinelen: int, maxlinelen: int, cws: bytes) -> None:
        self.chunks = chunks
        self.firstlinelen = firstlinelen
        self.maxlinelen = maxlinelen
        self.cws = cws

    @classmethod
    def from_state(cls, inst: Instance) -> _Py2Header:
        state = _state(inst, ('_chunks', '_continuation_ws',
                              '_firstlinelen', '_maxlinelen'), ('_charset',))
        default = state.get('_charset')
        if default is not None and not (
                isinstance(default, Instance)
                and (default.module, default.name) in _CHARSET_CLASSES):
            # The charset of later append() calls, for nothing else.
            raise CorruptDataError('Header charset %s' % _short(default))
        chunks = state['_chunks']
        if type(chunks) is not list:
            raise CorruptDataError('Header chunks %s' % _short(chunks))
        checked = []
        for chunk in chunks:
            if type(chunk) is not tuple or len(chunk) != 2:
                raise CorruptDataError('Header chunk %s' % _short(chunk))
            s, charset = chunk
            if type(s) is str and s.isascii():
                s = s.encode('ascii')
            elif type(s) not in (bytes, str):
                raise CorruptDataError('Header chunk %s' % _short(s))
            if not (isinstance(charset, Instance)
                    and (charset.module, charset.name) in _CHARSET_CLASSES):
                raise CorruptDataError('unknown charset %s of a Header chunk'
                                       % _short(charset))
            checked.append((s, _Py2Charset(charset)))
        for name in ('_firstlinelen', '_maxlinelen'):
            if type(state[name]) is not int:
                raise CorruptDataError('Header %s %s'
                                       % (name, _short(state[name])))
        cws = _py2_str(state['_continuation_ws'])
        return cls(checked, state['_firstlinelen'], state['_maxlinelen'],
                   cws)

    @classmethod
    def from_value(cls, value: Any, name: bytes, maxlinelen: int
                   ) -> _Py2Header:
        # Header(value, maxlinelen=maxlinelen, header_name=name).
        if type(value) is bytes:
            chunk: tuple[bytes, dict[str, Any]] = (value, _USASCII)
        elif value.isascii():
            chunk = (value.encode('ascii'), _USASCII)
        else:
            chunk = (value.encode('utf-8', 'surrogatepass'), _UTF8)
        charset = _Py2Charset(Instance('email.charset', 'Charset', chunk[1]))
        return cls([(chunk[0], charset)], maxlinelen - len(name) - 2,
                   maxlinelen - 1, b' ')

    def _split(self, s: bytes | str, charset: _Py2Charset, maxlinelen: int,
               splitchars: str) -> list[tuple[bytes | str, _Py2Charset]]:
        # Header._split() as a loop; Python 2 recursed once per line and
        # failed beyond about a thousand lines, so this fails there too.
        out = []
        while True:
            splittable = charset.to_splittable(s)
            encoded = charset.from_splittable(splittable, True)
            elen = charset.encoded_header_len(encoded)
            if elen <= maxlinelen:
                out.append((encoded, charset))
                return out
            if charset == '8bit':
                out.append((s, charset))
                return out
            elif charset == 'us-ascii':
                lines = _split_ascii(_py2_str(s), maxlinelen, self.maxlinelen,
                                     self.cws, splitchars)
                out.extend([(line, charset) for line in lines])
                return out
            linelen = max(maxlinelen, self.maxlinelen)
            if (len(out) >= _MAX_HEADER_LINES
                    or 0 < linelen and _MAX_HEADER_LINES * linelen < elen):
                raise CorruptDataError('Header chunk of more than %d lines'
                                       % _MAX_HEADER_LINES)
            if elen == len(s):
                first = charset.from_splittable(splittable[:maxlinelen],
                                                False)
                last = charset.from_splittable(splittable[maxlinelen:],
                                               False)
            else:
                first, last = self._binsplit(splittable, charset, maxlinelen)
            if not first and maxlinelen == self.maxlinelen:
                # Python 2 recursed until it hit its recursion limit.
                raise CorruptDataError('Header line length %d too short'
                                       % maxlinelen)
            fencoded = charset.from_splittable(charset.to_splittable(first),
                                               True)
            out.append((fencoded, charset))
            s = last
            maxlinelen = self.maxlinelen

    @staticmethod
    def _binsplit(splittable: bytes | str, charset: _Py2Charset,
                  maxlinelen: int) -> tuple[bytes | str, bytes | str]:
        # No prefix longer than maxlinelen can fit, so start the search
        # there; same result as Python 2's.
        i = 0
        j = max(0, min(len(splittable), maxlinelen + 1))
        while i < j:
            m = (i + j + 1) >> 1
            chunk = charset.from_splittable(splittable[:m], True)
            if charset.encoded_header_len(chunk) <= maxlinelen:
                i = m
            else:
                j = m - 1
        return (charset.from_splittable(splittable[:i], False),
                charset.from_splittable(splittable[i:], False))

    def encode(self, splitchars: str = ';, ') -> bytes:
        newchunks: list[tuple[bytes | str, _Py2Charset]] = []
        maxlinelen = self.firstlinelen
        lastlen = 0
        for s, charset in self.chunks:
            targetlen = maxlinelen - lastlen - 1
            if targetlen < charset.encoded_header_len(b''):
                targetlen = maxlinelen
            newchunks += self._split(s, charset, targetlen, splitchars)
            if not newchunks:
                raise CorruptDataError('Header chunk %s splits into nothing'
                                       % _short(s))
            lastchunk, lastcharset = newchunks[-1]
            lastlen = lastcharset.encoded_header_len(lastchunk)
        # Header._encode_chunks()
        chunks: list[bytes] = []
        for header, charset in newchunks:
            if not header:
                continue
            if charset.header_encoding is None:
                s = _py2_str(header)
            else:
                s = charset.header_encode(header)
            if chunks and chunks[-1].endswith(b' '):
                extra = b''
            else:
                extra = b' '
            _max_append(chunks, s, maxlinelen, extra)
        value = (b'\n' + self.cws).join(chunks)
        if _EMBEDDED_HEADER.search(value):
            raise CorruptDataError('header value with an embedded header: %s'
                                   % _short(value))
        return value


def _flatten(top: _Py2Message) -> bytes:
    # Deepest parts first, without recursion.
    texts: dict[int, bytes] = {}
    stack = [(top, False)]
    while stack:
        msg, ready = stack.pop()
        if ready:
            texts[id(msg)] = _Py2Generator(msg is top, texts).flatten(msg)
            continue
        stack.append((msg, True))
        for part in reversed(msg.flattened_parts()):
            stack.append((part, False))
    return texts[id(top)]


class _Py2Generator:
    """Python 2.7's Generator as Mailman's subclass used it: top headers
    folded at 78 columns, part headers not at all, nothing mangled.
    texts holds the already flattened parts, by id."""

    def __init__(self, top: bool, texts: dict[int, bytes]) -> None:
        self.top = top
        self.texts = texts

    def flatten(self, msg: _Py2Message) -> bytes:
        # An empty envelope header (Python 2 made one up) is left out.
        out: list[bytes] = []
        if self.top and msg.unixfrom:
            out.append(_py2_str(msg.unixfrom) + b'\n')
        self.write(msg, out)
        return b''.join(out)

    def write(self, msg: _Py2Message, out: list[bytes]) -> None:
        # The body first: a new boundary goes into the headers.
        body: list[bytes] = []
        self.dispatch(msg, body)
        for name, value in msg.headers:
            name = _py2_str(name)
            if isinstance(value, _Py2Header):
                value = value.encode()
            elif value is None:
                # print wrote str(None); Header(None) is empty
                value = b'' if self.top else b'None'
            elif type(value) in (int, bool):
                # print wrote str() of it; Header() failed on it
                if self.top:
                    raise CorruptDataError('header value %s' % _short(value))
                value = str(value).encode('ascii')
            elif not self.top:
                value = _py2_str(value)
            elif type(value) is bytes and not value.isascii():
                pass
            else:
                value = _Py2Header.from_value(value, name, 78).encode()
            out.append(b'%s: %s\n' % (name, value))
        out.append(b'\n')
        out.extend(body)

    def dispatch(self, msg: _Py2Message, out: list[bytes]) -> None:
        handler = msg.handler()
        if handler in (b'multipart', b'multipart_signed'):
            self.multipart(msg, out)
        elif handler == b'message_delivery_status':
            self.delivery_status(msg, out)
        elif handler == b'message':
            self.message(msg, out)
        else:
            self.text(msg, out)

    def text(self, msg: _Py2Message, out: list[bytes]) -> None:
        if msg.payload is None:
            return
        if type(msg.payload) not in (bytes, str):
            raise CorruptDataError('a payload that is not a string where '
                                   'Python 2 wanted one')
        out.append(_py2_str(msg.payload))

    def child(self, msg: _Py2Message) -> bytes:
        return self.texts[id(msg)]

    def multipart(self, msg: _Py2Message, out: list[bytes]) -> None:
        subparts = msg.payload
        if subparts is None:
            subparts = []
        elif type(subparts) in (bytes, str):
            out.append(_py2_str(subparts))
            return
        elif type(subparts) is not list:
            subparts = [subparts]
        texts = [self.child(part) for part in subparts]
        boundary = msg.boundary()
        if not boundary:
            boundary = _make_boundary(b'\n'.join(texts))
            msg.set_boundary(boundary)
        if msg.preamble is not None:
            out.append(_py2_str(msg.preamble) + b'\n')
        out.append(b'--' + boundary + b'\n')
        if texts:
            out.append(texts.pop(0))
        for text in texts:
            out.append(b'\n--' + boundary + b'\n')
            out.append(text)
        out.append(b'\n--' + boundary + b'--\n')
        if msg.epilogue is not None:
            out.append(_py2_str(msg.epilogue))

    def delivery_status(self, msg: _Py2Message, out: list[bytes]) -> None:
        if type(msg.payload) is not list:
            raise CorruptDataError('a message/delivery-status payload that '
                                   'is not a list of parts')
        blocks = []
        for part in msg.payload:
            text = self.child(part)
            lines = text.split(b'\n')
            if lines and lines[-1] == b'':
                blocks.append(b'\n'.join(lines[:-1]))
            else:
                blocks.append(text)
        out.append(b'\n'.join(blocks))

    def message(self, msg: _Py2Message, out: list[bytes]) -> None:
        payload = msg.payload
        if type(payload) is list:
            if not payload:
                raise CorruptDataError('a message/* payload that is an '
                                       'empty list')
            out.append(self.child(payload[0]))
        elif type(payload) in (bytes, str):
            out.append(_py2_str(payload))
        else:
            raise CorruptDataError('a message/* payload %s'
                                   % _short(payload))


def _make_boundary(text: bytes) -> bytes:
    # As Python 2.7's email.generator._make_boundary().
    token = random.randrange(2 ** 63 - 1)
    boundary = b'=' * 15 + b'%019d' % token + b'=='
    b = boundary
    counter = 0
    while re.search(b'^--' + re.escape(b) + b'(--)?$', text, re.MULTILINE):
        b = boundary + b'.' + str(counter).encode('ascii')
        counter += 1
    return b


# =====================================================================
# List configuration: config.pck and config.db
#
# A list is the dict of its public attributes, pickled at protocol 1
# (config.pck) or, before 2.1a3, marshalled (config.db).  Whether a
# string is str or unicode matters to Python 2 code (members values vs
# the int 0, passwords, subject_prefix and usernames from the web), so
# each string is converted by the rule CONFIG_SCHEMA gives its attribute.

__all__ += ['ASCII', 'CONFIG_SCHEMA', 'ConfigForms', 'DEFAULT_RULE',
            'NAME', 'PREFIX', 'TEXT', 'ConfigRule', 'Unicode',
            'config_charset', 'text_as_stored',
            'dump_config', 'dumps_config', 'load_config', 'loads_config']

# 2.1.39 nests no deeper than 4; keeps the recursive conversion far from
# the recursion limit.
_CONFIG_DEPTH = 100

# Romanian and Russian text is UTF-8 from this data_version (2.1.19) on.
_RECODED_BEFORE = 108
_OLD_CHARSETS = {'ro': 'iso-8859-2', 'ru': 'koi8-r'}


def config_charset(language: str) -> str:
    """Return the charset of a list's text for its preferred language.

    ISO-8859-1 stands for US-ASCII, as in Utils.canonstr() (browsers of
    English lists send 8-bit text in it); an unknown language or codec
    gives US-ASCII.
    """
    from Mailman import mm_cfg
    try:
        charset = mm_cfg.LC_DESCRIPTIONS[language][1]
        codecs.lookup(charset)
    except (KeyError, IndexError, TypeError, LookupError):
        return 'us-ascii'
    if charset == 'us-ascii':
        return 'iso-8859-1'
    return charset


def _is_us_ascii(language: str) -> bool:
    # Whether the pages of language are in US-ASCII (for which
    # config_charset() gives ISO-8859-1).
    from Mailman import mm_cfg
    try:
        return mm_cfg.LC_DESCRIPTIONS[language][1] == 'us-ascii'
    except (KeyError, IndexError, TypeError):
        return False


_LATIN1_ESCAPES = dict((c, 0xdc00 + c) for c in range(0x80, 0x100))


def text_as_stored(value: Any, language: str) -> Any:
    """Return TEXT-rule value (a string, or lists and tuples of them) as
    the bytes 2.1.39 wrote into its pages.

    Only for a US-ASCII language: its ISO-8859-1 characters become the
    surrogate escapes of their bytes, which encode_text() writes out raw.
    """
    if not _is_us_ascii(language):
        return value
    return _escape_latin1(value)


def _escape_latin1(value: Any) -> Any:
    if isinstance(value, str):
        return value.translate(_LATIN1_ESCAPES)
    if isinstance(value, (list, tuple)):
        return type(value)(_escape_latin1(v) for v in value)
    return value


def _has_surrogates(s: str) -> bool:
    try:
        s.encode('utf-8')
    except UnicodeEncodeError:
        return True
    return False


def _encode_text(s: str, charset: str) -> bytes:
    # A character charset lacks becomes an XML character reference, as
    # a browser sends it.
    try:
        return s.encode(charset, 'surrogateescape')
    except UnicodeEncodeError:
        pass
    out = []
    for c in s:
        try:
            out.append(c.encode(charset, 'surrogateescape'))
        except UnicodeEncodeError:
            out.append(b'&#%d;' % ord(c))
    return b''.join(out)


class _StrRule:
    """How the strings in one kind of place are read and written."""

    # Keep the form a value was read in while it is unchanged, even when
    # it is the rule's own form.
    remember = False

    def __init__(self, name: str, ascii: bool = False) -> None:
        self.name = name
        self.ascii = ascii

    def __repr__(self) -> str:
        return self.name

    def decode(self, raw: Any, ctx: _Context) -> str:
        if type(raw) is str:
            return raw
        if self.ascii:
            return raw.decode('ascii', 'surrogateescape')
        return raw.decode(ctx.charset, 'surrogateescape')

    def unicode(self, s: str, ctx: _Context) -> bool:
        return False

    def encode(self, s: str, ctx: _Context) -> bytes | str:
        if self.unicode(s, ctx):
            if not _has_surrogates(s):
                return s
            if _OTHER_SURROGATE.search(s):
                # Utils.canonstr('&#55357;') gives such unicode.
                return Unicode(s)
        return _encode_text(s, ctx.charset)


# A surrogate that surrogateescape does not make.
_OTHER_SURROGATE = re.compile('[\ud800-\udc7f\udd00-\udfff]')


class _AsciiRule(_StrRule):
    def encode(self, s: str, ctx: _Context) -> bytes:
        try:
            return s.encode('ascii', 'surrogateescape')
        except UnicodeEncodeError:
            raise ValueError('%s is not ASCII with surrogate escapes for '
                             'the other bytes' % _short(s)) from None


class _NameRule(_StrRule):
    # The web stores names as unicode (Utils.canonstr()).
    def unicode(self, s: str, ctx: _Context) -> bool:
        return True


class _PrefixRule(_StrRule):
    # Unicode once set through the web; InitVars()'s default is a byte
    # string, and stays one after real_name changes.
    remember = True

    def unicode(self, s: str, ctx: _Context) -> bool:
        return s != ctx.default_prefix


class _NonAsciiUnicodeRule(_StrRule):
    # The Privacy page stores header filter patterns as unicode.
    def unicode(self, s: str, ctx: _Context) -> bool:
        return not s.isascii()


class ConfigRule:
    """The rules for an attribute's strings: keys applies to the keys of
    a top-level dict only, value to everything else."""

    def __init__(self, value: _StrRule, keys: _StrRule | None = None
                 ) -> None:
        self.value = value
        self.keys = keys or value

    def __repr__(self) -> str:
        if self.keys is self.value:
            return 'ConfigRule(%r)' % (self.value,)
        return 'ConfigRule(%r, keys=%r)' % (self.value, self.keys)


_TEXT = _StrRule('TEXT')
_ASCII = _AsciiRule('ASCII', ascii=True)
_NAME = _NameRule('NAME')
_PREFIX = _PrefixRule('PREFIX')
_PATTERN = _NonAsciiUnicodeRule('PATTERN')

# Text in the charset of the list's language (config_charset()).
TEXT = ConfigRule(_TEXT)
# Byte strings Python 2 code needs as str (addresses, passwords, codes),
# held as ASCII with surrogate escapes for the other bytes; anything
# else is refused with ValueError, so a new value typed by a user must
# first be made the bytes Python 2 would have stored.
ASCII = ConfigRule(_ASCII)
# Numbers, bools and None need no rule.
PLAIN = TEXT
BY_ADDRESS = ASCII
BY_ADDRESS_TEXT = ConfigRule(_TEXT, keys=_ASCII)
# usernames: unicode from the web; byte strings (bin/add_members) are
# text in the list's charset.
NAME = ConfigRule(_NAME, keys=_ASCII)
PREFIX = ConfigRule(_PREFIX)
PATTERN = ConfigRule(_PATTERN)
# For attributes not in CONFIG_SCHEMA (a site's extend.py can add any).
DEFAULT_RULE = TEXT

# Every attribute that 2.1.39 stores, with the rule for its strings.
CONFIG_SCHEMA = {
    # MailList.InitVars()
    'accept_these_nonmembers': ASCII,       # addresses, ^regexps, @lists
    'acceptable_aliases': ASCII,            # addresses and regexps, lines
    'admin_immed_notify': PLAIN,
    'admin_member_chunksize': PLAIN,
    'admin_notify_mchanges': PLAIN,
    'administrivia': PLAIN,
    'advertised': PLAIN,
    'anonymous_list': PLAIN,
    'available_languages': ASCII,           # language codes
    'ban_list': ASCII,                      # addresses, ^regexps
    'bounce_matching_headers': TEXT,        # header: regexp lines
    'collapse_alternatives': PLAIN,
    'convert_html_to_plaintext': PLAIN,
    'created_at': PLAIN,
    'data_version': PLAIN,
    'default_member_moderation': PLAIN,
    'description': TEXT,
    'discard_these_nonmembers': ASCII,
    'dmarc_moderation_action': PLAIN,
    'dmarc_moderation_addresses': ASCII,
    'dmarc_moderation_notice': TEXT,
    'dmarc_none_moderation_action': PLAIN,
    'dmarc_quarantine_moderation_action': PLAIN,
    'dmarc_wrapped_message_text': TEXT,
    'drop_cc': PLAIN,
    'emergency': PLAIN,
    'encode_ascii_prefixes': PLAIN,
    'equivalent_domains': ASCII,            # domains, lines and commas
    'filter_action': PLAIN,
    'filter_content': PLAIN,
    'filter_filename_extensions': ASCII,
    'filter_mime_types': ASCII,
    'first_strip_reply_to': PLAIN,
    'forward_auto_discards': PLAIN,
    'from_is_list': PLAIN,
    'generic_nonmember_action': PLAIN,
    'goodbye_msg': TEXT,
    'header_filter_rules': PATTERN,         # [(regexp lines, action, bool)]
    'hold_and_cmd_autoresponses': BY_ADDRESS,   # {addr: ((y, m, d), n)}
    'hold_these_nonmembers': ASCII,
    'host_name': ASCII,
    'include_list_post_header': PLAIN,
    'include_rfc2369_headers': PLAIN,
    'include_sender_header': PLAIN,
    'info': TEXT,
    'language': BY_ADDRESS,                 # {addr: language code}
    'last_post_time': PLAIN,
    'max_days_to_hold': PLAIN,
    'max_message_size': PLAIN,
    'max_num_recipients': PLAIN,
    'member_moderation_action': PLAIN,
    'member_moderation_notice': TEXT,
    'member_verbosity_interval': PLAIN,
    'member_verbosity_threshold': PLAIN,
    'members': BY_ADDRESS,                  # {addr: 0 or case-kept addr}
    'moderator': ASCII,
    'msg_footer': TEXT,
    'msg_header': TEXT,
    'new_member_options': PLAIN,
    'nondigestable': PLAIN,
    'nonmember_rejection_notice': TEXT,
    'obscure_addresses': PLAIN,
    'owner': ASCII,
    'pass_filename_extensions': ASCII,
    'pass_mime_types': ASCII,
    'password': ASCII,                      # SHA-1 hex digest (or crypt)
    'passwords': BY_ADDRESS,                # {addr: password as typed}
    'personalize': PLAIN,
    'post_id': PLAIN,
    'preferred_language': ASCII,
    'private_roster': PLAIN,
    'real_name': ASCII,                     # the list name, case changed
    'regular_exclude_ignore': PLAIN,
    'regular_exclude_lists': ASCII,
    'regular_include_lists': ASCII,
    'reject_these_nonmembers': ASCII,
    'reply_goes_to_list': PLAIN,
    'reply_to_address': ASCII,
    'require_explicit_destination': PLAIN,
    'respond_to_post_requests': PLAIN,
    'scrub_nondigest': PLAIN,
    'send_goodbye_msg': PLAIN,
    'send_reminders': PLAIN,
    'send_welcome_msg': PLAIN,
    'subject_prefix': PREFIX,
    'subscribe_auto_approval': ASCII,
    'subscribe_policy': PLAIN,
    'umbrella_list': PLAIN,
    'umbrella_member_suffix': ASCII,
    'unsubscribe_policy': PLAIN,
    'user_options': BY_ADDRESS,             # {addr: int}
    'usernames': NAME,                      # {addr: name}
    'volume': PLAIN,
    'web_page_url': ASCII,
    'welcome_msg': TEXT,
    # Archiver.InitVars()
    'archive': PLAIN,
    'archive_private': PLAIN,
    'archive_volume_frequency': PLAIN,
    # Autoresponder.InitVars()
    'admin_responses': BY_ADDRESS,          # {addr: (date, count)}
    'autorespond_admin': PLAIN,
    'autorespond_postings': PLAIN,
    'autorespond_requests': PLAIN,
    'autoresponse_admin_text': TEXT,
    'autoresponse_graceperiod': PLAIN,
    'autoresponse_postings_text': TEXT,
    'autoresponse_request_text': TEXT,
    'postings_responses': BY_ADDRESS,
    'request_responses': BY_ADDRESS,
    # Bouncer.InitVars()
    'bounce_info': BY_ADDRESS,              # {addr: _BounceInfo}
    'bounce_info_stale_after': PLAIN,
    'bounce_notify_owner_on_bounce_increment': PLAIN,
    'bounce_notify_owner_on_disable': PLAIN,
    'bounce_notify_owner_on_removal': PLAIN,
    'bounce_processing': PLAIN,
    'bounce_score_threshold': PLAIN,
    'bounce_unrecognized_goes_to_list_owner': PLAIN,
    'bounce_you_are_disabled_warnings': PLAIN,
    'bounce_you_are_disabled_warnings_interval': PLAIN,
    'delivery_status': BY_ADDRESS,          # {addr: (status, time)}
    # Digester.InitVars()
    'digest_footer': TEXT,
    'digest_header': TEXT,
    'digest_is_default': PLAIN,
    'digest_last_sent_at': PLAIN,
    'digest_members': BY_ADDRESS,           # as members
    'digest_send_periodic': PLAIN,
    'digest_size_threshhold': PLAIN,
    'digest_volume_frequency': PLAIN,
    'digestable': PLAIN,
    'mime_is_default_digest': PLAIN,
    'next_digest_number': PLAIN,
    'one_last_digest': BY_ADDRESS,          # as members
    # GatewayManager.InitVars()
    'gateway_to_mail': PLAIN,
    'gateway_to_news': PLAIN,
    'linked_newsgroup': ASCII,
    'news_moderation': PLAIN,
    'news_prefix_subject_too': PLAIN,
    'nntp_host': ASCII,
    # HTMLFormatter, Deliverer, ListAdmin: nothing stored
    # ListAdmin.InitVars()
    'next_request_id': PLAIN,
    # SecurityManager.InitVars()
    'mod_password': ASCII,                  # hex digest or None
    'post_password': ASCII,                 # hex digest or None
    # TopicMgr.InitVars()
    'topics': TEXT,                         # [(name, regexp, desc, bool)]
    'topics_bodylines_limit': PLAIN,
    'topics_enabled': PLAIN,
    'topics_userinterest': BY_ADDRESS_TEXT,     # {addr: [topic name]}
    # Set outside InitVars()
    'next_post_number': PLAIN,              # Archiver (HyperArch)
    'usenet_watermark': PLAIN,              # cron/gate_news
    'useropts_version': PLAIN,              # versions.py
}


class ConfigForms:
    """The raw values (or dict items) load_config() read that their rule
    would not write back identically.

    dump_config() writes such a raw value again while it still reads
    as the value being written, so loading and saving a list changes
    nothing Python 2 can see.
    """

    def __init__(self) -> None:
        self.attributes: dict[str, Any] = {}    # name -> raw value
        # name -> {key: (raw key, raw value)}
        self.items: dict[str, dict[Any, tuple[Any, Any]]] = {}

    def __repr__(self) -> str:
        return '<ConfigForms of %d attributes and %d items>' % (
            len(self.attributes), sum(map(len, self.items.values())))


class _Context:
    default_prefix: str | None

    def __init__(self, language: str, attributes: Mapping[str, Any]
                 ) -> None:
        from Mailman import mm_cfg
        self.charset = config_charset(language)
        self.subject_charset: str | None = None     # see _SubjectRule
        try:
            self.default_prefix = mm_cfg.DEFAULT_SUBJECT_PREFIX % attributes
        except (KeyError, TypeError, ValueError):
            self.default_prefix = None
        self.exact = True
        # By (id, rule), each keeping its string alive: a string a pickle
        # refers to many times is converted once, so memory stays
        # proportional to the file.
        self.decoded: dict[tuple[int, _StrRule], list[Any]] = {}
        self.encoded: dict[tuple[int, _StrRule], tuple[str, bytes | str]] = {}


_BOUNCE_INFO = ('Mailman.Bouncer', '_BounceInfo')


def _bounce_info_class() -> type[_BounceInfo]:
    from Mailman.Bouncer import _BounceInfo
    return _BounceInfo


def _decode(raw: Any, rule: _StrRule, ctx: _Context,
            memo: dict[tuple[int, _StrRule], tuple[Any, bool]],
            depth: int) -> Any:
    # Clears ctx.exact when a string would not be written back as read.
    t = type(raw)
    if t is bytes or t is str:
        key = (id(raw), rule)
        seen = ctx.decoded.get(key)
        if seen is None:
            # [raw, text, round-trips exactly (None: not checked yet)]
            seen = ctx.decoded[key] = [raw, rule.decode(raw, ctx), None]
        text = seen[1]
        if ctx.exact:
            if seen[2] is None:
                seen[2] = True
                try:
                    back = rule.encode(text, ctx)
                except ValueError:
                    seen[2] = False
                else:
                    if type(back) is Unicode:
                        back = str(back)
                    if type(back) is not t or back != raw:
                        seen[2] = False
            ctx.exact = seen[2]
        return text
    if t is Instance and (raw.module, raw.name) != _BOUNCE_INFO:
        return raw
    if t not in (list, tuple, dict, Instance):
        return raw
    key = (id(raw), rule)
    if key in memo:
        value, exact = memo[key]
        ctx.exact = ctx.exact and exact
        return value
    if depth >= _CONFIG_DEPTH:
        raise CorruptDataError('configuration value nested deeper than %d '
                               'levels' % _CONFIG_DEPTH)
    outer, ctx.exact = ctx.exact, True
    depth += 1
    if t is list:
        value = [_decode(x, rule, ctx, memo, depth) for x in raw]
    elif t is tuple:
        value = tuple([_decode(x, rule, ctx, memo, depth) for x in raw])
    elif t is dict:
        value = {}
        for k, v in raw.items():
            value[_decode(k, rule, ctx, memo, depth)] = _decode(
                v, rule, ctx, memo, depth)
        if len(value) < len(raw):
            raise CorruptDataError('dict with keys that read as the same '
                                   'text: %s' % _short(raw))
    elif type(raw.state) is dict:
        cls = _bounce_info_class()
        value = cls.__new__(cls)
        for k, v in raw.state.items():
            setattr(value, k, _decode(v, rule, ctx, memo, depth))
    else:
        value = raw
    memo[key] = value, ctx.exact
    ctx.exact = outer and ctx.exact
    return value


def _encode(value: Any, rule: _StrRule, ctx: _Context,
            memo: dict[tuple[int, _StrRule], Any], depth: int,
            where: str) -> Any:
    t = type(value)
    if t is ByteString:
        return _encode_text(value, ctx.charset)
    if t is str:
        key = (id(value), rule)
        seen = ctx.encoded.get(key)
        if seen is not None:
            return seen[1]
        try:
            raw: Any = rule.encode(value, ctx)
        except ValueError as e:
            raise ValueError('cannot store %s: %s' % (where, e)) from None
        ctx.encoded[key] = (value, raw)
        return raw
    if t in _SCALARS or t is Instance:
        return value
    key = (id(value), rule)
    if key in memo:
        return memo[key]
    if depth >= _CONFIG_DEPTH:
        raise ValueError('value of %s nested deeper than %d levels'
                         % (where, _CONFIG_DEPTH))
    depth += 1
    if t is list:
        raw = [_encode(x, rule, ctx, memo, depth, where) for x in value]
    elif t is tuple:
        raw = tuple([_encode(x, rule, ctx, memo, depth, where)
                     for x in value])
    elif t is dict:
        raw = {}
        for k, v in value.items():
            raw[_encode(k, rule, ctx, memo, depth, where)] = _encode(
                v, rule, ctx, memo, depth, where)
        if len(raw) < len(value):
            raise ValueError('dict in %s with keys that are stored as the '
                             'same string' % where)
    elif t is _bounce_info_class():
        state = {}
        for k, v in vars(value).items():
            state[k] = _encode(v, rule, ctx, memo, depth, where)
        raw = Instance(_BOUNCE_INFO[0], _BOUNCE_INFO[1], state)
    else:
        raise TypeError('cannot store a %s in the list configuration (in %s)'
                        % (t.__name__, where))
    memo[key] = raw
    return raw


def _as_read(raw: Any, memo: dict[int, Any]) -> Any:
    # A raw value as read, ready to be written again (see Unicode).
    t = type(raw)
    if t is str:
        return Unicode(raw) if _has_surrogates(raw) else raw
    if t not in (list, tuple, dict, Instance):
        return raw
    if id(raw) in memo:
        return memo[id(raw)]
    if t is list:
        value: Any = [_as_read(x, memo) for x in raw]
    elif t is tuple:
        value = tuple([_as_read(x, memo) for x in raw])
    elif t is dict:
        value = {_as_read(k, memo): _as_read(v, memo)
                 for k, v in raw.items()}
    elif type(raw.state) is dict:
        value = Instance(raw.module, raw.name,
                         {k: _as_read(v, memo) for k, v in raw.state.items()})
    else:
        value = raw
    memo[id(raw)] = value
    return value


def _same(a: Any, b: Any, depth: int = 0) -> bool:
    # Equal with the same types throughout (1, 1.0 and True differ).
    t = type(a)
    if t is not type(b):
        return False
    if a is b:
        return True
    if depth > _CONFIG_DEPTH:
        return False
    if t is float:
        return a == b or (a != a and b != b)
    if t is list or t is tuple:
        return len(a) == len(b) and all(
            _same(x, y, depth + 1) for x, y in zip(a, b))
    if t is dict:
        if len(a) != len(b):
            return False
        if {(type(k), k) for k in a} != {(type(k), k) for k in b}:
            return False
        return all(_same(v, b[k], depth + 1) for k, v in a.items())
    if t is _bounce_info_class():
        return _same(vars(a), vars(b), depth + 1)
    return a == b


def _py2_recode(v: Any, f: str, t: str, seen: dict[int, Any]) -> Any:
    # 2.1.39 versions.py's recode() on a raw value: the new value, or
    # None if nothing changed.
    if type(v) is bytes:
        try:
            u = v.decode(f)
        except UnicodeDecodeError:
            return None
        try:
            v.decode(t)
        except UnicodeDecodeError:
            return u.encode(t, 'replace')
        return None
    if type(v) not in (list, tuple, dict):
        return None
    if id(v) in seen:
        return seen[id(v)]
    changed = False
    if type(v) is list:
        for i in range(len(v)):
            nv = _py2_recode(v[i], f, t, seen)
            if nv:
                changed = True
                v[i] = nv
        result: Any = changed and v or None
    elif type(v) is tuple:
        items = []
        for x in v:
            nv = _py2_recode(x, f, t, seen)
            if nv:
                changed = True
                items.append(nv)
            else:
                items.append(x)
        result = changed and tuple(items) or None
    else:
        for k, ov in list(v.items()):
            nv = _py2_recode(ov, f, t, seen)
            if nv:
                changed = True
                v[k] = nv
        result = changed and v or None
    seen[id(v)] = result
    return result


def _ascii_name(raw: Any) -> str | None:
    if type(raw) is bytes:
        return raw.decode('ascii', 'surrogateescape')
    if type(raw) is str:
        return raw
    return None


def loads_config(data: Buffer, marshalled: bool = False,
                 forms: ConfigForms | None = None) -> dict[str, Any]:
    """As load_config(), from the bytes data."""
    raw = loads_marshal(data) if marshalled else loads_pickle(data)
    if type(raw) is not dict:
        # The words that MailList.Load() has always logged for this.
        raise CorruptDataError('Load() expected to return a dictionary')
    from Mailman import mm_cfg
    names = {}
    for name in raw:
        text = _ascii_name(name)
        if text is None or not text.isascii():
            raise CorruptDataError('attribute name %s is not an ASCII '
                                   'string' % _short(name))
        if text in names:
            raise CorruptDataError('attribute %s stored twice' % text)
        names[text] = name
    language = None
    if 'preferred_language' in names:
        language = _ascii_name(raw[names['preferred_language']])
    if language is None:
        language = mm_cfg.DEFAULT_SERVER_LANGUAGE
    version = raw.get(names.get('data_version'))
    if (type(version) is int and version < _RECODED_BEFORE
            and language in _OLD_CHARSETS):
        from Mailman import Utils
        if Utils.GetCharSet(language) == 'utf-8':
            seen: dict[int, Any] = {}
            for name in raw:
                nv = _py2_recode(raw[name], _OLD_CHARSETS[language],
                                 'utf-8', seen)
                if nv:
                    raw[name] = nv
    real_name = None
    if 'real_name' in names:
        real_name = _ascii_name(raw[names['real_name']])
    ctx = _Context(language, {'real_name': real_name})
    if forms is not None:
        forms.attributes.clear()
        forms.items.clear()
    memo: dict[tuple[int, _StrRule], tuple[Any, bool]] = {}
    config = {}
    for text, name in names.items():
        rawvalue = raw[name]
        rule = CONFIG_SCHEMA.get(text, DEFAULT_RULE)
        if type(rawvalue) is dict:
            value = {}
            for k, v in rawvalue.items():
                ctx.exact = True
                key = _decode(k, rule.keys, ctx, memo, 1)
                value[key] = _decode(v, rule.value, ctx, memo, 1)
                if not ctx.exact and forms is not None:
                    forms.items.setdefault(text, {})[key] = (k, v)
            if len(value) < len(rawvalue):
                raise CorruptDataError('keys of %s that read as the same '
                                       'text' % text)
        else:
            ctx.exact = True
            value = _decode(rawvalue, rule.value, ctx, memo, 0)
            if (not ctx.exact or rule.value.remember) and forms is not None:
                forms.attributes[text] = rawvalue
        config[text] = value
    return config


def load_config(fp: IO[bytes], marshalled: bool = False,
                forms: ConfigForms | None = None) -> dict[str, Any]:
    """Read a list's config.pck (or, with marshalled true, its config.db)
    from the binary file fp and return its attributes as a dict.

    Byte strings are decoded with surrogateescape by the rule of their
    attribute in CONFIG_SCHEMA; unicode is taken as it is.  _BounceInfo
    instances become Mailman.Bouncer._BounceInfo objects.  Russian and
    Romanian lists older than data_version 108 are recoded to UTF-8
    first, exactly as 2.1.39's versions.py does (2.1.39 never recoded
    Chinese and Catalan, so neither does this).  forms, a ConfigForms,
    is filled for dump_config().  Raises CorruptDataError.
    """
    return loads_config(fp.read(), marshalled, forms)


def dumps_config(config: Mapping[str, Any], forms: ConfigForms | None = None
                 ) -> bytes:
    """Return the attributes of a list as the bytes of a config.pck
    (protocol 1) that 2.1.39 on Python 2.7 loads as it stores them.

    Each str is written by its rule in CONFIG_SCHEMA, in the charset of
    the current preferred_language; a value that forms (from
    load_config()) recorded is written as read while unchanged.
    Raises TypeError for values that cannot be stored and ValueError
    for bad ASCII-rule strings, merged keys and too deep nesting.
    """
    language = config.get('preferred_language')
    if type(language) is not str:
        from Mailman import mm_cfg
        language = mm_cfg.DEFAULT_SERVER_LANGUAGE
    ctx = _Context(language, config)
    raw: dict[bytes, Any] = {}
    memo: dict[tuple[int, _StrRule], Any] = {}
    read: dict[int, Any] = {}
    for name, value in config.items():
        if type(name) is not str or not name.isascii():
            raise TypeError('attribute name %s is not an ASCII str'
                            % _short(name))
        rule = CONFIG_SCHEMA.get(name, DEFAULT_RULE)
        where = 'attribute %s' % name
        kept = items = _NOTHING
        if forms is not None:
            kept = forms.attributes.get(name, _NOTHING)
            items = forms.items.get(name, {})
        if kept is not _NOTHING and _same(
                _decode(kept, rule.value, ctx, {}, 0), value):
            rawvalue = _as_read(kept, read)
        elif type(value) is dict:
            rawvalue = {}
            for k, v in value.items():
                item = None if items is _NOTHING else items.get(k)
                if item is not None and _same(
                        _decode(item[0], rule.keys, ctx, {}, 1), k) \
                        and _same(_decode(item[1], rule.value, ctx, {}, 1),
                                  v):
                    rk, rv = _as_read(item[0], read), _as_read(item[1], read)
                else:
                    item_where = '%s, key %s' % (where, _short(k))
                    rk = _encode(k, rule.keys, ctx, memo, 1, item_where)
                    rv = _encode(v, rule.value, ctx, memo, 1, item_where)
                rawvalue[rk] = rv
            if len(rawvalue) < len(value):
                raise ValueError('keys of %s that are stored as the same '
                                 'string' % where)
        else:
            rawvalue = _encode(value, rule.value, ctx, memo, 0, where)
        raw[name.encode('ascii')] = rawvalue
    return dumps_pickle(raw, 1)


_NOTHING: Any = object()


def dump_config(config: Mapping[str, Any], fp: IO[bytes],
                forms: ConfigForms | None = None) -> None:
    fp.write(dumps_config(config, forms))


# Pending requests: pending.pck and pending_subscriptions.db
#
# Protocol 0: a dict of cookie to record, plus 'evictions' (cookie to
# expiry time) and 'version'.  A record is a tuple whose first item
# names its kind:
#
#     ('S', UserDesc)               subscription
#     ('U', address)                unsubscription
#     ('C', old, new, globally)     change of address
#     ('H', id)                     held message
#     ('E', listname, address)      re-enabling a member disabled by bounces
#     ('P', member, message)        bounce probe
#
# and old databases hold empty records ().  Strings are byte strings,
# except a UserDesc fullname from the web (unicode).  A probe's message
# is written as its text, which 2.1.39's Bouncer.py also accepts.
#
# Mailman 2.0's marshalled pending_subscriptions.db is only read.

__all__ += ['PendingForms', 'dump_pending', 'dumps_pending',
            'load_pending', 'load_pending_subscriptions', 'loads_pending']

_USERDESC = ('Mailman.UserDesc', 'UserDesc')
_USERDESC_ASCII = ('address', 'password', 'language', 'invitation')
_USERDESC_ATTRIBUTES = frozenset(_USERDESC_ASCII + ('fullname', 'digest'))
_NUMBERS = (bool, int, float)
_ESCAPE = re.compile('[\udc80-\udcff]')


class PendingForms:
    """The raw records load_pending() read, by cookie: dump_pending()
    writes a record that is still the same object as it was read.
    """

    def __init__(self) -> None:
        # cookie -> (record, raw record)
        self.records: dict[str, tuple[tuple[Any, ...], Any]] = {}

    def __repr__(self) -> str:
        return '<PendingForms of %d records>' % len(self.records)


def _pending_str(raw: Any, where: str) -> str:
    if type(raw) is bytes:
        return raw.decode('ascii', 'surrogateescape')
    if type(raw) is str:
        return raw
    raise CorruptDataError('%s where a string was expected (%s)'
                           % (_short(raw), where))


def _userdesc_from_raw(inst: Instance, where: str) -> UserDesc:
    from Mailman.UserDesc import UserDesc
    state = inst.state
    if type(state) is not dict:
        raise CorruptDataError('UserDesc with the state %s (%s)'
                               % (_short(state), where))
    unknown = sorted(set(state) - _USERDESC_ATTRIBUTES, key=repr)
    if unknown:
        raise CorruptDataError('UserDesc with the unknown attributes %s (%s)'
                               % (', '.join(map(_short, unknown)), where))
    ud = UserDesc()
    for name, value in state.items():
        if name == 'digest':
            if value is not None and type(value) not in (bool, int):
                raise CorruptDataError('UserDesc with the digest %s (%s)'
                                       % (_short(value), where))
        else:
            value = _pending_str(value, '%s.%s' % (where, name))
        setattr(ud, name, value)
    return ud


def _record_from_raw(raw: Any) -> tuple[Any, ...]:
    # Errors never name the cookie: it confirms the request.
    if type(raw) is not tuple:
        raise CorruptDataError('a pending record is not a tuple: %s'
                               % _short(raw))
    kind = ''
    if raw and type(raw[0]) in (bytes, str):
        kind = _pending_str(raw[0], 'kind')
        if kind not in ('S', 'U', 'C', 'H', 'E', 'P'):
            kind = _short(kind)
    out: list[Any] = []
    for i, x in enumerate(raw):
        t = type(x)
        where = 'pending record %s[%d]' % (kind, i)
        if i == 2 and out[0] == 'P':
            out.append(message_from_raw(x))
        elif t is bytes or t is str:
            out.append(_pending_str(x, where))
        elif x is None or t in _NUMBERS:
            out.append(x)
        elif t is Instance and (x.module, x.name) == _USERDESC:
            out.append(_userdesc_from_raw(x, where))
        else:
            raise CorruptDataError('%s in %s' % (_short(x), where))
    return tuple(out)


def loads_pending(data: Buffer, forms: PendingForms | None = None
                  ) -> dict[str, Any]:
    """Return the pending database in data (a pending.pck).

    Byte strings become str with surrogate escapes, a UserDesc a
    Mailman.UserDesc.UserDesc and a probe's message a
    Mailman.Message.Message.  Raises CorruptDataError for anything
    Mailman never stores there.
    """
    raw = loads_pickle(data)
    if type(raw) is not dict:
        raise CorruptDataError('pending database %s is not a dict'
                               % _short(raw))
    db: dict[str, Any] = {}
    for key, value in raw.items():
        if type(key) not in (bytes, str):
            raise CorruptDataError('pending database with the key %s'
                                   % _short(key))
        cookie = _pending_str(key, 'key')
        if cookie in db:
            raise CorruptDataError('pending database with keys that read as '
                                   'the same text')
        if cookie == 'evictions':
            if type(value) is not dict:
                raise CorruptDataError('evictions %s are not a dict'
                                       % _short(value))
            evictions = db[cookie] = {}
            for k, when in value.items():
                if type(k) not in (bytes, str) or type(when) not in (int,
                                                                     float):
                    raise CorruptDataError('eviction %s' % _eviction_fault(
                        k, when, (bytes, str)))
                evictions[_pending_str(k, 'evictions')] = when
            if len(evictions) < len(value):
                raise CorruptDataError('evictions with keys that read as '
                                       'the same text')
        elif cookie == 'version':
            if type(value) is not int:
                raise CorruptDataError('pending database version %s'
                                       % _short(value))
            db[cookie] = value
        else:
            record = db[cookie] = _record_from_raw(value)
            if forms is not None:
                forms.records[cookie] = (record, value)
    return db


def load_pending(fp: IO[bytes], forms: PendingForms | None = None
                 ) -> dict[str, Any]:
    return loads_pending(fp.read(), forms)


def _eviction_fault(key: Any, when: Any, key_types: tuple[type, ...]
                    ) -> str:
    # Without the cookie.
    if type(key) not in key_types:
        return 'with the key %s' % _short(key)
    return 'with the time %s' % _short(when)


def _pending_ascii(s: str, where: str, secret: bool = False) -> bytes:
    try:
        return s.encode('ascii', 'surrogateescape')
    except UnicodeEncodeError:
        if secret:
            what = 'the value'
        else:
            what = _short(s)
        raise ValueError('cannot store %s: %s is not ASCII with surrogate '
                         'escapes for the other bytes' % (where, what)) \
            from None


def _fullname_to_raw(s: str, where: str) -> str | bytes:
    # unicode, or the bytes surrogate escapes stand for.
    escapes = _ESCAPE.search(s) is not None
    others = _OTHER_SURROGATE.search(s) is not None
    if not escapes:
        return Unicode(s) if others else s
    if not others:
        try:
            return s.encode('ascii', 'surrogateescape')
        except UnicodeEncodeError:
            pass
    raise ValueError('cannot store %s: %s mixes text with bytes that did not '
                     'decode' % (where, _short(s)))


def _userdesc_to_raw(ud: UserDesc, where: str) -> Instance:
    state = {}
    for name, value in vars(ud).items():
        at = '%s.%s' % (where, name)
        if name not in _USERDESC_ATTRIBUTES:
            raise TypeError('cannot store the attribute %s of a UserDesc (%s)'
                            % (name, where))
        if name == 'digest':
            if value is not None and type(value) not in (bool, int):
                raise TypeError('cannot store a %s as %s'
                                % (type(value).__name__, at))
        elif type(value) is not str:
            raise TypeError('cannot store a %s as %s'
                            % (type(value).__name__, at))
        elif name == 'fullname':
            value = _fullname_to_raw(value, at)
        else:
            value = _pending_ascii(value, at, secret=name == 'password')
        state[name] = value
    return Instance(_USERDESC[0], _USERDESC[1], state)


def _record_to_raw(record: tuple[Any, ...]) -> tuple[Any, ...]:
    from Mailman.Message import Message
    from Mailman.UserDesc import UserDesc
    if type(record) is not tuple:
        raise TypeError('cannot store a %s as a pending record'
                        % type(record).__name__)
    out: list[Any] = []
    for i, x in enumerate(record):
        t = type(x)
        at = 'pending record %s[%d]' % (record[0], i)
        if i == 2 and record[0] == 'P':
            if not isinstance(x, Message):
                raise TypeError('cannot store a %s as the message of %s'
                                % (t.__name__, at))
            out.append(message_to_raw(x))
        elif t is str:
            out.append(_pending_ascii(x, at))
        elif x is None or t in _NUMBERS:
            out.append(x)
        elif t is UserDesc:
            out.append(_userdesc_to_raw(x, at))
        else:
            raise TypeError('cannot store a %s in %s' % (t.__name__, at))
    return tuple(out)


def dumps_pending(db: dict[str, Any], forms: PendingForms | None = None
                  ) -> bytes:
    """Return the pending database db (as loads_pending() gives it)
    pickled at protocol 0.

    Strings are written by the ASCII rule, a fullname as unicode.
    Raises ValueError for strings that cannot be (the message never
    shows a password or a cookie) and TypeError for other types.
    """
    if type(db) is not dict:
        raise TypeError('cannot store a %s as a pending database'
                        % type(db).__name__)
    raw: dict[bytes, Any] = {}
    for cookie, value in db.items():
        if type(cookie) is not str:
            raise TypeError('cannot store the key %s in a pending database'
                            % _short(cookie))
        key = _pending_ascii(cookie, 'a key of the pending database',
                             secret=True)
        if cookie == 'evictions':
            if type(value) is not dict:
                raise TypeError('cannot store a %s as the evictions'
                                % type(value).__name__)
            evictions = raw[key] = {}
            for k, when in value.items():
                if type(k) is not str or type(when) not in (int, float):
                    raise TypeError('cannot store an eviction %s'
                                    % _eviction_fault(k, when, (str,)))
                evictions[_pending_ascii(k, 'an eviction',
                                         secret=True)] = when
        elif cookie == 'version':
            if type(value) is not int:
                raise TypeError('cannot store a %s as the version'
                                % type(value).__name__)
            raw[key] = value
        else:
            form = forms.records.get(cookie) if forms is not None else None
            if form is not None and form[0] is value:
                raw[key] = _as_read(form[1], {})
            else:
                raw[key] = _record_to_raw(value)
    return dumps_pickle(raw, 0)


def dump_pending(db: dict[str, Any], fp: IO[bytes],
                 forms: PendingForms | None = None) -> None:
    fp.write(dumps_pending(db, forms))


def load_pending_subscriptions(fp: IO[bytes]) -> dict[int | str, Any]:
    """Read Mailman 2.0's pending_subscriptions.db from the binary file
    fp: a dict of int cookie to (address, password, digest, time) and
    'lastculltime' to an int, strings as str.
    """
    raw = load_marshal(fp)
    if type(raw) is not dict:
        raise CorruptDataError('pending subscriptions %s are not a dict'
                               % _short(raw))
    db: dict[int | str, Any] = {}
    for key, value in raw.items():
        if type(key) in (bytes, str) and _pending_str(key, 'key') \
                == 'lastculltime':
            if type(value) not in (int, float):
                raise CorruptDataError('lastculltime %s' % _short(value))
            db['lastculltime'] = value
            continue
        if type(key) is not int:
            raise CorruptDataError('pending subscription with a key of '
                                   'type %s' % type(key).__name__)
        if type(value) is not tuple:
            raise CorruptDataError('pending subscription %s is not a tuple'
                                   % _short(value))
        record = []
        for x in value:
            if type(x) in (bytes, str):
                x = _pending_str(x, 'a pending subscription')
            elif x is not None and type(x) not in _NUMBERS:
                raise CorruptDataError('%s in a pending subscription'
                                       % _short(x))
            record.append(x)
        db[key] = tuple(record)
    return db


# =====================================================================
# Queue files: queue entries and bounce events
#
# A queue entry holds two pickles: the message, then a dict of metadata.
# 2.1.39 pickled a message object at protocol 1 or its text at protocol
# 0; this always writes the text at protocol 0 (_parsemsg true).
# Header objects in the metadata (CookHeaders' origsubj etc.) are
# written as the text str() gave in Python 2.  Writing never refuses
# text, so that no message gets lost in the queues.
#
# Bounce events are a stream of (listname, address, (y, m, d), message)
# tuples at protocol 1.

__all__ += ['bounce_event_from_raw', 'dump_bounce_event',
            'dumps_queue_message', 'dumps_queue_metadata',
            'load_queue_entry', 'queue_metadata_from_raw',
            'queue_metadata_to_raw']

# 2.1.39 nests metadata no deeper than 2.
_QUEUE_DEPTH = 100


_RAW_BYTES = re.compile('([\udc80-\udcff]+)')


class _Charset:
    # A charset name, or a function giving one, called lazily; UTF-8
    # when there is none or no codec for it.
    def __init__(self, charset: str | Callable[[], str | None] | None) -> None:
        self.charset = charset

    def get(self) -> str:
        charset = self.charset
        if callable(charset):
            try:
                charset = charset()
            except Exception:
                charset = None
        try:
            charset = codecs.lookup(charset).name if charset else 'utf-8'
        except LookupError:
            charset = 'utf-8'
        self.charset = charset
        return charset


def _mixed_text_bytes(value: str, charset: _Charset) -> bytes:
    # Text mixing surrogate escapes with other non-ASCII characters
    # (Python 2 had a byte string there): raw bytes as they are, the
    # rest in charset, falling back to UTF-8.
    out = []
    for i, part in enumerate(_RAW_BYTES.split(value)):
        if i % 2:
            out.append(part.encode('ascii', 'surrogateescape'))
            continue
        try:
            out.append(part.encode(charset.get()))
        except UnicodeEncodeError:
            for c in part:
                try:
                    out.append(c.encode(charset.get()))
                except UnicodeEncodeError:
                    out.append(c.encode('utf-8', 'surrogatepass'))
    return b''.join(out)


def _queue_text_to_raw(value: str, charset: _Charset) -> bytes | str:
    # Never fails.
    try:
        return value.encode('ascii', 'surrogateescape')
    except UnicodeEncodeError:
        pass
    if _has_surrogates(value):
        return _mixed_text_bytes(value, charset)
    return str(value)


def _queue_to_raw(value: Any, memo: dict[int, Any], depth: int, where: str,
                  charset: _Charset) -> Any:
    # Shared values are converted once, by id (value keeps them alive).
    from email.header import Header
    t = type(value)
    if t in (type(None), bool, int, float, bytes):
        return value
    if isinstance(value, str):
        if id(value) not in memo:
            memo[id(value)] = _queue_text_to_raw(value, charset)
        return memo[id(value)]
    if isinstance(value, Header):
        from Mailman.Message import py2_header_text
        return _queue_text_to_raw(py2_header_text(value), charset)
    if id(value) in memo:
        return memo[id(value)]
    if depth >= _QUEUE_DEPTH:
        raise ValueError('cannot store %s: nested deeper than %d levels'
                         % (where, _QUEUE_DEPTH))
    depth += 1
    if t is list:
        raw: Any = [_queue_to_raw(x, memo, depth, where, charset)
                    for x in value]
    elif t is tuple:
        raw = tuple([_queue_to_raw(x, memo, depth, where, charset)
                     for x in value])
    elif t is dict:
        raw = {}
        for k, v in value.items():
            item = '%s, key %s' % (where, _short(k))
            rk = _queue_to_raw(k, memo, depth, item, charset)
            if rk in raw:
                from Mailman.Logging.Syslog import syslog
                syslog('error', 'queue metadata (%s): keys stored as the '
                       'same string, the later one kept', item)
            raw[rk] = _queue_to_raw(v, memo, depth, item, charset)
    else:
        raise TypeError('cannot store a %s in queue metadata (%s)'
                        % (t.__name__, where))
    memo[id(value)] = raw
    return raw


def queue_metadata_to_raw(data: dict[str, Any],
                          charset: str | Callable[[], str | None] | None = None
                          ) -> dict[Any, Any]:
    """Return the raw form of the metadata dict data, as 2.1.39 stores it.

    A str is written as bytes if ASCII plus surrogate escapes, as
    unicode otherwise; text mixing both is written as bytes, the other
    characters in charset (a name, or a function called lazily) or UTF-8.
    Of two keys written as the same string the later one is kept and
    logged.  Text is never refused; other types raise TypeError.
    """
    if type(data) is not dict:
        raise TypeError('queue metadata must be a dict, not %s'
                        % type(data).__name__)
    return _queue_to_raw(data, {}, 0, 'metadata', _Charset(charset))


def dumps_queue_metadata(data: dict[str, Any], protocol: int = 0,
                         charset: str | Callable[[], str | None] | None = None
                         ) -> bytes:
    return dumps_pickle(queue_metadata_to_raw(data, charset), protocol)


def _queue_from_raw(raw: Any, memo: dict[int, Any], depth: int) -> Any:
    t = type(raw)
    if t is bytes:
        if id(raw) not in memo:
            memo[id(raw)] = raw.decode('ascii', 'surrogateescape')
        return memo[id(raw)]
    if t in (str, type(None), bool, int, float):
        return raw
    if isinstance(raw, Instance):
        if (raw.module, raw.name) not in _HEADER_CLASSES:
            raise CorruptDataError('%s.%s in queue metadata'
                                   % (raw.module, raw.name))
        return _Py2Header.from_state(raw).encode().decode(
            'ascii', 'surrogateescape')
    if id(raw) in memo:
        return memo[id(raw)]
    if depth >= _QUEUE_DEPTH:
        raise CorruptDataError('queue metadata nested deeper than %d levels'
                               % _QUEUE_DEPTH)
    depth += 1
    if t is list:
        value: Any = [_queue_from_raw(x, memo, depth) for x in raw]
    elif t is tuple:
        value = tuple([_queue_from_raw(x, memo, depth) for x in raw])
    elif t is dict:
        value = {}
        for k, v in raw.items():
            value[_queue_from_raw(k, memo, depth)] = _queue_from_raw(
                v, memo, depth)
    else:
        raise CorruptDataError('%s in queue metadata' % _short(raw))
    memo[id(raw)] = value
    return value


def queue_metadata_from_raw(raw: Any) -> dict[str, Any]:
    """Return the metadata dict for its raw form (from a queue entry or a
    pre-2.1.5 .db file): byte strings as str with surrogate escapes, a
    Python 2 Header as its text.  Raises CorruptDataError.
    """
    if type(raw) is not dict:
        raise CorruptDataError('queue metadata %s is not a dict'
                               % _short(raw))
    try:
        return _queue_from_raw(raw, {}, 0)
    except RecursionError as e:
        raise CorruptDataError('queue metadata nested too deeply for the '
                               'stack') from e


def dumps_queue_message(msg: bytes | str | email.message.Message
                        ) -> bytes:
    """Return the message of a queue entry, a message or its text, pickled
    as its text (a Python 2 str) at protocol 0.

    A str is written as UTF-8 with surrogate escapes as their bytes, as
    the mail scripts decode their input.
    """
    if type(msg) is bytes:
        text = msg
    elif isinstance(msg, str):
        try:
            text = msg.encode('utf-8', 'surrogateescape')
        except UnicodeEncodeError:
            text = _mixed_text_bytes(msg, _Charset('utf-8'))
    else:
        text = message_to_raw(msg)
    return dumps_pickle(text, 0)


def load_queue_entry(fp: IO[bytes]) -> tuple[Message, dict[str, Any]]:
    """Read a queue entry from the binary file fp: return (msg, data).

    fp is left after the second pickle.  Raises CorruptDataError, also
    for an entry without metadata (pre-2.1.5 .pck files).
    """
    rawmsg = load_pickle(fp)
    data = queue_metadata_from_raw(load_pickle(fp))
    if type(rawmsg) is str:
        rawmsg = rawmsg.encode('ascii', 'surrogateescape')
    return message_from_raw(rawmsg), data


def dump_bounce_event(event: tuple[str, str, tuple[int, ...],
                                   email.message.Message],
                      fp: IO[bytes]) -> None:
    """Append event, (listname, address, (year, month, day), msg), to the
    binary file fp."""
    listname, addr, day, msg = event
    charset = _Charset(None)
    raw = (_queue_text_to_raw(listname, charset),
           _queue_text_to_raw(addr, charset), tuple(day),
           message_to_raw(msg))
    fp.write(dumps_pickle(raw, 1))


def bounce_event_from_raw(raw: Any
                          ) -> tuple[str, str, tuple[int, int, int],
                                     Message]:
    """Return (listname, address, (year, month, day), msg) for the raw
    form of a bounce event.  Raises CorruptDataError."""
    if type(raw) is not tuple or len(raw) != 4:
        raise CorruptDataError('bounce event %s' % _short(raw))
    listname, addr, day, msg = raw
    if (type(day) is not tuple or len(day) != 3
            or [type(x) for x in day] != [int] * 3):
        raise CorruptDataError('bounce event day %s' % _short(day))
    return (_text(listname), _text(addr), day, message_from_raw(msg))


# =====================================================================
# Administrative requests: request.pck and request.db
#
# ListAdmin keeps the requests that wait for a moderator in a dict,
# pickled at protocol 1 (request.pck) or, before 2.1.5, marshalled
# (request.db): {id: (op, info), 'version': (0, 1)}, where op is 1 for
# a held message, 2 for a subscription and 3 for an unsubscription:
#
#   1  (time, sender, subject, reason, filename, msgdata)
#   2  (time, address, fullname, password, digest, language)
#   3  address
#
# Strings are byte strings, except the full name of a subscription
# (unicode since 2.1.3).  Only the subject, the reason and the metadata's
# rejection notice and topic names are text in the list's charset.
# The older layouts (Mailman 2.0, bare info tuples of 2.1.5 to 2.1.11)
# are read as they are for ListAdmin._UpdateRecords().

__all__ += ['RequestForms', 'dump_requests', 'dumps_requests',
            'load_requests', 'loads_requests']

_HELDMSG = 1
_SUBSCRIPTION = 2
_UNSUBSCRIPTION = 3


class _BytesRule(_StrRule):
    # As _AsciiRule, but other characters go in the list's charset or
    # UTF-8 instead of being refused.
    def encode(self, s: str, ctx: _Context) -> bytes:
        try:
            return s.encode(ctx.charset, 'surrogateescape')
        except UnicodeEncodeError:
            pass
        out = []
        for c in s:
            try:
                out.append(c.encode(ctx.charset, 'surrogateescape'))
            except UnicodeEncodeError:
                out.append(c.encode('utf-8'))
        return b''.join(out)


_BYTES = _BytesRule('BYTES', ascii=True)
_MSGDATA: Any = object()
# The metadata keys whose strings are text in the list's charset.
_MSGDATA_TEXT = frozenset(['rejection_notice', 'topichits'])


class _Field:
    __slots__ = ('rule', 'name')

    def __init__(self, rule: _StrRule, name: str) -> None:
        self.rule = rule
        self.name = name


_TIME = _Field(_BYTES, 'time')
_DIGEST = _Field(_BYTES, 'digest')
_ADDRESS = _Field(_ASCII, 'address')
_PASSWORD = _Field(_ASCII, 'password')
_LANGUAGE = _Field(_ASCII, 'language')


class _SubjectRule(_StrRule):
    # In the language's own charset (US-ASCII for English, not
    # ISO-8859-1), so raw header bytes stay surrogate escapes, which
    # the pages write out as Python 2 did.
    def decode(self, raw: Any, ctx: _Context) -> str:
        if type(raw) is str:
            return raw
        return raw.decode(ctx.subject_charset or ctx.charset,
                          'surrogateescape')

    def encode(self, s: str, ctx: _Context) -> bytes:
        if ctx.subject_charset:
            try:
                return s.encode(ctx.subject_charset, 'surrogateescape')
            except UnicodeEncodeError:
                pass
        return _encode_text(s, ctx.charset)


# The sender is _BYTES, not text: admindb adds it to the ban and
# *_these_nonmembers lists (ASCII rule), so raw 8-bit bytes must stay.
_HELD_RULES = (_TIME, _Field(_BYTES, 'sender'),
               _Field(_SubjectRule('SUBJECT'), 'subject'),
               _Field(_TEXT, 'reason'), _Field(_ASCII, 'filename'),
               _MSGDATA)
_SUBSCRIPTION_RULES = {
    6: (_TIME, _ADDRESS, _Field(_NAME, 'fullname'), _PASSWORD, _DIGEST,
        _LANGUAGE),
    5: (_TIME, _ADDRESS, _PASSWORD, _DIGEST, _LANGUAGE),     # Mailman 2.0
    4: (_TIME, _ADDRESS, _PASSWORD, _DIGEST),                # Mailman 2.0
}


class RequestForms:
    """The raw entries load_requests() read, by key: dump_requests()
    writes an entry as read while it still reads as the value written.
    """

    def __init__(self) -> None:
        self.entries: dict[int | str, Any] = {}

    def __repr__(self) -> str:
        return '<RequestForms of %d entries>' % len(self.entries)


def _info_rules(op: int, info: Any) -> Any:
    if type(info) is not tuple:
        return _BYTES
    if op == _HELDMSG and len(info) in (5, 6):
        return _HELD_RULES[:len(info)]
    if op == _SUBSCRIPTION and len(info) in _SUBSCRIPTION_RULES:
        return _SUBSCRIPTION_RULES[len(info)]
    return _BYTES


def _entry_rules(entry: Any) -> Any:
    # For a raw entry or a decoded one (same shape), telling the layouts
    # apart as ListAdmin._UpdateRecords() does.
    if type(entry) is not tuple:
        return _BYTES
    if len(entry) == 2 and type(entry[0]) is int:
        if entry[0] == _UNSUBSCRIPTION:
            return (None, _ADDRESS)
        return (None, _info_rules(entry[0], entry[1]))
    if len(entry) == 6:
        # A bare info of 2.1.5 to 2.1.11; a digest flag makes it a
        # subscription.
        if entry[4] in (0, 1):
            return _info_rules(_SUBSCRIPTION, entry)
        return _info_rules(_HELDMSG, entry)
    return _BYTES


def _py2_header_raw_text(raw: Any) -> Any:
    if (isinstance(raw, Instance)
            and (raw.module, raw.name) in _HEADER_CLASSES):
        return _Py2Header.from_state(raw).encode()
    return raw


def _decode_msgdata(raw: Any, ctx: _Context) -> Any:
    if type(raw) is not dict:
        return _decode(raw, _BYTES, ctx, {}, 1)
    msgdata = {}
    for k, v in raw.items():
        key = _decode(k, _BYTES, ctx, {}, 1)
        rule = _TEXT if key in _MSGDATA_TEXT else _BYTES
        v = _py2_header_raw_text(v)
        if type(v) is dict:
            v = {dk: _py2_header_raw_text(dv) for dk, dv in v.items()}
        msgdata[key] = _decode(v, rule, ctx, {}, 2)
    if len(msgdata) < len(raw):
        raise CorruptDataError('metadata keys that read as the same text: '
                               '%s' % _short(raw))
    return msgdata


def _decode_entry(raw: Any, rules: Any, ctx: _Context) -> Any:
    # A fresh memo for each value: temporaries (Header texts) must not
    # be mistaken for others by their id.
    if rules is _MSGDATA:
        return _decode_msgdata(raw, ctx)
    if type(rules) is tuple:
        return tuple([_decode_entry(x, r, ctx)
                      for x, r in zip(raw, rules)])
    if rules is None:
        rules = _BYTES
    elif type(rules) is _Field:
        rules = rules.rule
    return _decode(raw, rules, ctx, {}, 1)


def _requests_context(language: str, data_version: int | None
                      ) -> _Context:
    # 2.1.39's update recodes the configuration of a Russian or Romanian
    # list but not its requests, so use the charset of data_version.
    ctx = _Context(language, {})
    if _is_us_ascii(language):
        ctx.subject_charset = 'us-ascii'
    if (type(data_version) is int and data_version < _RECODED_BEFORE
            and language in _OLD_CHARSETS):
        from Mailman import Utils
        if Utils.GetCharSet(language) == 'utf-8':
            ctx.charset = _OLD_CHARSETS[language]
    return ctx


def loads_requests(data: Buffer, language: str, marshalled: bool = False,
                   forms: RequestForms | None = None,
                   data_version: int | None = None
                   ) -> dict[int | str, Any]:
    """As load_requests(), from the bytes data."""
    raw = loads_marshal(data) if marshalled else loads_pickle(data)
    if type(raw) is not dict:
        raise CorruptDataError('requests database that is not a dict: %s'
                               % _short(raw))
    ctx = _requests_context(language, data_version)
    if forms is not None:
        forms.entries.clear()
    db = {}
    for key, entry in raw.items():
        if type(key) is int:
            pass
        elif type(key) in (bytes, str):
            key = _ascii_name(key)
            assert key is not None
            if not key.isascii():
                raise CorruptDataError('requests key %s is not ASCII'
                                       % _short(key))
            if key in db:
                raise CorruptDataError('requests key %s stored twice' % key)
        else:
            raise CorruptDataError('requests key %s' % _short(key))
        db[key] = _decode_entry(entry, _entry_rules(entry), ctx)
        if forms is not None:
            forms.entries[key] = entry
    return db


def load_requests(fp: IO[bytes], language: str, marshalled: bool = False,
                  forms: RequestForms | None = None,
                  data_version: int | None = None
                  ) -> dict[int | str, Any]:
    """Read a list's request.pck (or, with marshalled true, request.db)
    from the binary file fp and return its requests as a dict.

    Byte strings are decoded with surrogateescape by their place in the
    entry: as ASCII, or in the list's charset (see _requests_context())
    for the text fields.  A Python 2 Header in the metadata becomes its
    text.  forms, a RequestForms, is filled for dump_requests().
    Raises CorruptDataError.
    """
    return loads_requests(fp.read(), language, marshalled, forms,
                          data_version)


def _plain(value: Any, depth: int = 0) -> Any:
    # value with each email Header replaced by the text Python 2's str()
    # gave of it.
    t = type(value)
    if t in _SCALARS or t is Instance:
        return value
    if depth >= _CONFIG_DEPTH:
        raise ValueError('value nested deeper than %d levels'
                         % _CONFIG_DEPTH)
    if t is list:
        return [_plain(x, depth + 1) for x in value]
    if t is tuple:
        return tuple([_plain(x, depth + 1) for x in value])
    if t is dict:
        return {_plain(k, depth + 1): _plain(v, depth + 1)
                for k, v in value.items()}
    import email.header
    if t is email.header.Header:
        from Mailman.Message import py2_header_text
        return py2_header_text(value)
    raise TypeError('cannot store a %s in the requests database' % t.__name__)


def _encode_msgdata(msgdata: Any, ctx: _Context, where: str) -> Any:
    if type(msgdata) is not dict:
        return _encode(_plain(msgdata), _BYTES, ctx, {}, 1, where)
    raw = {}
    dropped = []
    for k, v in msgdata.items():
        try:
            key = _encode(_plain(k), _BYTES, ctx, {}, 1, where)
            rule = _TEXT if k in _MSGDATA_TEXT else _BYTES
            value = _encode(_plain(v), rule, ctx, {}, 2,
                            '%s, metadata %s' % (where, _short(k)))
        except (TypeError, ValueError):
            dropped.append(str(k))
            continue
        raw[key] = value
    if len(raw) < len(msgdata) - len(dropped):
        raise ValueError('metadata in %s with keys that are stored as the '
                         'same string' % where)
    if dropped:
        # Python 2 pickled whatever a handler put there.
        from Mailman.Logging.Syslog import syslog
        syslog('error', '%s: metadata not stored: %s', where,
               ', '.join(sorted(dropped)))
    return raw


def _encode_entry(value: Any, rules: Any, ctx: _Context, where: str
                  ) -> Any:
    # A fresh memo for each value: _plain() makes temporary copies.
    if rules is _MSGDATA:
        return _encode_msgdata(value, ctx, where)
    if type(rules) is tuple:
        return tuple([_encode_entry(x, r, ctx, where)
                      for x, r in zip(value, rules)])
    if rules is None:
        rules = _BYTES
    elif type(rules) is _Field:
        where = '%s, %s' % (where, rules.name)
        rules = rules.rule
    return _encode(_plain(value), rules, ctx, {}, 1, where)


def dumps_requests(db: dict[int | str, Any], language: str,
                   forms: RequestForms | None = None,
                   data_version: int | None = None,
                   listname: str | None = None) -> bytes:
    """Return the requests database db (as load_requests() gives it) as
    the bytes of a request.pck (protocol 1).

    Strings are written by the same rules load_requests() reads them by.
    Metadata items that cannot be stored are dropped and logged with
    listname; an entry that forms recorded is written as read while
    unchanged (also once _UpdateRecords() wrapped a bare info tuple).
    Raises TypeError and ValueError for what cannot be stored.
    """
    ctx = _requests_context(language, data_version)
    raw: dict[int | bytes, Any] = {}
    read: dict[int, Any] = {}
    for key, entry in db.items():
        if type(key) is int:
            rawkey: int | bytes = key
        elif type(key) is str and key.isascii():
            rawkey = key.encode('ascii')
        else:
            raise TypeError('requests key %s is not an int or an ASCII str'
                            % _short(key))
        if rawkey in raw:
            raise ValueError('requests key %s given twice' % _short(key))
        rules = _entry_rules(entry)
        kept = _NOTHING
        if forms is not None:
            kept = forms.entries.get(key, _NOTHING)
        if kept is not _NOTHING and _same(
                _decode_entry(kept, _entry_rules(kept), ctx), entry):
            rawentry = _as_read(kept, read)
        elif (kept is not _NOTHING and type(kept) is tuple
                and len(kept) == 6 and type(entry) is tuple
                and len(entry) == 2 and type(entry[0]) is int
                and _same(_decode_entry(kept, _entry_rules(kept), ctx),
                          entry[1])):
            rawentry = (entry[0], _as_read(kept, read))
        else:
            where = 'request %s' % _short(key)
            if listname:
                where = '%s %s' % (listname, where)
            rawentry = _encode_entry(entry, rules, ctx, where)
        raw[rawkey] = rawentry
    return dumps_pickle(raw, 1)


def dump_requests(db: dict[int | str, Any], fp: IO[bytes], language: str,
                  forms: RequestForms | None = None,
                  data_version: int | None = None,
                  listname: str | None = None) -> None:
    fp.write(dumps_requests(db, language, forms, data_version, listname))


# =====================================================================
# Archive databases: pipermail.pck, the indexes and the articles
#
# pipermail.pck is HyperArchive.getstate() at protocol 0: ASCII byte
# strings, ints and lists and dicts of them.
#
# Each volume has five marshalled index dicts, database/<volume>-<index>:
#
#     article   msgid -> the article pickled at protocol 0 (a str)
#     date      (date, msgid) -> msgid
#     author    (author, date, msgid) -> msgid
#     subject   (subject, date, msgid) -> msgid
#     thread    (thread key, msgid) -> msgid
#
# All strings are byte strings except author and subject (unicode since
# 2.1.9).  DumbBTree sorts keys as Python 2 compares them, which fails
# for an index mixing unicode with 8-bit byte strings (an old archive
# continued by a later release).
#
# An article is a classic HyperArch.Article whose strings are byte
# strings, except the values of 'decoded' (unicode).
#
# Byte strings are read as text in the list's charset with
# surrogateescape; ArchiveIndexForms keeps unchanged keys and values,
# and their sort order, as read.

__all__ += ['ARCHIVE_INDEXES', 'ArchiveIndexForms', 'ByteString',
            'archive_sort_key',
            'dumps_archive_index', 'dumps_article', 'dumps_pipermail_state',
            'loads_archive_index', 'loads_article', 'loads_pipermail_state']

ARCHIVE_INDEXES = ('date', 'author', 'subject', 'article', 'thread')
_ARTICLE = ('Mailman.Archiver.HyperArch', 'Article')
# 2.1.39 nests no deeper than 2.
_ARCHIVE_DEPTH = 100
# The article index has plain string keys.
_KEY_LENGTHS: dict[str | None, int] = {'date': 2, 'author': 3, 'subject': 3,
                                       'thread': 2}
# The indexes whose first key item 2.1.39 stores as unicode.
_UNICODE_FIRST = frozenset(['author', 'subject'])


class ByteString(str):
    """A str to be written as a Python 2 byte string in the list's charset
    where the rules would write unicode.

    For author/subject index keys of articles without a decoded header,
    and for config values Python 2 code kept as bytes (names stored by
    bin/add_members and bin/sync_members).
    """

    __slots__ = ()


def _archive_codec(charset: str) -> str:
    try:
        codecs.lookup(charset)
    except (LookupError, TypeError):
        return 'us-ascii'
    return charset


def _archive_text(raw: Any, codec: str, where: str,
                  memo: dict[int, tuple[Any, Any]], depth: int = 0) -> Any:
    # Shared parts are converted once, by id (memo keeps them alive), so
    # memory stays proportional to the raw value.
    t = type(raw)
    if raw is None or t in (str, bool, int, float):
        return raw
    key = id(raw)
    if key in memo:
        return memo[key][1]
    if t is bytes:
        value = raw.decode(codec, 'surrogateescape')
    elif depth >= _ARCHIVE_DEPTH:
        raise CorruptDataError('%s nested too deeply' % where)
    elif t is list:
        value = [_archive_text(x, codec, where, memo, depth + 1)
                 for x in raw]
    elif t is tuple:
        value = tuple([_archive_text(x, codec, where, memo, depth + 1)
                       for x in raw])
    elif t is dict:
        value = {}
        for k, v in raw.items():
            k = _archive_text(k, codec, where, memo, depth + 1)
            if k in value:
                raise CorruptDataError('%s with keys that read as the same '
                                       'text' % where)
            value[k] = _archive_text(v, codec, where, memo, depth + 1)
    else:
        raise CorruptDataError('%s in %s' % (_short(raw), where))
    memo[key] = raw, value
    return value


def _archive_raw(value: Any, codec: str, where: str,
                 memo: dict[int, tuple[Any, Any]], depth: int = 0) -> Any:
    t = type(value)
    if value is None or t in (bytes, bool, int, float):
        return value
    key = id(value)
    if key in memo:
        return memo[key][1]
    if t is str or t is ByteString:
        try:
            raw = value.encode(codec, 'surrogateescape')
        except UnicodeEncodeError:
            raise ValueError('cannot store %s in %s: it is not text in %s'
                             % (_short(value), where, codec)) from None
    elif depth >= _ARCHIVE_DEPTH:
        raise ValueError('cannot store %s: nested too deeply' % where)
    elif t is list:
        raw = [_archive_raw(x, codec, where, memo, depth + 1) for x in value]
    elif t is tuple:
        raw = tuple([_archive_raw(x, codec, where, memo, depth + 1)
                     for x in value])
    elif t is dict:
        raw = {_archive_raw(k, codec, where, memo, depth + 1):
               _archive_raw(v, codec, where, memo, depth + 1)
               for k, v in value.items()}
    else:
        raise TypeError('cannot store a %s in %s' % (t.__name__, where))
    memo[key] = value, raw
    return raw


def _unicode_text(value: Any, where: str) -> str:
    if type(value) is not str:
        raise TypeError('cannot store a %s as %s' % (type(value).__name__,
                                                     where))
    if _has_surrogates(value):
        raise ValueError('cannot store %s as %s: it holds bytes that did '
                         'not decode' % (_short(value), where))
    return value


def loads_pipermail_state(data: Buffer) -> dict[str, Any]:
    """Return the archive state dict in data (a pipermail.pck), byte
    strings as ASCII with surrogate escapes.  Raises CorruptDataError.
    """
    raw = loads_pickle(data)
    if type(raw) is not dict:
        raise CorruptDataError('archive state %s is not a dict' % _short(raw))
    state = {}
    memo: dict[int, tuple[Any, Any]] = {}
    for key, value in raw.items():
        name = _ascii_name(key)
        if name is None or name in state:
            raise CorruptDataError('archive state with the name %s'
                                   % _short(key))
        state[name] = _archive_text(value, 'ascii', 'archive state %s'
                                    % name, memo)
    return state


def dumps_pipermail_state(state: dict[str, Any]) -> bytes:
    """Return the archive state pickled for pipermail.pck (protocol 0),
    every str as a byte string by the ASCII rule.
    """
    if type(state) is not dict:
        raise TypeError('cannot store a %s as the state of an archive'
                        % type(state).__name__)
    raw = {}
    memo: dict[int, tuple[Any, Any]] = {}
    for name, value in state.items():
        if type(name) is not str:
            raise TypeError('cannot store the name %s in the state of an '
                            'archive' % _short(name))
        where = 'the archive state %s' % name
        raw[_archive_raw(name, 'ascii', where, memo)] = _archive_raw(
            value, 'ascii', where, memo)
    return dumps_pickle(raw, 0)


def loads_article(data: Buffer, charset: str) -> dict[str, Any]:
    """Return the state of the article pickled in data (a value of an
    article index), byte strings as text in charset with surrogateescape,
    for HyperArch.Article.__setstate__().  Raises CorruptDataError.
    """
    raw = loads_pickle(data)
    if (not isinstance(raw, Instance) or (raw.module, raw.name) != _ARTICLE
            or type(raw.state) is not dict):
        raise CorruptDataError('not a pickled article: %s' % _short(raw))
    codec = _archive_codec(charset)
    memo: dict[int, tuple[Any, Any]] = {}
    return {name: _archive_text(value, codec, 'article attribute %s' % name,
                                memo)
            for name, value in raw.state.items()}


def dumps_article(state: dict[str, Any], charset: str) -> bytes:
    """Return the article with the given __getstate__() state pickled as
    an article index value (protocol 0): the values of 'decoded' as
    unicode, every other str as a byte string in charset.
    """
    if type(state) is not dict:
        raise TypeError('cannot store a %s as an article'
                        % type(state).__name__)
    codec = _archive_codec(charset)
    raw = {}
    memo: dict[int, tuple[Any, Any]] = {}
    for name, value in state.items():
        if type(name) is not str or not name.isascii():
            raise TypeError('cannot store the attribute %s of an article'
                            % _short(name))
        where = 'article attribute %s' % name
        if name == 'decoded':
            if type(value) is not dict:
                raise TypeError('cannot store a %s as %s'
                                % (type(value).__name__, where))
            value = {_archive_raw(k, 'ascii', where, {}):
                     _unicode_text(v, '%s[%s]' % (where, _short(k)))
                     for k, v in value.items()}
        else:
            value = _archive_raw(value, codec, where, memo)
        raw[name] = value
    return dumps_pickle(Instance(_ARTICLE[0], _ARTICLE[1], raw), 0)


class ArchiveIndexForms:
    """The raw keys and values loads_archive_index() read, for
    dumps_archive_index() and archive_sort_key()."""

    def __init__(self) -> None:
        # key -> (raw key, raw value, value)
        self.entries: dict[Any, tuple[Any, Any, Any]] = {}

    def __repr__(self) -> str:
        return '<ArchiveIndexForms of %d keys>' % len(self.entries)


def _index_key_fault(raw: Any, index: str | None) -> str | None:
    if index == 'article':
        return None if type(raw) in (bytes, str) else 'is not a string'
    length = _KEY_LENGTHS.get(index)
    if length is None:
        return None
    if (type(raw) is not tuple or len(raw) != length
            or any(type(x) not in (bytes, str) for x in raw)):
        return 'is not a tuple of %d strings' % length
    return None


def loads_archive_index(data: Buffer, charset: str, index: str | None = None,
                        forms: ArchiveIndexForms | None = None
                        ) -> dict[Any, Any]:
    """Return the dict in data, a database/<volume>-<index> file.

    index is one of ARCHIVE_INDEXES, or None for any marshalled dict.
    Byte strings become text in charset with surrogateescape, except
    the pickled articles of the article index.  Raises CorruptDataError.
    """
    raw = loads_marshal(data)
    if type(raw) is not dict:
        raise CorruptDataError('archive index %s is not a dict'
                               % _short(raw))
    codec = _archive_codec(charset)
    where = 'archive index %s' % (index or '')
    out: dict[Any, Any] = {}
    memo: dict[int, tuple[Any, Any]] = {}
    for k, v in raw.items():
        fault = _index_key_fault(k, index)
        if fault is not None:
            raise CorruptDataError('a key of %s %s: %s'
                                   % (where, fault, _short(k)))
        key = _archive_text(k, codec, where, memo)
        if key in out:
            raise CorruptDataError('%s with keys that read as the same text'
                                   % where)
        if index == 'article':
            if type(v) is not bytes:
                raise CorruptDataError('%s with the value %s'
                                       % (where, _short(v)))
            value = v
        else:
            if index is not None and type(v) not in (bytes, str):
                raise CorruptDataError('%s with the value %s'
                                       % (where, _short(v)))
            value = _archive_text(v, codec, where, memo)
        out[key] = value
        if forms is not None:
            forms.entries[key] = (k, v, value)
    return out


def _index_key_to_raw(key: Any, codec: str, index: str | None) -> Any:
    where = 'a key of the archive index %s' % (index or '')
    fault = None
    if index == 'article':
        if type(key) is not str:
            fault = True
    elif index in _KEY_LENGTHS:
        fault = (type(key) is not tuple or len(key) != _KEY_LENGTHS[index]
                 or any(type(x) not in (str, ByteString) for x in key))
    if fault:
        raise TypeError('cannot store %s as %s' % (_short(key), where))
    if index in _UNICODE_FIRST and type(key[0]) is not ByteString:
        return ((_unicode_text(key[0], where),)
                + _archive_raw(key[1:], codec, where, {}))
    return _archive_raw(key, codec, where, {})


def _py2_order(raw: Any) -> Any:
    # Latin-1 keeps the byte order and equals unicode where ASCII.
    t = type(raw)
    if t is bytes:
        return raw.decode('latin-1')
    if t is tuple:
        return tuple([_py2_order(x) for x in raw])
    return raw


def archive_sort_key(key: Any, charset: str, index: str | None = None,
                     forms: ArchiveIndexForms | None = None) -> Any:
    """Return a sort key ordering index keys as Python 2 sorted their raw
    form; where Python 2 could not compare (8-bit bytes vs unicode),
    bytes sort as Latin-1.
    """
    form = forms.entries.get(key) if forms is not None else None
    if form is not None:
        return _py2_order(form[0])
    return _py2_order(_index_key_to_raw(key, _archive_codec(charset), index))


def dumps_archive_index(data: dict[Any, Any], charset: str,
                        index: str | None = None,
                        forms: ArchiveIndexForms | None = None) -> bytes:
    """Return the index data marshalled as DumbBTree stores it.

    Keys (and unchanged values) that forms recorded are written as read;
    others as 2.1.39 stores them.
    """
    if type(data) is not dict:
        raise TypeError('cannot store a %s as an archive index'
                        % type(data).__name__)
    codec = _archive_codec(charset)
    where = 'the archive index %s' % (index or '')
    raw = {}
    for key, value in data.items():
        form = forms.entries.get(key) if forms is not None else None
        if form is not None:
            rawkey = form[0]
        else:
            rawkey = _index_key_to_raw(key, codec, index)
        if form is not None and form[2] is value:
            rawvalue = form[1]
        elif index == 'article':
            if type(value) is not bytes:
                raise TypeError('cannot store a %s in %s'
                                % (type(value).__name__, where))
            rawvalue = value
        elif index is not None and type(value) is not str:
            raise TypeError('cannot store a %s in %s'
                            % (type(value).__name__, where))
        else:
            rawvalue = _archive_raw(value, codec, where, {})
        raw[rawkey] = rawvalue
    return dumps_marshal(raw)


# =====================================================================
# Data as Python 2 showed it, for the commands of bin/

__all__ += ['ascii_name', 'load_objects', 'py2repr', 'py2str',
            'stored_values']


def load_objects(fp: IO[bytes], marshal: bool = False) -> Iterable[Any]:
    """Return the raw objects stored in the binary file fp: one (or none)
    for marshal, a queue entry's message and metadata, or a stream of
    pickles.  Raises CorruptDataError.
    """
    if marshal:
        data: Any = fp.read()
        if not data:
            return []
        return [loads_marshal(data)]
    try:
        msg, data = load_queue_entry(fp)
        entry = not fp.read(1)
    except CorruptDataError:
        entry = False
    if entry:
        return [msg, queue_metadata_to_raw(data)]
    fp.seek(0)
    return load_pickles(fp)


def py2str(obj: Any) -> str:
    """What str() of obj, a value in the raw form, gave in Python 2."""
    if isinstance(obj, bytes):
        return obj.decode('ascii', 'surrogateescape')
    if isinstance(obj, str):
        return obj
    if isinstance(obj, float):
        s = '%.12g' % obj
        if s.lstrip('-').isdigit():
            s += '.0'
        return s
    return py2repr(obj)


def py2repr(obj: Any) -> str:
    """What repr() of obj, a value in the raw form, gave in Python 2,
    with dict items sorted as pprint does."""
    if isinstance(obj, bytes):
        return repr(obj)[1:]
    if isinstance(obj, str):
        return 'u' + ascii(obj)
    if isinstance(obj, Instance):
        return _instance_repr(obj)
    if isinstance(obj, dict):
        return '{%s}' % ', '.join(
            '%s: %s' % (py2repr(k), py2repr(v))
            for k, v in sorted(obj.items(), key=py2_sortkey))
    if isinstance(obj, list):
        return '[%s]' % ', '.join(py2repr(x) for x in obj)
    if isinstance(obj, tuple):
        if len(obj) == 1:
            return '(%s,)' % py2repr(obj[0])
        return '(%s)' % ', '.join(py2repr(x) for x in obj)
    if isinstance(obj, int) and not isinstance(obj, bool) and \
            not -2**63 <= obj < 2**63:
        return repr(obj) + 'L'
    if isinstance(obj, (bool, int, float, type(None))):
        return repr(obj)
    # The message of a queue entry: Mailman.Message.Message shows its
    # text, with an envelope header.
    return str(obj)


def py2_sortkey(item: tuple[Any, Any]) -> tuple[int, Any]:
    """Sort key of a dict item for py2repr(): None, numbers, others."""
    key = item[0]
    if key is None:
        return (0, 0)
    if isinstance(key, (bool, int, float)):
        return (1, key)
    if isinstance(key, bytes):
        return (2, key.decode('latin-1'))
    if isinstance(key, str):
        return (2, key)
    return (3, py2repr(key))


def _instance_repr(inst: Instance) -> str:
    # The __repr__() of the classes that have one, else what Python 2
    # showed for a classic instance (without its address).
    state = inst.state if isinstance(inst.state, dict) else {}

    def get(name: str) -> str:
        return py2str(state.get(name, 'n/a'))
    if (inst.module, inst.name) == ('Mailman.Bouncer', '_BounceInfo'):
        return """\
<bounce info for member %s
        current score: %s
        last bounce date: %s
        email notices left: %s
        last notice date: %s
        confirmation cookie: %s
        >""" % (get('member'), get('score'), get('date'),
                get('noticesleft'), get('lastnotice'), get('cookie'))
    if (inst.module, inst.name) == ('Mailman.UserDesc', 'UserDesc'):
        digest = state.get('digest', 'n/a')
        if digest == 0:
            digest = 'no'
        elif digest == 1:
            digest = 'yes'
        secret = []
        for name in ('fullname', 'password'):
            value = state.get(name, 'n/a')
            if isinstance(value, str):
                value = value.encode('ascii', 'replace')
            secret.append(py2str(value))
        return '<UserDesc %s (%s) [%s] [digest? %s] [%s]>' % (
            get('address'), secret[0], secret[1], py2str(digest),
            get('language'))
    try:
        return str(message_from_raw(inst))
    except CorruptDataError:
        return '<%s.%s instance>' % (inst.module, inst.name)


def stored_values(mlist: MailList) -> dict[str, Any]:
    """Return the attributes of mlist as its config.pck stores them, in
    the raw form (with Python 2's types), as a dict keyed by name."""
    config = {}
    for key, value in vars(mlist).items():
        if key[0] == '_' or callable(value):
            continue
        config[key] = value
    raw = loads_pickle(dumps_config(config, mlist._config_forms))
    return dict([(k.decode('ascii'), v) for k, v in raw.items()])


def ascii_name(mlist: MailList, addr: str, name: str) -> str:
    """Return the real name of member addr as Python 2 printed the stored
    value in ASCII: '?' per non-ASCII byte or character."""
    from Mailman import Utils
    if not name:
        return ''
    key = Utils.lower_ascii(addr)
    config = {'preferred_language': mlist.preferred_language,
              'usernames': {key: name}}
    stored = loads_pickle(dumps_config(
        config, mlist._config_forms))[b'usernames'][key.encode(
            'ascii', 'surrogateescape')]
    if isinstance(stored, bytes):
        return re.sub(rb'[\x80-\xff]', b'?', stored).decode('ascii')
    return Utils.encode_text(stored, 'ascii').decode('ascii')
