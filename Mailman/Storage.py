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

import io
import marshal
import pickle
import pickletools
import reprlib
import struct

__all__ = [
    'CorruptDataError', 'Instance', 'MAX_DEPTH', 'MAX_INT_BITS',
    'WHITELIST', 'dump_marshal', 'dump_pickle', 'dumps_marshal',
    'dumps_pickle', 'load_marshal', 'load_pickle', 'load_pickles',
    'loads_marshal', 'loads_pickle',
]

# Deepest container nesting read or written; Python 2 itself could not
# write much deeper (recursion limit).
MAX_DEPTH = 1000

# Largest int read or written, in bits: keeps the decimal form protocols
# 0 and 1 use far below Python 3's int/str conversion limit.
MAX_INT_BITS = 1024


def _email_classes():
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

    def __init__(self, module, name, state):
        self.module = module
        self.name = name
        self.state = state

    def __eq__(self, other):
        if not isinstance(other, Instance):
            return NotImplemented
        return ((self.module, self.name, self.state)
                == (other.module, other.name, other.state))

    __hash__ = None

    def __repr__(self):
        return 'Instance(%r, %r, %r)' % (self.module, self.name, self.state)

    def __reduce__(self):
        # Keep copy/deepcopy away from __setstate__, which is for BUILD.
        return (Instance, (self.module, self.name, self.state))

    def __setstate__(self, state):
        # BUILD: merge a dict into the attributes as Python 2 does for a
        # classic instance; keep anything else as the state.
        if type(state) is not dict:
            self.state = state
            return
        names = {}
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


class _Global:
    # find_class's stand-in for a whitelisted class: INST, OBJ and REDUCE
    # call it; not a type, so NEWOBJ refuses it.

    __slots__ = ('_module', '_name')

    def __init__(self, module, name):
        self._module = module
        self._name = name

    def __call__(self, *args):
        if args:
            raise pickle.UnpicklingError(
                '%s.%s called with arguments' % (self._module, self._name))
        return Instance(self._module, self._name, {})

    def __setstate__(self, state):
        raise pickle.UnpicklingError(
            'BUILD on the class %s.%s' % (self._module, self._name))


class _Unpickler(pickle.Unpickler):
    def __init__(self, fp):
        super().__init__(fp, fix_imports=False, encoding='bytes')

    def find_class(self, module, name):
        if (module, name) in WHITELIST:
            return _Global(module, name)
        raise pickle.UnpicklingError(
            'global %s.%s is not allowed' % (module, name))


_repr = reprlib.Repr()
_repr.maxstring = _repr.maxother = 40


def _short(value):
    # For error messages; repr() of a huge int would raise.
    if type(value) is int and value.bit_length() > 64:
        return '<int of %d bits>' % value.bit_length()
    try:
        return _repr.repr(value)
    except Exception:
        return '<%s>' % type(value).__name__


def _as_bytes(data):
    if type(data) is bytes:
        return data
    return memoryview(data).tobytes()


def _py2_key(key):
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


_SCALARS = frozenset([type(None), bool, int, float, bytes, str])


class _Frame:
    # children of a dict are key, value, key, value, ...; height is that
    # of the tallest child container done so far.
    __slots__ = ('obj', 'kind', 'children', 'i', 'n', 'height')

    def __init__(self, obj, kind, children):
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

    def __init__(self, for_writing, instances=True):
        self.for_writing = for_writing
        self.instances = instances

    def fail(self, exc, message):
        message = '%s at %s' % (message, self.where())
        if self.for_writing:
            raise exc(message)
        raise CorruptDataError(message)

    def where(self):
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

    def walk(self, value):
        self.frames = frames = []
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

    def enter(self, value):
        t = type(value)
        if t in _SCALARS:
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

    def refuse(self, value, t):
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

    def check_int(self, value):
        if value.bit_length() > MAX_INT_BITS:
            self.fail(ValueError, 'int of %d bits (more than %d)'
                      % (value.bit_length(), MAX_INT_BITS))

    def check_str(self, value):
        try:
            return value.encode('utf-8')
        except UnicodeEncodeError:
            self.fail(TypeError, 'str %s with surrogates (bytes that did '
                      'not decode?)' % _short(value))

    def check_keys(self, value):
        try:
            merged = len(set(map(_py2_key, value))) < len(value)
        except RecursionError:
            self.fail(ValueError, 'dict key nested too deeply')
        if merged:
            self.fail(ValueError, 'dict keys that are equal in Python 2 '
                      '(str and unicode)')

    def state_of(self, inst):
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

    def scalar(self, value, t):
        if t is int:
            self.check_int(value)
        elif t is str and self.for_writing:
            self.check_str(value)

    def opened(self, frame):
        pass

    def step(self, frame):
        pass

    def closed(self, frame):
        pass

    def shared(self, value):
        pass


# Reading pickles

_PUTS = frozenset(['PUT', 'BINPUT', 'LONG_BINPUT'])
_GETS = frozenset(['GET', 'BINGET', 'LONG_BINGET'])


def _prescan(data, start):
    """Return the end of the pickle in data that begins at start.

    Python 3's unpickler grows its memo to the largest PUT index and
    trusts frame lengths, so a few corrupt bytes could make it allocate
    gigabytes; refuse PUT indices beyond the opcode count, GETs of unset
    indices and frames longer than the data.
    """
    fp = io.BytesIO(data)
    fp.seek(start)
    memo = set()
    count = 0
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


def _load(data, start):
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


def loads_pickle(data):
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


def load_pickle(fp):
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


def load_pickles(fp):
    """Read the rest of the binary file fp now and return an iterator over
    the raw values of the pickles in it (bounce events are such a stream).
    """
    return _iter_pickles(_as_bytes(fp.read()))


def _iter_pickles(data):
    start = 0
    while start < len(data):
        value, start = _load(data, start)
        yield value


# Writing pickles

def _repr_str(data):
    # Python 2's repr() of a str, as protocol 0 writes it after 'S'.
    quote = b"'"
    if b"'" in data and b'"' not in data:
        quote = b'"'
    table = _REPR_TABLES[quote]
    return quote + b''.join([table[c] for c in data]) + quote


def _repr_table(quote):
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


def _raw_unicode_escape(text):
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

    def __init__(self, protocol):
        _Walker.__init__(self, for_writing=True)
        self.binary = protocol == 1
        self.buf = bytearray()
        self.count = 0          # memo indices handed out
        self.memo = {}          # id or (module, name) -> index
        self.bytes_memo = {}    # bytes value -> index
        self.str_memo = {}      # str value -> index
        self.keep = []          # objects made here, alive while memoised

    def dump(self, value):
        self.walk(value)
        self.buf += b'.'
        return bytes(self.buf)

    def put(self, key, memo=None):
        self.count += 1
        index = self.count
        (self.memo if memo is None else memo)[key] = index
        if not self.binary:
            self.buf += b'p%d\n' % index
        elif index < 256:
            self.buf += b'q%c' % index
        else:
            self.buf += b'r' + _pack_i(index)

    def get(self, index):
        if not self.binary:
            self.buf += b'g%d\n' % index
        elif index < 256:
            self.buf += b'h%c' % index
        else:
            self.buf += b'j' + _pack_i(index)

    def scalar(self, value, t):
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
        elif t is str:
            shared = len(value) >= _MIN_SHARED
            if shared:
                index = self.str_memo.get(value)
                if index is not None:
                    self.get(index)
                    return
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

    def state_of(self, inst):
        # A new dict: kept alive so that no later container reuses its id.
        state = {k.encode('ascii'): v
                 for k, v in _Walker.state_of(self, inst).items()}
        self.keep.append(state)
        return state

    def opened(self, f):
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

    def step(self, f):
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

    def closed(self, f):
        if f.kind is tuple:
            if f.n:
                self.buf += b't'
                self.put(id(f.obj))
        elif f.kind is Instance:
            self.buf += b'b'

    def shared(self, value):
        index = self.memo.get(id(value))
        if index is not None:
            self.get(index)
        else:
            # the empty tuple, which is not memoised
            self.buf += b')' if self.binary else b'(t'


def dumps_pickle(value, protocol):
    """Return the raw value pickled for Python 2 at protocol 0 or 1.

    Only the exact raw-form types are accepted (no subclasses).
    Raises ValueError for a value that contains itself, is
    too deep, has a too large int or dict keys that Python 2 would merge
    (b'a' and 'a'); TypeError for other types, a str with surrogates,
    or an Instance outside WHITELIST or with a bad state.
    """
    if type(protocol) is not int or protocol not in (0, 1):
        raise ValueError('pickle protocol %r: only 0 and 1 are written'
                         % (protocol,))
    return _Pickler(protocol).dump(value)


def dump_pickle(value, fp, protocol):
    fp.write(dumps_pickle(value, protocol))


# Marshal

# The most 15-bit digits a long of MAX_INT_BITS bits has.
_MAX_LONG_DIGITS = -(-MAX_INT_BITS // 15)


class _MarshalReader:
    """Python 2's marshal format, versions 0 to 2, for the types Mailman
    stores; code objects and the rest are refused.  Nothing is
    allocated from a length before the data for it has been seen.
    """

    def __init__(self, data):
        self.data = data
        self.pos = 0
        self.interned = []

    def read(self, n):
        if n < 0 or self.pos + n > len(self.data):
            raise CorruptDataError('marshal data truncated at %d'
                                   % self.pos)
        data = self.data[self.pos:self.pos + n]
        self.pos += n
        return data

    def int32(self):
        return struct.unpack('<i', self.read(4))[0]

    def count(self):
        n = self.int32()
        if n < 0:
            raise CorruptDataError('negative length at %d' % (self.pos - 4))
        return n

    def scalar(self, code):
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
            value = 0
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

    def load(self):
        # Frames: (kind, items, count) or (dict, dict, [pending key]).
        stack = []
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
                value = kind()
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


_NO_KEY = object()


def loads_marshal(data):
    """Return the raw value of the Python 2 marshal blob data (bytes-like,
    version 0 to 2).  Raises CorruptDataError if it cannot be read.
    """
    reader = _MarshalReader(_as_bytes(data))
    value = reader.load()
    if reader.pos != len(reader.data):
        raise CorruptDataError('%d bytes after the marshal data'
                               % (len(reader.data) - reader.pos))
    return value


def load_marshal(fp):
    return loads_marshal(fp.read())


def dumps_marshal(value):
    """Return the raw value (without Instances) marshalled for Python 2.

    Python 3's marshal at version 2 is what Python 2.7 writes, except
    for interning.  Raises as dumps_pickle() does.
    """
    _Walker(for_writing=True, instances=False).walk(value)
    return marshal.dumps(value, 2)


def dump_marshal(value, fp):
    fp.write(dumps_marshal(value))
