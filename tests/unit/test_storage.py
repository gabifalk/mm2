# -*- coding: utf-8 -*-
"""Mailman.Storage, the pickle and marshal data of Python 2.

The reading tests load every pickle and marshal file of the fixtures:
the old formats under tests/fixtures/oldfmt and the files of the
installation snapshots tests/fixtures/upgrade/<release>.tar.gz, which
are read from the archives in memory.  The pickled HyperArch articles
inside the marshalled archive databases are loaded too.

The tests that run /usr/bin/python2 (skipped without it) let Python 2.7
load what the writers produce, under cPickle and under the pure-Python
pickle module, with stub classic classes standing in for the classes of
Mailman and the email package, and compare the result type for type
with what Python 2 loads from the original files and with the values
the raw form stands for.  They also let Python 2 pickle and marshal the
same values and messages built by Python 2's email package, for the
readers.
"""

import io
import json
import os
import pickletools
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest

from mmtest import env
from unit.base import UnitTestCase

OLDFMT = os.path.join(env.SRC, 'tests', 'fixtures', 'oldfmt')
UPGRADE = os.path.join(env.SRC, 'tests', 'fixtures', 'upgrade')
PYTHON2 = '/usr/bin/python2'

# Bound by StorageTestCase.setUpClass, once Mailman's paths are set up.
Storage = None


class StorageTestCase(unittest.TestCase):
    """Imports Mailman.Storage the way the installed scripts find it;
    nothing of the installation's state is used."""

    @classmethod
    def setUpClass(cls):
        global Storage
        bindir = env.bin_path('')
        if bindir not in sys.path:
            sys.path.insert(0, bindir)
        import paths                                   # noqa: F401
        from Mailman import Storage as module
        Storage = module

    def assertTypedEqual(self, first, second, msg=None):
        self.assertEqual(typed(first), typed(second), msg)


def typed(value):
    """value with the type of every element made explicit, so that
    1, 1.0 and True, or nan and nan, compare as Python 2 types would."""
    t = type(value)
    if t is float:
        return ('float', repr(value))
    if t in (list, tuple):
        return (t.__name__, [typed(x) for x in value])
    if t is dict:
        return ('dict', sorted(((typed(k), typed(v))
                                for k, v in value.items()), key=repr))
    if t.__name__ == 'Instance':
        return ('Instance', value.module, value.name, typed(value.state))
    return (t.__name__, value)


# Fixtures

def _kind(name):
    """'marshal', 'pickle' (one pickle or a stream of them) or None."""
    parts = name.split('/')
    if 'database' in parts or name.endswith('.db'):
        return 'marshal'
    if name.endswith(('.pck', '.pck.last', '.bak')):
        return 'pickle'
    return None


_FIXTURES = None


def fixture_files():
    """[(label, kind, data)] for every pickle and marshal file of the
    fixtures, the corrupt config-corrupt.pck included."""
    global _FIXTURES
    if _FIXTURES is None:
        found = []
        for dirpath, dirnames, filenames in os.walk(OLDFMT):
            dirnames.sort()
            for fn in sorted(filenames):
                path = os.path.join(dirpath, fn)
                rel = os.path.relpath(path, OLDFMT)
                kind = _kind(rel)
                if kind:
                    with open(path, 'rb') as fp:
                        found.append(('oldfmt/' + rel, kind, fp.read()))
        for fn in sorted(os.listdir(UPGRADE)):
            if not fn.endswith('.tar.gz'):
                continue
            release = fn[:-len('.tar.gz')]
            with tarfile.open(os.path.join(UPGRADE, fn), 'r:gz') as tar:
                for member in tar.getmembers():
                    kind = _kind(member.name)
                    if member.isfile() and kind:
                        data = tar.extractfile(member).read()
                        found.append((release + '/' + member.name, kind,
                                      data))
        _FIXTURES = found
    return _FIXTURES


CORRUPT = 'oldfmt/config-corrupt.pck'


def fixture(label):
    for name, kind, data in fixture_files():
        if name == label:
            return data
    raise KeyError(label)


def split_pickles(data):
    """The pickles of a stream, each as bytes (pickletools only)."""
    out = []
    fp = io.BytesIO(data)
    while fp.tell() < len(data):
        start = fp.tell()
        for op, arg, pos in pickletools.genops(fp):
            if op.name == 'STOP':
                break
        out.append(data[start:fp.tell()])
    return out


def protocol_of(pk):
    return max(op.proto for op, arg, pos in
               pickletools.genops(io.BytesIO(pk)))


def globals_of(pk):
    """The (module, name) operands of GLOBAL and INST in pickle pk."""
    found = set()
    for op, arg, pos in pickletools.genops(io.BytesIO(pk)):
        if op.name in ('GLOBAL', 'INST'):
            found.add(tuple(arg.split(' ', 1)))
    return found


def fixture_pickles():
    """[(label, bytes)]: every pickle of the fixtures, one per element
    of a stream and one per pickled article of an archive database."""
    out = []
    for label, kind, data in fixture_files():
        if label == CORRUPT:
            continue
        if kind == 'pickle':
            for i, pk in enumerate(split_pickles(data)):
                out.append(('%s#%d' % (label, i), pk))
        elif label.endswith('-article'):
            articles = Storage.loads_marshal(data)
            for key in sorted(articles):
                out.append(('%s#%s' % (label, key.decode('ascii')),
                            articles[key]))
    return out


def instances_in(value, found=None):
    """The (module, name) of every Instance in a raw value."""
    if found is None:
        found = set()
    if isinstance(value, Storage.Instance):
        found.add((value.module, value.name))
        instances_in(value.state, found)
    elif isinstance(value, dict):
        for k, v in value.items():
            instances_in(k, found)
            instances_in(v, found)
    elif isinstance(value, (list, tuple)):
        for v in value:
            instances_in(v, found)
    return found


def nested_list(depth):
    value = []
    for _ in range(depth - 1):
        value = [value]
    return value


def list_depth(value):
    depth = 0
    while isinstance(value, list):
        depth += 1
        value = value[0] if value else None
    return depth


class ReadFixturesTest(StorageTestCase):
    """Every pickle and marshal file of the fixtures loads."""

    def test_every_pickle_file_loads(self):
        files = streams = 0
        for label, kind, data in fixture_files():
            if kind != 'pickle' or label == CORRUPT:
                continue
            with self.subTest(label):
                loaded = list(Storage.load_pickles(io.BytesIO(data)))
                self.assertEqual(len(loaded), len(split_pickles(data)))
                files += 1
                streams += len(loaded) > 1
        self.assertGreaterEqual(files, 177)
        self.assertGreaterEqual(streams, 15)

    def test_every_marshal_file_loads(self):
        files = articles = 0
        for label, kind, data in fixture_files():
            if kind != 'marshal':
                continue
            with self.subTest(label):
                value = Storage.loads_marshal(data)
                self.assertIs(type(value), dict)
                files += 1
                if label.endswith('-article'):
                    for key, pk in value.items():
                        self.assertIs(type(key), bytes)
                        article = Storage.loads_pickle(pk)
                        self.assertEqual(
                            (article.module, article.name),
                            ('Mailman.Archiver.HyperArch', 'Article'))
                        articles += 1
        self.assertGreaterEqual(files, 250)
        self.assertGreaterEqual(articles, 96)

    def test_load_pickle_reads_one_pickle_of_a_stream(self):
        # a queue entry: the message, then its metadata
        data = fixture('2.1.39/qfiles/shunt/1795539677.696217+'
                       '118875999bd8ab895c478462a0a3a5986acfa3f1.pck')
        first, second = split_pickles(data)
        fp = io.BytesIO(data)
        msg = Storage.load_pickle(fp)
        self.assertEqual(fp.tell(), len(first))
        meta = Storage.load_pickle(fp)
        self.assertEqual(fp.tell(), len(data))
        self.assertEqual((msg.module, msg.name),
                         ('Mailman.Message', 'Message'))
        self.assertIs(type(meta), dict)
        self.assertEqual(list(Storage.load_pickles(io.BytesIO(data))),
                         [msg, meta])

    def test_globals_are_whitelisted(self):
        found = set()
        for label, pk in fixture_pickles():
            found |= globals_of(pk)
        self.assertTrue(found <= Storage.WHITELIST,
                        found - Storage.WHITELIST)
        self.assertEqual(found, {
            ('Mailman.Bouncer', '_BounceInfo'),
            ('Mailman.Message', 'Message'),
            ('Mailman.Message', 'UserNotification'),
            ('Mailman.UserDesc', 'UserDesc'),
            ('Mailman.Archiver.HyperArch', 'Article'),
            ('email.Header', 'Header'),
            ('email.Charset', 'Charset'),
        })

    def test_loaded_instances_are_whitelisted(self):
        found = set()
        for label, pk in fixture_pickles():
            instances_in(Storage.loads_pickle(pk), found)
        self.assertTrue(found <= Storage.WHITELIST)
        self.assertEqual(len(found), 7)

    def test_oldfmt_config(self):
        self.assertTypedEqual(
            Storage.loads_pickle(fixture('oldfmt/config-good.pck.last')), {
                b'available_languages': [b'en'],
                b'bounce_info': {},
                b'data_version': 96,
                b'delivery_status': {},
                b'description': b'A list saved by Mailman 2.1.9',
                b'digest_members': {b'carol@example.com': 0},
                b'host_name': b'lists.example.com',
                b'info': b'',
                b'language': {b'alice@example.com': b'en',
                              b'bob.smith@example.com': b'en',
                              b'carol@example.com': b'en'},
                b'members': {b'alice@example.com': 0,
                             b'bob.smith@example.com':
                             b'Bob.Smith@example.com'},
                b'moderator': [],
                b'next_request_id': 1,
                b'owner': [b'owner@example.com'],
                b'password': b'49535b2c0be86253e5fc67aa0158ddd57e06b57c',
                b'passwords': {b'alice@example.com': b'alicepw',
                               b'bob.smith@example.com': b'bobpw',
                               b'carol@example.com': b'carolpw'},
                b'preferred_language': b'en',
                b'real_name': b'Rescued',
                b'subject_prefix': b'[Rescued] ',
                b'user_options': {b'carol@example.com': 8},
                b'usernames': {b'alice@example.com': b'Alice'},
                b'useropts_version': 1,
                b'web_page_url': b'http://lists.example.com/mailman/',
            })

    def test_config_of_2_1_39(self):
        # unicode next to 8-bit str, and _BounceInfo instances
        config = Storage.loads_pickle(fixture('2.1.39/lists/rich/config.pck'))
        self.assertTypedEqual(config[b'subject_prefix'], '[rich] ')
        self.assertTypedEqual(config[b'description'],
                              b'Reichhaltige Liste f\xfcr \xdcberg\xe4nge')
        bounce_info = Storage.Instance('Mailman.Bouncer', '_BounceInfo', {
            'member': b'grace@example.com',
            'score': 0,
            'date': (2026, 11, 24),
            'noticesleft': 2,
            'lastnotice': (2026, 11, 24),
            'cookie': b'3bb45210dd590417c13aa0e6c8710fff5a306e55',
        })
        self.assertTypedEqual(config[b'bounce_info'], {
            b'ivan@example.com': Storage.Instance(
                'Mailman.Bouncer', '_BounceInfo', {
                    'member': b'ivan@example.com',
                    'score': 1.0,
                    'date': (2026, 11, 24),
                    'noticesleft': 3,
                    'lastnotice': (1970, 1, 2),
                    'cookie': None,
                }),
            b'grace@example.com': bounce_info,
        })
        config = Storage.loads_pickle(
            fixture('2.1.39/lists/russian/config.pck'))
        self.assertTypedEqual(config[b'usernames'], {
            b'john@example.com': 'John Smith',
            b'smirnov@example.ru':
                '\u0421\u0435\u0440\u0433\u0435\u0439 '
                '\u0421\u043c\u0438\u0440\u043d\u043e\u0432'.encode(),
            b'kuznetsova@example.ru':
                '\u041e\u043b\u044c\u0433\u0430 '
                '\u041a\u0443\u0437\u043d\u0435\u0446\u043e\u0432\u0430'
                .encode(),
            b'petrov@example.ru': '\u041f\u0451\u0442\u0440 '
                                  '\u041f\u0435\u0442\u0440\u043e\u0432',
            b'sidorova@example.ru': '\u0410\u043d\u043d\u0430 '
                                    '\u0421\u0438\u0434\u043e\u0440\u043e'
                                    '\u0432\u0430',
            b'ivanov@example.ru': '\u0418\u0432\u0430\u043d '
                                  '\u0418\u0432\u0430\u043d\u043e\u0432',
        })

    def test_oldfmt_pending(self):
        def userdesc(address, fullname, password, digest):
            return Storage.Instance('Mailman.UserDesc', 'UserDesc', {
                'address': address, 'fullname': fullname,
                'password': password, 'digest': digest, 'language': b'en'})
        self.assertTypedEqual(
            Storage.loads_pickle(fixture('oldfmt/pending.pck')), {
                b'0034dd45cd730f78b7e7ee22ca9f9a64fbef6396': (),
                b'3a76c55af7849475d2eca44b2fd1dc005c966809': (b'H', 99),
                b'5184640bd984fcd3e29738e1ac309b4d8e4eaaff': (b'H', 1),
                b'63281777d895fb2afb06a66f789a8f64dee36786': (
                    b'S', userdesc(b'alice@example.com', b'Alice Old',
                                   b'alicepw', 1)),
                b'82b9419422d8dbe5081472c16d8c430a746a1f16': (
                    b'S', userdesc(b'victor@example.com', b'Victor Old',
                                   b'victorpw', 0)),
                b'8c58d03096d0169885dcb3da8b65d355c1882b88': (
                    b'E', b'oldlist', b'bob@example.com'),
                b'98a22a3238daf513b64b7a7738ffb17fbac3346c': (
                    b'C', b'alice@example.com', b'alice@example.net', 0),
                b'cb18d5daacd9e45617adbb144c729eb7b53daa6d': (b'H', 1),
                b'ed9ce4c74a8a1535aa37f1c76a1d6c61a8856eee': (
                    b'U', b'alice@example.com'),
                b'evictions': {
                    b'0034dd45cd730f78b7e7ee22ca9f9a64fbef6396': 1075259208.0,
                    b'3a76c55af7849475d2eca44b2fd1dc005c966809': 1075259207.0,
                    b'5184640bd984fcd3e29738e1ac309b4d8e4eaaff': 1075259206.0,
                    b'63281777d895fb2afb06a66f789a8f64dee36786': 1075259201.0,
                    b'82b9419422d8dbe5081472c16d8c430a746a1f16': 1075259200.0,
                    b'8c58d03096d0169885dcb3da8b65d355c1882b88': 1075259204.0,
                    b'98a22a3238daf513b64b7a7738ffb17fbac3346c': 1075259203.0,
                    b'cb18d5daacd9e45617adbb144c729eb7b53daa6d': 1075259205.0,
                    b'ed9ce4c74a8a1535aa37f1c76a1d6c61a8856eee': 1075259202.0,
                },
                b'version': 1,
            })

    def test_pending_of_2_1_39(self):
        pending = Storage.loads_pickle(
            fixture('2.1.39/lists/plain/pending.pck'))
        self.assertTypedEqual(
            pending[b'76d4f655e305014d373ca3694c2692a18e9e0365'],
            (b'S', Storage.Instance('Mailman.UserDesc', 'UserDesc', {
                'address': b'victor@example.com',
                'fullname': 'Victor Pending',
                'password': b'victor-pw',
                'digest': 0,
                'language': b'en'})))
        pending = Storage.loads_pickle(
            fixture('2.1.39/lists/rich/pending.pck'))
        op, member, msg = pending[b'bcc53f1a3cee200e7556baec6313add3b71de821']
        self.assertEqual((op, member), (b'P', b'grace@example.com'))
        self.assertEqual((msg.module, msg.name),
                         ('Mailman.Message', 'Message'))
        self.assertIn('_headers', msg.state)
        self.assertTrue(all(type(k) is str for k in msg.state))

    def test_oldfmt_request(self):
        self.assertTypedEqual(
            Storage.loads_pickle(fixture('oldfmt/request-new.pck')), {
                b'version': (0, 1),
                5: (2, (1012345680.75, b'frank@example.com', b'Frank Old',
                        b'frankpw', 0, b'fr')),
                7: (1, (1012345682.125, b'hank@example.com', b'Too big',
                        b"Message body is too big: 50000 bytes but there's"
                        b" a limit of 40 KB",
                        b'heldmsg-oldlist-7.txt',
                        {b'listname': b'oldlist', b'tolist': 1})),
                8: (3, b'ivan@example.com'),
            })

    def test_request_db_with_string_references(self):
        # Python 2.4 and later marshal interned strings as 't' and
        # repeat them as 'R' references: both are Python 2 str.
        data = fixture('2.1.3/lists/rich/request.db')
        self.assertIn(b'R\x00\x00\x00\x00', data)
        requests = Storage.load_marshal(io.BytesIO(data))
        self.assertEqual(sorted(requests, key=repr), [1, 2, b'version'])
        op, (when, sender, subject, reason, filename, msgdata) = requests[1]
        self.assertTypedEqual((op, when, sender, filename),
                              (1, 1795539661.57598, b'stranger@example.net',
                               b'heldmsg-rich-1.pck'))
        self.assertTypedEqual(msgdata[b'lang'], b'de')
        self.assertTypedEqual(msgdata[b'version'], 3)
        self.assertTypedEqual(msgdata[b'pipeline'][:3],
                              [b'Hold', b'MimeDel', b'Emergency'])
        self.assertTrue(all(type(k) is bytes for k in msgdata))


class CorruptDataTest(StorageTestCase):
    """What is not a complete pickle or marshal blob raises
    CorruptDataError, with the reason as __cause__ where there is one."""

    def assertCorrupt(self, func, *args):
        with self.assertRaises(Storage.CorruptDataError) as cm:
            func(*args)
        return cm.exception

    def test_truncated_config(self):
        e = self.assertCorrupt(Storage.loads_pickle, fixture(CORRUPT))
        self.assertIsNotNone(e.__cause__)
        self.assertCorrupt(Storage.load_pickle,
                           io.BytesIO(fixture(CORRUPT)))
        with self.assertRaises(Storage.CorruptDataError):
            list(Storage.load_pickles(io.BytesIO(fixture(CORRUPT))))

    def test_every_truncation_of_a_pickle(self):
        for name in ('oldfmt/config-good.pck.last', 'oldfmt/pending.pck'):
            data = fixture(name)
            for n in range(len(data)):
                with self.subTest(name, n=n):
                    self.assertCorrupt(Storage.loads_pickle, data[:n])

    def test_every_truncation_of_a_marshal_file(self):
        for name in ('oldfmt/config.db', '2.1.3/lists/rich/request.db'):
            data = fixture(name)
            for n in range(len(data)):
                with self.subTest(name, n=n):
                    self.assertCorrupt(Storage.loads_marshal, data[:n])

    def test_empty(self):
        self.assertCorrupt(Storage.loads_pickle, b'')
        self.assertCorrupt(Storage.load_pickle, io.BytesIO())
        self.assertCorrupt(Storage.loads_marshal, b'')
        self.assertCorrupt(Storage.load_marshal, io.BytesIO())
        # an empty stream holds no pickle: nothing to iterate over
        self.assertEqual(list(Storage.load_pickles(io.BytesIO())), [])

    def test_trailing_data(self):
        pk = fixture('oldfmt/request-new.pck')
        self.assertCorrupt(Storage.loads_pickle, pk + b'x')
        self.assertCorrupt(Storage.loads_marshal,
                           fixture('oldfmt/config.db') + b'N')
        records = Storage.load_pickles(io.BytesIO(pk + b'garbage'))
        self.assertEqual(next(records), Storage.loads_pickle(pk))
        self.assertRaises(Storage.CorruptDataError, next, records)

    def test_not_a_pickle(self):
        for data in (b'hello world', b'\x00' * 10, b'\xff\xfe\xfd',
                     b'(lp1\n', b'}q\x01(U\x01aq\x02', b'0.', b'a.',
                     b'S\'unterminated\n.', b'Ifoo\n.'):
            with self.subTest(data=data):
                self.assertCorrupt(Storage.loads_pickle, data)

    def test_not_marshal_data(self):
        for data in (b'hello', b'\x00', b'?', b'0', b'(\x01\x00\x00\x00',
                     b'{N', b'i\x01\x00'):
            with self.subTest(data=data):
                self.assertCorrupt(Storage.loads_marshal, data)


class HostilePickleTest(StorageTestCase):
    """A pickle may come from anyone who could write an old installation's
    files.  No global outside WHITELIST is resolved, nothing is imported
    and the stand-ins run no code of the pickle."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.marker = os.path.join(self.dir, 'pwned')

    def assertRefused(self, data):
        with self.assertRaises(Storage.CorruptDataError) as cm:
            Storage.loads_pickle(data)
        self.assertFalse(os.path.exists(self.marker))
        return cm.exception

    def test_os_system(self):
        cmd = ('touch %s' % self.marker).encode()
        self.assertRefused(b"cos\nsystem\n(S'%s'\ntR." % cmd)
        self.assertRefused(b'cposix\nsystem\n(U%c%stR.' % (len(cmd), cmd))

    def test_eval(self):
        code = ("open(%r, 'w')" % self.marker).encode()
        for module in (b'__builtin__', b'builtins'):
            self.assertRefused(b"c%s\neval\n(S'%s'\ntR." % (module, code))

    def test_subprocess(self):
        self.assertRefused(b"csubprocess\nPopen\n((S'touch'\nS'%s'\nltR."
                           % self.marker.encode())

    def test_copy_reg_reconstructor_and_set(self):
        self.assertRefused(b'ccopy_reg\n_reconstructor\n(c__builtin__\n'
                           b'object\nNtR.')
        self.assertRefused(b'c__builtin__\nset\n((lI1\natR.')

    def test_nothing_is_imported(self):
        name = 'mailman_storage_test_never_imported'
        self.assertRefused(b'c%s\nf\n.' % name.encode())
        self.assertRefused(b'(i%s\nf\n.' % name.encode())
        self.assertNotIn(name, sys.modules)

    def test_whitelisted_class_called_with_arguments(self):
        # REDUCE, INST and OBJ with arguments would run the class's
        # __init__ in Python 2; no class of Mailman's data has
        # __getinitargs__, so arguments are refused.
        self.assertRefused(b"cMailman.UserDesc\nUserDesc\n(S'x'\ntR.")
        self.assertRefused(b"(S'x'\niMailman.UserDesc\nUserDesc\n.")
        self.assertRefused(b"(cMailman.UserDesc\nUserDesc\nS'x'\no.")

    def test_whitelisted_class_reduced_without_arguments(self):
        # indistinguishable from OBJ: a stand-in without state
        self.assertEqual(
            Storage.loads_pickle(b'cMailman.UserDesc\nUserDesc\n)R.'),
            Storage.Instance('Mailman.UserDesc', 'UserDesc', {}))

    def test_newobj_and_extensions(self):
        self.assertRefused(b'\x80\x02cMailman.UserDesc\nUserDesc\n)\x81.')
        self.assertRefused(b'\x80\x02\x82\x01.')
        self.assertRefused(b'Pfoo\n.')

    def test_class_object_as_a_value(self):
        self.assertRefused(b'cMailman.UserDesc\nUserDesc\n.')
        self.assertRefused(b'(lcMailman.UserDesc\nUserDesc\na.')

    def test_build_on_the_class(self):
        self.assertRefused(b"cMailman.UserDesc\nUserDesc\n(dS'x'\nI1\nsb.")
        self.assertRefused(b"cMailman.UserDesc\nUserDesc\n(N(dS'x'\nI1\n"
                           b"stb.")

    def test_build_cannot_reach_the_stand_in(self):
        # The state is stored as data, whatever its keys are named.
        inst = Storage.loads_pickle(
            b"(iMailman.UserDesc\nUserDesc\n(dS'__class__'\nS'x'\n"
            b"sS'__dict__'\n(dsS'__setstate__'\nNsS'module'\nS'os'\n"
            b"sS'state'\nI1\nsb.")
        self.assertIs(type(inst), Storage.Instance)
        self.assertEqual((inst.module, inst.name),
                         ('Mailman.UserDesc', 'UserDesc'))
        self.assertEqual(inst.state, {'__class__': b'x', '__dict__': {},
                                      '__setstate__': None,
                                      'module': b'os', 'state': 1})
        # a (state, slotstate) pair does not set attributes either
        inst = Storage.loads_pickle(
            b"(iMailman.UserDesc\nUserDesc\n(N(dS'module'\nS'os'\nstb.")
        self.assertEqual(inst.module, 'Mailman.UserDesc')
        self.assertEqual(inst.state, (None, {b'module': b'os'}))

    def test_attribute_names_must_be_ascii_str(self):
        self.assertRefused(b"(iMailman.UserDesc\nUserDesc\n(dS'\\xff'\n"
                           b"I1\nsb.")
        self.assertRefused(b"(iMailman.UserDesc\nUserDesc\n(dVname\n"
                           b"I1\nsb.")
        self.assertRefused(b"(iMailman.UserDesc\nUserDesc\n(dI1\nI1\nsb.")

    def test_huge_lengths(self):
        self.assertRefused(b'T\xff\xff\xff\x7fabc.')
        self.assertRefused(b'X\xff\xff\xff\xffabc.')
        self.assertRefused(b'S' + b'a' * 100000)

    def test_cycles(self):
        # a list containing itself; a dict containing itself
        self.assertRefused(b']q\x01h\x01a.')
        self.assertRefused(b'}q\x01U\x01ah\x01s.')

    def test_deep_nesting(self):
        limit = Storage.MAX_DEPTH
        deep = b'(' * (limit - 1) + b']' + b'l' * (limit - 1) + b'.'
        self.assertEqual(list_depth(Storage.loads_pickle(deep)), limit)
        self.assertRefused(b'(' * limit + b']' + b'l' * limit + b'.')
        self.assertRefused(b'(' * 100000 + b']' + b'l' * 100000 + b'.')

    def test_python3_pickles(self):
        # Plain values of a Python 3 pickle read like Python 2's; what
        # Python 2 could not have written is refused.
        self.assertTypedEqual(
            Storage.loads_pickle(
                b'\x80\x03}q\x00(X\x01\x00\x00\x00aq\x01C\x01xq\x02u.'),
            {'a': b'x'})
        for data in (b'\x80\x04\x8f(K\x01K\x02\x90.',        # set
                     b'\x80\x04(K\x01\x91.',                 # frozenset
                     b'\x80\x05\x96\x01\x00\x00\x00\x00\x00\x00\x00x.',
                     b'\x80\x05\x97.',                       # buffer
                     b'\x80\x04\x8c\x08builtins\x8c\x03len\x93.'):
            with self.subTest(data=data):
                self.assertRefused(data)

    def test_protocol_2(self):
        self.assertTypedEqual(
            Storage.loads_pickle(b'\x80\x02]q\x00(\x88\x89\x8a\x02\x00\x01'
                                 b'K\x01\x85K\x02K\x03\x86e.'),
            [True, False, 256, (1,), (2, 3)])

    def test_big_ints(self):
        limit = Storage.MAX_INT_BITS
        self.assertEqual(
            Storage.loads_pickle(b'L%dL\n.' % (2**limit - 1)), 2**limit - 1)
        self.assertRefused(b'L%dL\n.' % 2**limit)
        self.assertRefused(b'L' + b'9' * 5000 + b'L\n.')
        long4 = b'\x8b' + struct.pack('<i', 4000) + b'\x01' * 4000
        self.assertRefused(b'\x80\x02' + long4 + b'.')
        # the message names a key that repr() could not show
        e = self.assertRefused(b'\x80\x04}' + long4 + b'\x8fs.')
        self.assertIn('int of 31993 bits', str(e))

    def test_bytes_like_data_only(self):
        self.assertEqual(Storage.loads_pickle(bytearray(b'K\x01.')), 1)
        self.assertEqual(Storage.loads_pickle(memoryview(b'K\x01.')), 1)
        for data in (3, 'K\x01.', None):
            with self.subTest(data=data):
                self.assertRaises(TypeError, Storage.loads_pickle, data)
                self.assertRaises(TypeError, Storage.loads_marshal, data)


class HostileMarshalTest(StorageTestCase):
    """The marshal reader is Mailman's own; on bad input it raises
    CorruptDataError and nothing else, and never builds a code object."""

    def assertRefused(self, data):
        with self.assertRaises(Storage.CorruptDataError) as cm:
            Storage.loads_marshal(data)
        return cm.exception

    def test_code_objects(self):
        import marshal
        self.assertRefused(marshal.dumps(compile('1', 'x', 'eval'), 2))
        self.assertRefused(b'c' + b'\x00' * 40)

    def test_unknown_and_unsupported_types(self):
        for code in b'?SxyAaZz<>r)\xe9\xf3\x80':
            with self.subTest(code=chr(code)):
                self.assertRefused(bytes([code]) + b'\x00' * 16)

    def test_lengths_beyond_the_data(self):
        for data in (b's\xff\xff\xff\x7fabc', b's\xff\xff\xff\xff',
                     b'u\x10\x00\x00\x00abc', b't\x05\x00\x00\x00ab',
                     b'(\xff\xff\xff\x7fN', b'[\xff\xff\xff\xffN',
                     b'l\xff\xff\xff\x7f\x01\x00', b'f\xffab',
                     b'f\x031.5x'):
            with self.subTest(data=data):
                self.assertRefused(data)

    def test_bad_values(self):
        for data in (b'u\x02\x00\x00\x00\xff\xfe',          # not UTF-8
                     b'f\x03abc',                           # not a float
                     b'l\x01\x00\x00\x00\x00\x80',          # bad digit
                     b'R\x00\x00\x00\x00',                  # no string
                     b'(\x02\x00\x00\x00t\x01\x00\x00\x00aR\x01\x00\x00\x00',
                     b'R\xff\xff\xff\xff',
                     b'{[\x00\x00\x00\x00N0',               # list as key
                     b'0'):
            with self.subTest(data=data):
                self.assertRefused(data)

    def test_deep_nesting(self):
        limit = Storage.MAX_DEPTH
        deep = b'[\x01\x00\x00\x00' * (limit - 1) + b'[\x00\x00\x00\x00'
        self.assertEqual(list_depth(Storage.loads_marshal(deep)), limit)
        self.assertRefused(b'[\x01\x00\x00\x00' * limit
                           + b'[\x00\x00\x00\x00')
        self.assertRefused(b'[\x01\x00\x00\x00' * 1000000)
        self.assertRefused(b'{' * 1000000)

    def test_big_longs(self):
        limit = Storage.MAX_INT_BITS
        import marshal
        self.assertEqual(
            Storage.loads_marshal(marshal.dumps(2**limit - 1, 2)),
            2**limit - 1)
        self.assertRefused(marshal.dumps(2**limit, 2))
        # 100000 digits: refused by their number, without decoding them
        self.assertRefused(b'l\xa0\x86\x01\x00' + b'\xff\x7f' * 100000)


# Run by MemoryBoundTest in a process whose address space is limited,
# so that a reader that trusted a corrupt length or memo index would
# fail with MemoryError there instead of taking the machine's memory.
SAFE_HELPER = r'''
import json, random, resource, sys
limit = int(sys.argv[3])
resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
sys.path.insert(0, sys.argv[1])
from Mailman import Storage

def outcome(load, data):
    try:
        load(data)
        return 'ok'
    except Storage.CorruptDataError:
        return 'corrupt'
    except BaseException as e:
        return '%s: %s' % (e.__class__.__name__, str(e)[:200])

def mutate(rng, data):
    m = bytearray(data)
    how = rng.randrange(4)
    if how == 0:
        for _ in range(rng.randint(1, 4)):
            m[rng.randrange(len(m))] = rng.randrange(256)
    elif how == 1:
        pos = rng.randrange(len(m) + 1)
        m[pos:pos] = bytes(rng.randrange(256)
                           for _ in range(rng.randint(1, 8)))
    elif how == 2:
        pos = rng.randrange(len(m))
        del m[pos:pos + rng.randint(1, 16)]
    else:
        del m[rng.randrange(len(m)):]
    return bytes(m)

job = json.load(open(sys.argv[2]))
loaders = {'pickle': Storage.loads_pickle, 'marshal': Storage.loads_marshal}
result = {'cases': [], 'mutations': []}
for kind, data in job['cases']:
    result['cases'].append(outcome(loaders[kind], bytes.fromhex(data)))
rng = random.Random(job['seed'])
for kind, path in job['files']:
    data = open(path, 'rb').read()
    counts = {}
    for _ in range(job['mutations']):
        mutated = mutate(rng, data)
        got = outcome(loaders[kind], mutated)
        if got not in ('ok', 'corrupt'):
            got = '%s for %s' % (got, mutated.hex())
        counts[got] = counts.get(got, 0) + 1
    result['mutations'].append([path, counts])
json.dump(result, sys.stdout)
'''


class MemoryBoundTest(StorageTestCase):
    """Corrupt lengths and memo indices give CorruptDataError without
    allocating memory for them.  The inputs are read in a child process
    limited to 1 GB of address space, so that a failure of the readers
    cannot exhaust the machine's memory."""

    LIMIT = 1 << 30

    @classmethod
    def setUpClass(cls):
        StorageTestCase.setUpClass()
        cls.dir = tempfile.mkdtemp()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir)

    def run_safely(self, cases, files=(), mutations=0):
        job = os.path.join(self.dir, 'job.json')
        with open(job, 'w') as fp:
            json.dump({'cases': [(k, d.hex()) for k, d in cases],
                       'files': files, 'mutations': mutations,
                       'seed': 20261126}, fp)
        helper = os.path.join(self.dir, 'helper.py')
        with open(helper, 'w') as fp:
            fp.write(SAFE_HELPER)
        mailman = os.path.dirname(os.path.dirname(Storage.__file__))
        proc = subprocess.run([sys.executable, '-I', helper, mailman, job,
                               str(self.LIMIT)], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=600)
        if proc.returncode:
            self.fail('the reading process failed:\n%s'
                      % proc.stderr.decode())
        return json.loads(proc.stdout.decode())

    def test_corrupt_memo_indices_and_lengths(self):
        q = struct.Struct('<Q').pack
        cases = [
            ('pickle', b'K\x01p268435455\n.'),          # 4 GB memo
            ('pickle', b'K\x01r\xff\xff\xff\x7f.'),     # 16 GB memo
            ('pickle', b'K\x01p99999999999\n.'),
            ('pickle', b'K\x01q\x05h\x06.'),            # GET of no PUT
            ('pickle', b'\x80\x04\x8e' + q(2**40) + b'abc.'),
            ('pickle', b'\x80\x04\x8e' + q(2**62) + b'abc.'),
            ('pickle', b'\x80\x04\x8d' + q(2**40) + b'abc.'),
            ('pickle', b'\x80\x05\x96' + q(2**40) + b'abc.'),
            ('pickle', b'\x80\x04\x95' + q(2**40) + b'K\x01.'),  # frame
            ('pickle', b'\x80\x02\x8b\xff\xff\xff\x7f\x01.'),    # LONG4
            ('pickle', b'T\xff\xff\xff\x7fabc.'),
            ('marshal', b'(\xff\xff\xff\x7f'),
            ('marshal', b'[\xff\xff\xff\x7f' + b'N' * 1000),
            ('marshal', b'{' + b'N' * 1000),
            ('marshal', b's\xff\xff\xff\x7f'),
            ('marshal', b'u\xff\xff\xff\x7f'),
            ('marshal', b'l\xff\xff\xff\x7f'),
            ('marshal', b'l\x01\x00\x00\x80'),
        ]
        result = self.run_safely(cases)
        self.assertEqual(result['cases'], ['corrupt'] * len(cases))

    def test_mutated_fixtures(self):
        files = []
        for label, kind in (
                ('oldfmt/config-good.pck.last', 'pickle'),
                ('oldfmt/pending.pck', 'pickle'),
                ('oldfmt/request-new.pck', 'pickle'),
                ('oldfmt/qfiles-2.1/out/1075000000.25+'
                 'd94c8027d9c2606f2383b6e15b5abf37aaca0b8d.pck', 'pickle'),
                ('2.1.39/lists/rich/config.pck', 'pickle'),
                ('2.1.39/data/heldmsg-rich-1.pck', 'pickle'),
                ('oldfmt/config.db', 'marshal'),
                ('2.1.3/lists/rich/request.db', 'marshal')):
            path = os.path.join(self.dir, str(len(files)))
            with open(path, 'wb') as fp:
                fp.write(fixture(label))
            files.append((kind, path))
        result = self.run_safely([], files, mutations=300)
        for path, counts in result['mutations']:
            with self.subTest(path):
                self.assertEqual(set(counts) - {'ok', 'corrupt'}, set())
                self.assertEqual(sum(counts.values()), 300)
                self.assertGreater(counts.get('corrupt', 0), 0)


# Values of every type the writers accept, by name.  The tests below
# write them, and those that run Python 2 compare what it loads with
# the Python 2 values they stand for (py2_source()).
def writer_cases():
    shared = [b'x']
    hdr = Storage.Instance('email.header', 'Header', {
        '_chunks': [(b'Gr\xc3\xbc\xc3\x9fe', Storage.Instance(
            'email.charset', 'Charset', {'input_charset': 'utf-8'}))],
        '_maxlinelen': 76,
    })
    return {
        'none_bool': [None, True, False],
        'ints': [0, 1, 255, 256, 65535, 65536, -1, -256, 2**31 - 1,
                 -2**31, 2**31, -2**31 - 1, 2**63 - 1, -2**63],
        'longs': [2**63, -2**63 - 1, 2**70, -2**70, 2**200],
        'floats': [0.0, -0.0, 1.5, -2.25, 0.1, 1e300, 1e-300, 5e-324,
                   1795539661.57598, float('inf'), float('-inf'),
                   float('nan')],
        'bytes': [b'', b'abc', b"it's", b'say "hi"', b'both \' and "',
                  b'back\\slash', b'\x00\xff\n\r\t', bytes(range(256)),
                  b'x' * 300],
        'text': ['', 'abc', 'caf\xe9', '\u20ac', '\U0001f600',
                 'back\\slash', 'line\nbreak', '\r\x00', '\\u0041',
                 ''.join(map(chr, range(256))), 'x' * 300],
        'containers': [(), (1,), (b'a', 'b'), ((),), [], [[]], {},
                       {b'a': 1}, {'b': 2},
                       {7: b'x', 2.5: b'y', None: b'z', (1, b'a'): 'w',
                        True: 0}],
        'shared': [shared, shared, (shared,)],
        'equal_strings': [b'joerg@example.de', 'joerg@example.de',
                          b'joerg@example.de', 'joerg@example.de',
                          (b'joerg@example.de', 'joerg@example.de'),
                          {b'joerg@example.de': 'joerg@example.de',
                           'joerg@example.de\xe9': b'joerg@example.de'},
                          1, 1.0, True, 0, 0.0, False],
        'interned': {b'lang': b'en', b'version': 3,
                     b'x': [b'lang', b'lang']},
        'big': {b'k%d' % i: [i] * (i % 3) for i in range(2500)},
        'nested': nested_list(50),
        'instances': [
            Storage.Instance('Mailman.UserDesc', 'UserDesc', {
                'address': b'joerg@example.de',
                'fullname': 'J\xf6rg Gro\xdf', 'password': b'pw',
                'digest': 0, 'language': b'de'}),
            Storage.Instance('Mailman.Bouncer', '_BounceInfo', {
                'member': b'a@example.com', 'score': 1.0,
                'date': (2026, 11, 24), 'noticesleft': 3,
                'lastnotice': (1970, 1, 2), 'cookie': None}),
            Storage.Instance('Mailman.UserDesc', 'UserDesc', {}),
            Storage.Instance('Mailman.Message', 'Message', {
                '_headers': [(b'Subject', hdr), (b'To', b'x@example.com')],
                '_payload': b'body\n', '_charset': None,
                'defects': [Storage.Instance(
                    'email.errors', 'StartBoundaryNotFoundDefect', {})],
                '__version__': (2, 4, 3)}),
        ],
    }


def has_instance(value):
    return bool(instances_in(value))


def py2_source(value, marshal=False):
    """Python 2 source of the value that raw value stands for, as the
    writers give it to Python 2: an int that fits in 64 bits (32 bits for
    marshal, which Python 3 writes as a long beyond that) is an int,
    other ints are longs."""
    t = type(value)
    if value is None or t is bool:
        return repr(value)
    if t is int:
        bits = 32 if marshal else 64
        if -2**(bits - 1) <= value < 2**(bits - 1):
            return 'int(%d)' % value
        return '%dL' % value
    if t is float:
        return 'float(%r)' % repr(value)
    if t is bytes:
        return repr(value)
    if t is str:
        return 'u' + ascii(value)
    if t is tuple:
        return '(%s)' % ''.join(py2_source(x, marshal) + ', ' for x in value)
    if t is list:
        return '[%s]' % ', '.join(py2_source(x, marshal) for x in value)
    if t is dict:
        return '{%s}' % ', '.join('%s: %s' % (py2_source(k, marshal),
                                              py2_source(v, marshal))
                                  for k, v in value.items())
    if t is Storage.Instance:
        return 'inst(%r, %r, %s)' % (
            value.module, value.name,
            py2_source({k.encode(): v for k, v in value.state.items()}))
    raise TypeError(t)


class WritePickleTest(StorageTestCase):
    """dumps_pickle() and dump_pickle()."""

    def test_round_trip(self):
        for name, value in sorted(writer_cases().items()):
            for protocol in (0, 1):
                with self.subTest(name, protocol=protocol):
                    data = Storage.dumps_pickle(value, protocol)
                    self.assertLessEqual(protocol_of(data), protocol)
                    self.assertTypedEqual(Storage.loads_pickle(data), value)

    def test_round_trip_of_the_fixtures(self):
        for label, pk in fixture_pickles():
            with self.subTest(label):
                value = Storage.loads_pickle(pk)
                for protocol in (0, 1):
                    data = Storage.dumps_pickle(value, protocol)
                    self.assertTypedEqual(Storage.loads_pickle(data), value)

    def assertSameOpcodes(self, data, cpickle):
        # The same opcodes, apart from memo entries that nothing refers
        # to: cPickle also memoises str, Storage does not.
        self.assertEqual(pickletools.optimize(data),
                         pickletools.optimize(cpickle))

    def test_as_cpickle_writes_it(self):
        # against what Python 2.7's cPickle.dumps(value, protocol) gives
        value = [-0.0, float('inf'), 1e300, 2**70, -5, 2**63 - 1, 300,
                 70000, 2**31, True, 'a\\b\nc\xe9\u20ac\U0001f600',
                 b'q\'"\\\x00\xff', ()]
        self.assertSameOpcodes(
            Storage.dumps_pickle(value, 0),
            b"(lp1\nF-0\naFinf\naF1.0000000000000001e+300\na"
            b"L1180591620717411303424L\naI-5\naI9223372036854775807\na"
            b"I300\naI70000\naI2147483648\naI01\na"
            b"Va\\u005cb\\u000ac\xe9\\u20ac\\U0001f600\np2\na"
            b"S'q\\'\"\\\\\\x00\\xff'\np3\na(ta.")
        self.assertSameOpcodes(
            Storage.dumps_pickle(value, 1),
            b']q\x01(G\x80\x00\x00\x00\x00\x00\x00\x00'
            b'G\x7f\xf0\x00\x00\x00\x00\x00\x00G~7\xe4<\x88\x00u\x9c'
            b'L1180591620717411303424L\nJ\xfb\xff\xff\xff'
            b'I9223372036854775807\nM,\x01Jp\x11\x01\x00I2147483648\n'
            b'I01\nX\x0e\x00\x00\x00a\\b\nc\xc3\xa9\xe2\x82\xac'
            b'\xf0\x9f\x98\x80q\x02U\x06q\'"\\\x00\xffq\x03)e.')


    def test_strings_are_shared_by_value(self):
        # equal bytes and equal str are written once, whichever object
        # they are; bytes and str stay apart, and so do numbers
        value = [b'x@example.com', b''.join([b'x@', b'example.com']),
                 'x@example.com',
                 'x@example.com'.upper().lower(), b'en', b'en', 1, 1.0, True]
        self.assertEqual(
            Storage.dumps_pickle(value, 1),
            b']q\x01(U\rx@example.comq\x02h\x02X\r\x00\x00\x00'
            b'x@example.comq\x03h\x03U\x02enU\x02enK\x01'
            b'G?\xf0\x00\x00\x00\x00\x00\x00I01\ne.')
        for protocol in (0, 1):
            first, second, third, fourth = Storage.loads_pickle(
                Storage.dumps_pickle(value, protocol))[:4]
            self.assertIs(first, second)
            self.assertIs(third, fourth)
            self.assertTypedEqual([first, third],
                                  [b'x@example.com', 'x@example.com'])

    def test_classic_instances_as_cpickle_writes_them(self):
        inst = Storage.Instance('Mailman.UserDesc', 'UserDesc',
                                {'address': b'a@example.com'})
        self.assertSameOpcodes(
            Storage.dumps_pickle(inst, 0),
            b"(iMailman.UserDesc\nUserDesc\np1\n(dp2\n"
            b"S'address'\np3\nS'a@example.com'\np4\nsb.")
        self.assertSameOpcodes(
            Storage.dumps_pickle(inst, 1),
            b'(cMailman.UserDesc\nUserDesc\nq\x01oq\x02}q\x03'
            b'U\x07addressq\x04U\ra@example.comq\x05sb.')
        # the same instance twice, then an equal one
        empty = Storage.Instance('Mailman.UserDesc', 'UserDesc', {})
        value = [empty, empty,
                 Storage.Instance('Mailman.UserDesc', 'UserDesc', {})]
        self.assertEqual(Storage.dumps_pickle(value, 0),
                         b'(lp1\n(iMailman.UserDesc\nUserDesc\np2\n(dp3\n'
                         b'bag2\na(iMailman.UserDesc\nUserDesc\np4\n(dp5\n'
                         b'ba.')
        self.assertEqual(Storage.dumps_pickle(value, 1),
                         b']q\x01((cMailman.UserDesc\nUserDesc\nq\x02oq\x03'
                         b'}q\x04bh\x03(h\x02oq\x05}q\x06be.')

    def test_shared_values_are_written_once(self):
        shared = [b'x' * 100]
        data = Storage.dumps_pickle([shared, shared], 1)
        self.assertEqual(data.count(b'x' * 100), 1)
        first, second = Storage.loads_pickle(data)
        self.assertEqual(first, shared)
        self.assertIs(first, second)

    def test_large_containers(self):
        value = {b'k%d' % i: list(range(i % 5)) for i in range(5000)}
        for protocol in (0, 1):
            data = Storage.dumps_pickle(value, protocol)
            self.assertEqual(Storage.loads_pickle(data), value)

    def test_deep_nesting(self):
        limit = Storage.MAX_DEPTH
        for protocol in (0, 1):
            data = Storage.dumps_pickle(nested_list(limit), protocol)
            self.assertEqual(list_depth(Storage.loads_pickle(data)), limit)
            with self.assertRaises(ValueError):
                Storage.dumps_pickle(nested_list(limit + 1), protocol)

    def test_cycles(self):
        loop = [1]
        loop.append(loop)
        d = {}
        d[b'self'] = d
        inst = Storage.Instance('Mailman.UserDesc', 'UserDesc', {})
        inst.state['me'] = (inst,)
        for value in (loop, [loop], d, inst):
            for protocol in (0, 1):
                with self.subTest(value=value, protocol=protocol):
                    with self.assertRaises(ValueError) as cm:
                        Storage.dumps_pickle(value, protocol)
                    self.assertIn('contains itself', str(cm.exception))

    def test_refused_types(self):
        class Other:
            pass
        class Text(str):
            pass
        cases = [
            ({b'a': [1, 'f\udcfcr']}, "[b'a'][1]", 'surrogate'),
            ({1, 2}, 'set', 'set'),
            ([object()], '[0]', 'object'),
            ((1, Other()), '[1]', 'Other'),
            ([Text('x')], '[0]', 'Text'),
            ([b'x', bytearray(b'y')], '[1]', 'bytearray'),
            ({frozenset(): 1}, 'key', 'frozenset'),
            (1j, '', 'complex'),
            (Storage.Instance('os', 'system', {}), '', 'WHITELIST'),
            (Storage.Instance('Mailman.UserDesc', 'UserDesc', None),
             '', 'state'),
            (Storage.Instance('Mailman.UserDesc', 'UserDesc', {b'x': 1}),
             '', 'attribute'),
            (Storage.Instance('Mailman.UserDesc', 'UserDesc',
                              {'\xe9': 1}), '', 'attribute'),
            ([Storage.Instance('Mailman.UserDesc', 'UserDesc',
                               {'a': {'b'}})], "[0].state[b'a']", 'set'),
        ]
        for value, where, what in cases:
            for protocol in (0, 1):
                with self.subTest(value=value, protocol=protocol):
                    with self.assertRaises(TypeError) as cm:
                        Storage.dumps_pickle(value, protocol)
                    self.assertIn(where, str(cm.exception))
                    self.assertIn(what, str(cm.exception))

    def test_keys_that_python2_would_merge(self):
        # b'a' and 'a' are one key in Python 2, also inside tuples
        for value in ({b'a': 1, 'a': 2}, {(b'x', 1): 1, ('x', 1): 2},
                      {((b'a',),): 1, (('a',),): 2}):
            with self.assertRaises(ValueError):
                Storage.dumps_pickle(value, 1)
            with self.assertRaises(ValueError):
                Storage.dumps_marshal(value)
        # non-ASCII str and unicode are different keys in Python 2
        value = {b'\xe9': 1, '\xe9': 2}
        self.assertEqual(Storage.loads_pickle(Storage.dumps_pickle(value, 1)),
                         value)

    def test_big_ints(self):
        limit = Storage.MAX_INT_BITS
        for n in (2**limit - 1, -2**limit + 1):
            for protocol in (0, 1):
                self.assertEqual(
                    Storage.loads_pickle(Storage.dumps_pickle(n, protocol)), n)
            self.assertEqual(
                Storage.loads_marshal(Storage.dumps_marshal(n)), n)
        # the last two are beyond Python 3's limit on decimal conversion
        for i, value in enumerate((2**limit, [-2**limit], {2**5000: 1},
                                   10**5000)):
            with self.subTest(i):
                with self.assertRaises(ValueError) as cm:
                    Storage.dumps_pickle(value, 1)
                self.assertIn('bits', str(cm.exception))
                self.assertRaises(ValueError, Storage.dumps_marshal, value)

    def test_protocols(self):
        for protocol in (-1, 2, 3, 5, None, '1'):
            with self.subTest(protocol=protocol):
                with self.assertRaises(ValueError):
                    Storage.dumps_pickle([], protocol)

    def test_dump_pickle(self):
        fp = io.BytesIO()
        Storage.dump_pickle({b'a': 'b'}, fp, 1)
        Storage.dump_pickle([1], fp, 0)
        fp.seek(0)
        self.assertEqual(list(Storage.load_pickles(fp)), [{b'a': 'b'}, [1]])
        # nothing is written when the value is refused
        fp = io.BytesIO()
        self.assertRaises(TypeError, Storage.dump_pickle, [1, {2}], fp, 1)
        self.assertEqual(fp.getvalue(), b'')


class InstanceTest(StorageTestCase):

    def test_value_semantics(self):
        a = Storage.Instance('Mailman.UserDesc', 'UserDesc', {'x': [1]})
        b = Storage.Instance('Mailman.UserDesc', 'UserDesc', {'x': [1]})
        self.assertEqual(a, b)
        self.assertNotEqual(a, Storage.Instance('Mailman.UserDesc',
                                                'UserDesc', {'x': [2]}))
        self.assertNotEqual(a, Storage.Instance('Mailman.Bouncer',
                                                'UserDesc', {'x': [1]}))
        self.assertNotEqual(a, {'x': [1]})
        self.assertRaises(TypeError, hash, a)
        self.assertEqual(
            repr(a), "Instance('Mailman.UserDesc', 'UserDesc', {'x': [1]})")

    def test_copy(self):
        import copy
        a = Storage.Instance('Mailman.UserDesc', 'UserDesc', {'x': [1]})
        b = copy.deepcopy(a)
        self.assertEqual(a, b)
        self.assertIsNot(a.state['x'], b.state['x'])
        self.assertEqual(copy.copy(a), a)


class MarshalTest(StorageTestCase):
    """dumps_marshal() and dump_marshal()."""

    def test_as_python2_writes_it(self):
        # Python 2.7: marshal.dumps((1700000000, '\x01\x02'), 2)
        self.assertEqual(Storage.dumps_marshal((1700000000, b'\x01\x02')),
                         b'(\x02\x00\x00\x00i\x00\xf1Ses\x02\x00\x00\x00'
                         b'\x01\x02')

    def test_round_trip(self):
        for name, value in sorted(writer_cases().items()):
            if has_instance(value):
                continue
            with self.subTest(name):
                data = Storage.dumps_marshal(value)
                self.assertTypedEqual(Storage.loads_marshal(data), value)

    def test_round_trip_of_the_fixtures(self):
        for label, kind, data in fixture_files():
            if kind == 'marshal':
                with self.subTest(label):
                    value = Storage.loads_marshal(data)
                    self.assertTypedEqual(
                        Storage.loads_marshal(Storage.dumps_marshal(value)),
                        value)

    def test_refused(self):
        for value, exc in (({1}, TypeError), ([b'x', 'f\udcfcr'], TypeError),
                           (Storage.Instance('Mailman.UserDesc', 'UserDesc',
                                             {}), TypeError),
                           ([object()], TypeError), (1j, TypeError),
                           ({b'a': 1, 'a': 2}, ValueError)):
            with self.subTest(value=value):
                self.assertRaises(exc, Storage.dumps_marshal, value)
        loop = []
        loop.append(loop)
        self.assertRaises(ValueError, Storage.dumps_marshal, loop)

    def test_dump_marshal(self):
        fp = io.BytesIO()
        Storage.dump_marshal({b'a': ['b', 1.5]}, fp)
        fp.seek(0)
        self.assertEqual(Storage.load_marshal(fp), {b'a': ['b', 1.5]})
        fp = io.BytesIO()
        self.assertRaises(TypeError, Storage.dump_marshal, {1}, fp)
        self.assertEqual(fp.getvalue(), b'')


# Runs under Python 2.7.  "make": pickle and marshal the cases with
# Python 2 and pickle messages built by its email package.  "compare":
# load files under cPickle and pickle and compare them type for type,
# with each other or with the value of a Python 2 expression.
PY2_HELPER = r'''
import cPickle, json, marshal, os, pickle, sys, types

def stub_classes(whitelist):
    for module, name in whitelist:
        parts = module.split('.')
        for i in range(1, len(parts) + 1):
            prefix = '.'.join(parts[:i])
            if not isinstance(sys.modules.get(prefix), StubModule):
                mod = StubModule(str(prefix))
                mod.__path__ = []
                sys.modules[prefix] = mod
                if i > 1:
                    setattr(sys.modules['.'.join(parts[:i - 1])],
                            parts[i - 1], mod)
        setattr(sys.modules[module], name,
                types.ClassType(str(name), (), {'__module__': str(module)}))

class StubModule(types.ModuleType):
    pass

def inst(module, name, state):
    return types.InstanceType(getattr(sys.modules[module], name), state)

def norm(v):
    t = type(v)
    if t is types.InstanceType:
        return ('inst', v.__class__.__module__, v.__class__.__name__,
                norm(v.__dict__))
    if t is dict:
        return ('dict', sorted((norm(k), norm(x)) for k, x in v.items()))
    if t in (list, tuple):
        return (t.__name__, [norm(x) for x in v])
    if t is float:
        return ('float', repr(v))
    return (t.__name__, v)

def loadall(path, mod):
    fp = open(path, 'rb')
    out = []
    while fp.read(1):
        fp.seek(-1, 1)
        out.append(mod.load(fp))
    return out

def make(job, out):
    import email
    from email.charset import Charset
    from email.header import Header
    from email.mime.base import MIMEBase
    from email.mime.message import MIMEMessage
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    def save(name, *objects):
        fp = open(os.path.join(out, 'msg', name), 'wb')
        for obj in objects:
            cPickle.dump(obj, fp, 1)
        fp.close()
    text = MIMEText(u'Gr\xfc\xdfe aus K\xf6ln\n'.encode('utf-8'), 'plain',
                    'utf-8')
    subject = Header(u'Gr\xfc\xdfe', 'utf-8')
    subject.append(' and ', 'us-ascii')
    subject.append(u'\u041f\u0440\u0438\u0432\u0435\u0442', 'koi8-r')
    text['Subject'] = subject
    text['To'] = 'list@example.com'
    save('mimetext.pck', text, {'listname': 'rich', 'version': 3,
                                'stripped_subject': subject,
                                'recips': ['a@example.com']})
    inner = email.message_from_string(
        'From: a@example.com\nSubject: inner\n\nbody\n')
    outer = MIMEMultipart()
    outer.attach(MIMEText('notice\n'))
    outer.attach(MIMEMessage(inner))
    save('multipart.pck', outer)
    digest = MIMEBase('multipart', 'digest')
    digest.attach(MIMEMessage(inner))
    save('digest.pck', digest)
    broken = email.message_from_string(
        ' continued\nFrom: a@example.com\n'
        'Content-Type: multipart/mixed; boundary="XYZ"\n\n'
        'no boundary here\n')
    nobound = email.message_from_string(
        'Content-Type: multipart/mixed\n\nbody\n')
    save('defects.pck', broken, nobound)
    stub_classes([w for w in job['whitelist'] if w[0].startswith('Mailman')])
    for name, src in job['cases']:
        value = eval(src)
        for protocol in (0, 1, 2):
            path = os.path.join(out, 'py2', '%s.p%d' % (name, protocol))
            open(path, 'wb').write(cPickle.dumps(value, protocol))
        for version in (0, 1, 2):
            try:
                data = marshal.dumps(value, version)
            except ValueError:
                continue
            path = os.path.join(out, 'py2', '%s.m%d' % (name, version))
            open(path, 'wb').write(data)
    return {}

def compare(job, out):
    stub_classes(job['whitelist'])
    result = {'pairs': [], 'cases': []}
    for label, orig, new in job['pairs']:
        for mod in (cPickle, pickle):
            a = norm(loadall(orig, mod))
            try:
                b = norm(loadall(new, mod))
            except Exception, e:
                b = 'cannot load: %s: %s' % (e.__class__.__name__, e)
            result['pairs'].append(
                [label, mod.__name__, a == b and 'same' or repr(b)[:300]])
    for label, src, kind, path in job['cases']:
        expected = norm(eval(src))
        for mod in kind == 'marshal' and (marshal,) or (cPickle, pickle):
            try:
                got = norm(mod.load(open(path, 'rb')))
            except Exception, e:
                got = 'cannot load: %s: %s' % (e.__class__.__name__, e)
            result['cases'].append(
                [label, mod.__name__,
                 got == expected and 'same' or repr(got)[:300]])
    return result

job = json.load(open(sys.argv[2]))
json.dump(globals()[sys.argv[1]](job, sys.argv[3]), sys.stdout)
'''


@unittest.skipUnless(os.path.exists(PYTHON2), 'no %s' % PYTHON2)
class Python2Test(StorageTestCase):
    """Python 2.7 loads what the writers produce as the values Python 2
    itself loads, and the readers load what Python 2 writes."""

    @classmethod
    def setUpClass(cls):
        StorageTestCase.setUpClass()
        cls.dir = tempfile.mkdtemp()
        try:
            cls.prepare()
        except BaseException:
            shutil.rmtree(cls.dir)
            raise

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir)

    @classmethod
    def py2(cls, mode, job):
        jobfile = os.path.join(cls.dir, mode + '.json')
        with open(jobfile, 'w') as fp:
            json.dump(job, fp)
        helper = os.path.join(cls.dir, 'helper.py')
        environ = dict(os.environ)
        environ.pop('PYTHONPATH', None)
        proc = subprocess.run([PYTHON2, '-E', '-s', helper, mode, jobfile,
                               cls.dir], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=environ,
                              cwd=cls.dir, timeout=600)
        if proc.returncode:
            raise AssertionError('python2 %s failed:\n%s'
                                 % (mode, proc.stderr.decode()))
        return json.loads(proc.stdout.decode())

    @classmethod
    def prepare(cls):
        for sub in ('msg', 'py2', 'orig', 'new'):
            os.mkdir(os.path.join(cls.dir, sub))
        with open(os.path.join(cls.dir, 'helper.py'), 'w') as fp:
            fp.write(PY2_HELPER)
        whitelist = sorted(Storage.WHITELIST)
        cls.cases = writer_cases()
        cls.py2('make', {
            'whitelist': whitelist,
            'cases': [(name, py2_source(value))
                      for name, value in sorted(cls.cases.items())],
        })
        # Every pickle of the fixtures and of the messages Python 2 just
        # built, read and written again at the protocol of the original.
        # The elements of a stream stay together, as Python 2 reads them.
        streams = {}
        for label, pk in fixture_pickles():
            if '-article#' not in label:
                label = label.rsplit('#', 1)[0]
            streams.setdefault(label, []).append(pk)
        cls.built = {}
        for fn in sorted(os.listdir(os.path.join(cls.dir, 'msg'))):
            with open(os.path.join(cls.dir, 'msg', fn), 'rb') as fp:
                data = fp.read()
            cls.built[fn] = data
            streams['built/' + fn] = split_pickles(data)
        pairs = []
        for i, (label, pickles) in enumerate(sorted(streams.items())):
            orig = os.path.join(cls.dir, 'orig', str(i))
            new = os.path.join(cls.dir, 'new', str(i))
            with open(orig, 'wb') as fp:
                fp.write(b''.join(pickles))
            with open(new, 'wb') as fp:
                for pk in pickles:
                    Storage.dump_pickle(Storage.loads_pickle(pk), fp,
                                        protocol_of(pk))
            pairs.append((label, orig, new))
        cls.npairs = len(pairs)
        cls.npickles = sum(map(len, streams.values()))
        cases = []
        for name, value in sorted(cls.cases.items()):
            for protocol in (0, 1):
                path = os.path.join(cls.dir, 'new', '%s.p%d'
                                    % (name, protocol))
                with open(path, 'wb') as fp:
                    Storage.dump_pickle(value, fp, protocol)
                cases.append(('%s.p%d' % (name, protocol),
                              py2_source(value), 'pickle', path))
            if not has_instance(value):
                path = os.path.join(cls.dir, 'new', name + '.m')
                with open(path, 'wb') as fp:
                    Storage.dump_marshal(value, fp)
                cases.append((name + '.m', py2_source(value, marshal=True),
                              'marshal', path))
        cls.ncases = len(cases)
        cls.result = cls.py2('compare', {'whitelist': whitelist,
                                         'pairs': pairs, 'cases': cases})

    def test_rewritten_fixtures_load_equal(self):
        results = self.result['pairs']
        self.assertEqual(len(results), 2 * self.npairs)
        self.assertGreaterEqual(self.npairs, 277)
        self.assertGreaterEqual(self.npickles, 293)
        self.assertEqual([r for r in results if r[2] != 'same'], [])
        self.assertEqual({r[1] for r in results}, {'cPickle', 'pickle'})

    def test_written_values_load_as_python2_values(self):
        results = self.result['cases']
        self.assertGreater(len(results), 2 * len(self.cases))
        self.assertEqual([r for r in results if r[2] != 'same'], [])

    def test_messages_built_by_python2(self):
        found = set()
        for name, data in sorted(self.built.items()):
            for pk in split_pickles(data):
                found |= globals_of(pk)
                instances_in(Storage.loads_pickle(pk), found)
        self.assertTrue(found <= Storage.WHITELIST,
                        found - Storage.WHITELIST)
        self.assertTrue({('email.mime.text', 'MIMEText'),
                         ('email.mime.multipart', 'MIMEMultipart'),
                         ('email.mime.message', 'MIMEMessage'),
                         ('email.mime.base', 'MIMEBase'),
                         ('email.message', 'Message'),
                         ('email.header', 'Header'),
                         ('email.charset', 'Charset'),
                         ('email.errors', 'StartBoundaryNotFoundDefect'),
                         ('email.errors', 'NoBoundaryInMultipartDefect'),
                         } <= found, found)

    def test_reading_what_python2_writes(self):
        py2dir = os.path.join(self.dir, 'py2')
        read = 0
        for name, value in sorted(self.cases.items()):
            for protocol in (0, 1, 2):
                with self.subTest(name, protocol=protocol):
                    with open(os.path.join(py2dir, '%s.p%d'
                                           % (name, protocol)), 'rb') as fp:
                        self.assertTypedEqual(Storage.load_pickle(fp), value)
                    read += 1
            for version in (0, 1, 2):
                path = os.path.join(py2dir, '%s.m%d' % (name, version))
                if has_instance(value):
                    self.assertFalse(os.path.exists(path))
                    continue
                with self.subTest(name, version=version):
                    with open(path, 'rb') as fp:
                        self.assertTypedEqual(Storage.load_marshal(fp),
                                              value)
                    read += 1
        self.assertGreater(read, 60)

    def test_python2_marshal_used_string_references(self):
        with open(os.path.join(self.dir, 'py2', 'interned.m2'), 'rb') as fp:
            data = fp.read()
        self.assertIn(b't\x04\x00\x00\x00lang', data)
        self.assertIn(b'R\x00\x00\x00\x00', data)


# Messages
#
# tests/fixtures/py2msg holds, for every message pickled in the fixtures
# and for messages built with 2.1.39's code that they lack, the text
# Python 2 wrote for it (see its MANIFEST.txt).

PY2MSG = os.path.join(env.SRC, 'tests', 'fixtures', 'py2msg')
# A boundary that Python 2 made up when it flattened the message.
RANDOM_BOUNDARY = re.compile(rb'={15}\d{19}==(?:\.\d+)?')


def py2msg_manifest():
    """[(name, [source...])] of py2msg/MANIFEST.txt."""
    entries = []
    with open(os.path.join(PY2MSG, 'MANIFEST.txt')) as fp:
        for line in fp:
            mo = re.match(r'(\S+)\.txt: (.*?) -- ', line)
            if mo and not mo.group(1).endswith('.reparsed'):
                entries.append((mo.group(1), mo.group(2).split()))
    return entries


def py2msg(name):
    with open(os.path.join(PY2MSG, name), 'rb') as fp:
        return fp.read()


def raw_message(source):
    """The raw form of the message a source of the manifest names."""
    if source.startswith('gen-'):
        return Storage.loads_pickle(py2msg(source))
    label, _, key = source.partition('#')
    raw = Storage.load_pickle(io.BytesIO(fixture(label)))
    if key:
        raw = raw[key.encode('ascii')][2]
    return raw


def fixture_messages():
    """The labels (pending records: label#key) of all messages pickled
    in the fixtures: queue entries, held messages, pending records."""
    found = set()
    for label, kind, data in fixture_files():
        parts = label.split('/')
        if kind != 'pickle':
            continue
        if 'qfiles' in label or parts[-1].startswith('heldmsg-'):
            found.add(label)
        elif parts[-1] == 'pending.pck':
            for key, rec in Storage.loads_pickle(data).items():
                if type(rec) is tuple and rec[:1] == (b'P',):
                    found.add('%s#%s' % (label, key.decode('ascii')))
    return found


def message_instance(**state):
    """A message Instance of email 4 with one header and a body."""
    base = {'_headers': [(b'Subject', b'test')], '_unixfrom': None,
            '_payload': b'body\n', '_charset': None,
            '_default_type': b'text/plain', 'preamble': None,
            'epilogue': None, 'defects': []}
    base.update(state)
    return Storage.Instance('email.message', 'Message', base)


def charset_instance(name=b'iso-8859-1', **state):
    base = {'input_charset': name, 'header_encoding': 1,
            'body_encoding': 1, 'output_charset': name,
            'input_codec': name, 'output_codec': name}
    base.update(state)
    return Storage.Instance('email.charset', 'Charset', base)


def header_instance(chunks, **state):
    base = {'_chunks': chunks, '_charset': charset_instance(),
            '_continuation_ws': b' ', '_firstlinelen': 67,
            '_maxlinelen': 75}
    base.update(state)
    return Storage.Instance('email.header', 'Header', base)


class MessageFromRawTest(StorageTestCase):
    """Pickled messages become the messages Python 2 wrote."""

    def converted(self, source):
        return Storage.message_from_raw(raw_message(source))

    def test_messages_are_the_text_python2_wrote(self):
        normalised = set()
        reparsed = set()
        sources = set()
        for name, srcs in py2msg_manifest():
            want = py2msg(name + '.txt')
            if os.path.exists(os.path.join(PY2MSG, name + '.reparsed.txt')):
                # Python 2 folds the top headers of the message it parses
                # from that text again, at 78 columns and continued with
                # a space, as the parsed message here does.
                want = py2msg(name + '.reparsed.txt')
                reparsed.add(name)
            for source in srcs:
                with self.subTest(source):
                    sources.add(source)
                    got = self.converted(source).as_stored_bytes()
                    if got != want:
                        self.assertEqual(RANDOM_BOUNDARY.sub(b'B', got),
                                         RANDOM_BOUNDARY.sub(b'B', want))
                        normalised.add(name)
                    sources.add(source)
        self.assertEqual(normalised, {'gen-digest', 'gen-hold-notice'})
        self.assertEqual(reparsed, {'gen-cooked-koi8', 'gen-header-lengths'})
        # Every pickled message of the fixtures, and those built here.
        self.assertTrue(fixture_messages() <= sources,
                        fixture_messages() - sources)
        self.assertGreaterEqual(len(fixture_messages()), 49)
        self.assertGreaterEqual(len(sources), 49 + 2 * 26)

    def test_text_rebuilt_as_python2_wrote_it(self):
        # The text that is parsed, before its top headers are folded
        # again (a private helper of the module).
        for name, srcs in py2msg_manifest():
            want = RANDOM_BOUNDARY.sub(b'B', py2msg(name + '.txt'))
            for source in srcs:
                raw = raw_message(source)
                if type(raw) is bytes:
                    continue
                with self.subTest(source):
                    text = Storage._flatten(
                        Storage._Py2Message(raw, Storage._MessageContext()))
                    self.assertEqual(RANDOM_BOUNDARY.sub(b'B', text), want)

    def test_email_generations_covered(self):
        versions = set()
        classes = set()
        for name, srcs in py2msg_manifest():
            for source in srcs:
                raw = raw_message(source)
                if isinstance(raw, Storage.Instance):
                    versions.add(raw.state.get('__version__'))
                    instances_in(raw, classes)
        self.assertTrue({(2, 5, 4), (2, 5, 5), (2, 5, 8), (4, 0, 3)}
                        <= versions, versions)
        self.assertTrue({
            ('Mailman.Message', 'Message'),
            ('Mailman.Message', 'UserNotification'),
            ('Mailman.Message', 'OwnerNotification'),
            ('email.Header', 'Header'), ('email.Charset', 'Charset'),
            ('email.header', 'Header'), ('email.charset', 'Charset'),
            ('email.mime.text', 'MIMEText'),
            ('email.mime.message', 'MIMEMessage'),
            ('email.mime.base', 'MIMEBase'),
            ('email.errors', 'MisplacedEnvelopeHeaderDefect'),
            ('email.errors', 'StartBoundaryNotFoundDefect'),
        } <= classes, classes)

    def test_header_chunks_joined_as_python2_joined_them(self):
        # Python 3's Header would put two spaces after the prefix.
        msg = self.converted('oldfmt/qfiles-2.1/out/1075000000.25+'
                             'd94c8027d9c2606f2383b6e15b5abf37aaca0b8d.pck')
        self.assertEqual(msg['subject'],
                         '[Oldlist] Queued by Mailman 2.1.4')
        msg = self.converted('gen-multicharset.p1.pck')
        self.assertEqual(
            msg['subject'],
            '=?iso-8859-1?q?=5BRich=5D_?= =?iso-8859-1?q?Gr=FC=DFe?=  und \n'
            ' =?utf-8?b?0J/RgNC40LLQtdGC?=')
        # raw 8-bit bytes of a parsed header stay as they were
        self.assertEqual(msg['from'].encode('ascii', 'surrogateescape'),
                         b'J\xf6rg <j@example.org>')

    def test_values_written_as_python2_wrote_them(self):
        # lone surrogates: a unicode value, encoded in a utf-8 chunk
        msg = self.converted('gen-surrogates.p0.pck')
        self.assertEqual(msg['x-sur'], '=?utf-8?b?Ye2ygGI=?=')
        self.assertEqual(msg['x-chunk'], '=?utf-8?b?Ye2ygGIgw6Q=?=')
        # None, at the top and in a part; a chunk in the charset 8bit
        msg = self.converted('gen-odd-values.p1.pck')
        self.assertEqual(msg['x-none'], '')
        self.assertEqual(msg.get_payload(0)['x-none'], 'None')
        self.assertEqual(msg.get_payload(0)['x-int'], '5')
        self.assertEqual(msg['x-eightbit'].encode('ascii', 'surrogateescape'),
                         b'raw \xe4\xf6 bytes')
        self.assertFalse(hasattr(msg, 'x_site_handler'))

    def test_codec_names_of_old_packages(self):
        # JapaneseCodecs' names are Python 3's codecs: the subject is
        # converted to iso-2022-jp as the Mailman that pickled it did
        # (Python 2.7 left the euc-jp bytes alone, labelled iso-2022-jp).
        msg = self.converted('gen-ja-oldcodec.p1.pck')
        self.assertEqual(msg['subject'],
                         '=?iso-2022-jp?b?GyRCRnxLXDhsJE4kKkNOJGkkOxsoQg==?=')
        msg = self.converted('gen-ja-oldcodec-body-only.p0.pck')
        self.assertEqual(msg.get_payload(), '\x1b$BF|K\\8l\x1b(B\n')
        msg = self.converted('gen-ko-oldcodec.p0.pck')
        self.assertEqual(msg['subject'], '=?euc-kr?b?x9Gxub7uIMGmuPE=?=')

    def test_unknown_attributes_dropped_and_logged(self):
        from Mailman.Logging import Syslog
        logged = []
        saved = Syslog.syslog
        Syslog.syslog = lambda kind, fmt, *args: logged.append(
            (kind, fmt % args))
        try:
            msg = Storage.message_from_raw(message_instance(
                zz_handler=1, aa_note=b'x', _payload=b'body\n'))
            Storage.message_from_raw(message_instance())
        finally:
            Syslog.syslog = saved
        self.assertEqual(msg.as_stored_bytes(), b'Subject: test\n\nbody\n')
        self.assertFalse(hasattr(msg, 'zz_handler'))
        self.assertEqual(logged, [(
            'error', 'stored message (email.message.Message): attributes '
            'dropped: aa_note, zz_handler')])

    def test_envelope_kept_and_body_not_mangled(self):
        msg = self.converted('gen-unixfrom.p0.pck')
        self.assertEqual(msg.get_unixfrom(),
                         'From sender@example.org  Wed Nov 25 12:00:00 2026')
        self.assertEqual(msg.get_payload(),
                         'From the start\n>From quoted\nFrom again\n')
        self.assertIsNone(self.converted('gen-un-de.p0.pck').get_unixfrom())

    def test_notifications_keep_class_and_attributes(self):
        from Mailman import Message
        msg = self.converted('gen-un-ru.p1.pck')
        self.assertIs(type(msg), Message.UserNotification)
        self.assertEqual(msg.recips, ['a@example.com', 'b@example.com'])
        msg = self.converted('gen-owner-de.p0.pck')
        self.assertIs(type(msg), Message.OwnerNotification)
        self.assertEqual(msg.recips, ['owner@example.com',
                                      'mod@example.com'])
        self.assertEqual(msg._sender, 'mailman-bounces@example.com')
        msg = self.converted('oldfmt/qfiles-2.1/virgin/1075000100.25+'
                             '362865f04b8b6f833a3e0252d32548571a87bb25.pck')
        self.assertIs(type(msg), Message.UserNotification)
        self.assertEqual(msg.recips, ['bob@example.com'])
        msg = self.converted('gen-digest.p1.pck')
        self.assertIs(type(msg), Message.Message)
        self.assertFalse(hasattr(msg, 'postamble'))
        self.assertFalse(hasattr(msg, 'recips'))

    def test_defects_found_again_by_the_parser(self):
        raw = raw_message('gen-defect-nostart.p1.pck')
        self.assertEqual(len(raw.state['defects']), 3)
        msg = Storage.message_from_raw(raw)
        self.assertTrue(msg.defects)
        for defect in msg.defects:
            self.assertIsInstance(defect, Exception)

    def test_text_form(self):
        from Mailman import Message
        for text in (b'Subject: x\n\nFrom here\n',
                     b'From a@example.org  Wed Nov 25 12:00:00 2026\n'
                     b'Subject: x\n\nFrom here\n'):
            msg = Storage.message_from_raw(text)
            self.assertIsInstance(msg, Message.Message)
            self.assertEqual(msg.as_stored_bytes(), text)
            self.assertEqual(Storage.message_to_raw(msg), text)

    def test_message_to_raw(self):
        from Mailman import Message
        msg = Message.Message()
        msg['Subject'] = 'x'
        msg.set_payload('From me\n')
        self.assertEqual(Storage.message_to_raw(msg),
                         b'Subject: x\n\nFrom me\n')
        msg.set_unixfrom('From a@example.org  Wed Nov 25 12:00:00 2026')
        self.assertEqual(Storage.message_to_raw(msg),
                         b'From a@example.org  Wed Nov 25 12:00:00 2026\n'
                         b'Subject: x\n\nFrom me\n')
        for name, srcs in py2msg_manifest():
            msg = self.converted(srcs[0])
            data = Storage.message_to_raw(msg)
            self.assertIs(type(data), bytes)
            again = Storage.message_from_raw(data)
            self.assertEqual(again.get_unixfrom(), msg.get_unixfrom())
            self.assertEqual(again.as_stored_bytes(), data)

    def test_message_of_the_email_package_to_raw(self):
        # The email package's own messages, parsed or built, are written
        # as a Mailman message with the same headers and payload is.
        import email
        import email.mime.text
        from Mailman import Message
        for text in (b'Subject: x\nX-Raw: Gr\xfc\xdfe\n\nFrom me\n',
                     b'From a@example.org  Wed Nov 25 12:00:00 2026\n'
                     b'Subject: x\n\nFrom me\n'):
            plain = email.message_from_bytes(text)
            mailman = Message.message_from_bytes(text)
            self.assertEqual(Storage.message_to_raw(plain),
                             mailman.as_stored_bytes())
            self.assertEqual(Storage.message_to_raw(plain), text)
        built = email.mime.text.MIMEText('Gr\xfc\xdfe\n', 'plain',
                                         'iso-8859-1')
        built['Subject'] = 'x'
        data = Storage.message_to_raw(built)
        self.assertEqual(Storage.message_from_raw(data).get_payload(
            decode=True), b'Gr\xfc\xdfe\n')
        self.assertRaises(TypeError, Storage.message_to_raw, 'text')
        self.assertRaises(TypeError, Storage.dumps_queue_message, object())

    def test_hand_made_message(self):
        subject = header_instance([(b'Gr\xfc\xdfe', charset_instance())])
        raw = message_instance(_headers=[(b'Subject', subject),
                                         ('X-Uni', 'Gr\xfc\xdfe')],
                               _unixfrom=b'From a@example.org  Wed Nov 25'
                               b' 12:00:00 2026')
        self.assertEqual(Storage.message_from_raw(raw).as_stored_bytes(),
                         b'From a@example.org  Wed Nov 25 12:00:00 2026\n'
                         b'Subject: =?iso-8859-1?q?Gr=FC=DFe?=\n'
                         b'X-Uni: =?utf-8?b?R3LDvMOfZQ==?=\n\nbody\n')


class MessageFromRawCorruptTest(StorageTestCase):
    """What is not a message Python 2 could have stored and flattened
    raises CorruptDataError, and nothing else."""

    def assertCorrupt(self, raw):
        self.assertRaises(Storage.CorruptDataError,
                          Storage.message_from_raw, raw)

    def test_valid_base(self):
        Storage.message_from_raw(message_instance())

    def test_not_messages(self):
        Instance = Storage.Instance
        for raw in (None, 1, 'Subject: x\n\n', [], {}, b''.join,
                    Instance('Mailman.Bouncer', '_BounceInfo', {}),
                    Instance('Mailman.Archiver.HyperArch', 'Article', {}),
                    header_instance([]), charset_instance(),
                    Instance('email.errors', 'MessageDefect', {}),
                    Instance('email.message', 'NoSuchClass', {}),
                    Instance('email.message', 'Message', [1]),
                    Instance('email.message', 'Message', None)):
            with self.subTest(raw):
                self.assertCorrupt(raw)

    def test_bad_states(self):
        Instance = Storage.Instance
        bad = Instance('Mailman.Bouncer', '_BounceInfo', {})
        defect = Instance('email.errors', 'MessageDefect', {'line': None})
        cases = {
            'no headers': {'_headers': None},
            'headers not a list': {'_headers': ((b'Subject', b'x'),)},
            'header not a pair': {'_headers': [(b'Subject',)]},
            'header list': {'_headers': [[b'Subject', b'x']]},
            'header name': {'_headers': [(1, b'x')]},
            'header name unicode': {'_headers': [('Sübject', b'x')]},
            'header value int': {'_headers': [(b'X', 1)]},
            'header value charset': {'_headers': [(b'X',
                                                   charset_instance())]},
            'header value defect': {'_headers': [(b'X', defect)]},
            'header value instance': {'_headers': [(b'X', bad)]},
            'unixfrom': {'_unixfrom': 1},
            'payload int': {'_payload': 1},
            'payload dict': {'_payload': {}},
            'part bytes': {'_payload': [b'x']},
            'part other class': {'_payload': [bad]},
            'part defect': {'_payload': [defect]},
            'payload unicode': {'_payload': 'Gr\xfc\xdfe'},
            'default type': {'_default_type': None},
            'preamble': {'preamble': 1},
            'charset': {'_charset': b'iso-8859-1'},
            'defects': {'defects': None},
            'defect bytes': {'defects': [b'x']},
            'defect other class': {'defects': [bad]},
            'defect state': {'defects': [Instance(
                'email.errors', 'MessageDefect', {'x': 1})]},
            'recips': {'recips': b'a@example.com'},
            'recip': {'recips': [1]},
            'sender': {'_sender': None},
            'reserved attribute': {'policy': None},
            'special attribute': {'__dict__': {}},
            'embedded header': {'_headers': [(b'X', b'a\nBcc: b')]},
            'content type a header': {'_headers': [
                (b'Content-Type', header_instance([
                    (b'text/plain', charset_instance())]))]},
            'empty message/rfc822': {
                '_headers': [(b'Content-Type', b'message/rfc822')],
                '_payload': []},
            'message/rfc822 none': {
                '_headers': [(b'Content-Type', b'message/rfc822')],
                '_payload': None},
            'delivery-status': {
                '_headers': [(b'Content-Type', b'message/delivery-status')],
                '_payload': b'x'},
            'text list': {'_payload': [message_instance()]},
            'new boundary parameters': {
                '_headers': [(b'Content-Type', b"multipart/mixed; "
                              b"a*=utf-8''%FF")],
                '_payload': [message_instance()]},
        }
        for what, state in cases.items():
            with self.subTest(what):
                self.assertCorrupt(message_instance(**state))
        missing = message_instance()
        del missing.state['_payload']
        self.assertCorrupt(missing)

    def test_bad_headers(self):
        cs = charset_instance()
        cases = {
            'old charset string': [(b'x', b'iso-8859-1')],
            'unknown codec': [(b'x', charset_instance(b'x-no-such-codec'))],
            'not a text codec': [(b'x', charset_instance(b'base64'))],
            'header encoding': [(b'x', charset_instance(
                header_encoding=7))],
            'charset state': [(b'x', Storage.Instance(
                'email.charset', 'Charset', {}))],
            'charset name': [(b'x', charset_instance(b'\xff'))],
            'codec name': [(b'x', charset_instance(b'utf-\x008'))],
            'chunk int': [(1, cs)],
            'chunk not a pair': [(b'x',)],
            'chunk unicode not encodable': [('€', charset_instance(
                b'us-ascii', header_encoding=None, input_codec=None,
                output_codec=None))],
        }
        for what, chunks in cases.items():
            with self.subTest(what):
                self.assertCorrupt(message_instance(
                    _headers=[(b'Subject', header_instance(chunks))]))
        for what, state in {'maxlinelen': {'_maxlinelen': '75'},
                            'chunks': {'_chunks': None},
                            'cws': {'_continuation_ws': None},
                            'unknown': {'_header_name': b'Subject'},
                            'too short': {'_maxlinelen': 5,
                                          '_firstlinelen': 5}}.items():
            with self.subTest(what):
                header = header_instance([(b'x' * 100, cs)], **state)
                self.assertCorrupt(message_instance(
                    _headers=[(b'Subject', header)]))

    def test_header_chunk_lines(self):
        import time
        cs = charset_instance()
        ascii = charset_instance(b'us-ascii', header_encoding=None,
                                 output_charset=None, input_codec=None,
                                 output_codec=None)
        # More lines than Python 2 could recurse for, found before or
        # while splitting, quickly.
        for size in (19500, 200000):
            started = time.time()
            self.assertCorrupt(message_instance(_headers=[(
                b'Subject', header_instance([(b'\xe4' * size, cs)]))]))
            self.assertLess(time.time() - started, 10)
        # fewer lines are written
        Storage.message_from_raw(message_instance(_headers=[(
            b'Subject', header_instance([(b'\xe4' * 17000, cs)]))]))
        # an empty first chunk that splits into nothing (Python 2:
        # IndexError)
        self.assertCorrupt(message_instance(_headers=[(
            b'Subject', header_instance([(b'', ascii)], _firstlinelen=-5,
                                        _maxlinelen=-5))]))

    def test_header_value_types(self):
        # print wrote str() of a value in a part; Header() failed on an
        # int at the top
        multipart = [(b'Content-Type', b'multipart/mixed; boundary="b"')]
        for value, text in ((None, b'None'), (7, b'7'), (True, b'True')):
            part = message_instance(_headers=[(b'X', value)])
            msg = Storage.message_from_raw(message_instance(
                _headers=multipart, _payload=[part]))
            self.assertIn(b'\nX: %s\n' % text, msg.as_stored_bytes())
        self.assertCorrupt(message_instance(_headers=[(b'X', 7)]))
        self.assertCorrupt(message_instance(_headers=[(b'X', 1.5)]))

    def test_parts_shared_or_too_deep(self):
        part = message_instance()
        multipart = [(b'Content-Type', b'multipart/mixed; boundary="b"')]
        self.assertCorrupt(message_instance(_headers=multipart,
                                            _payload=[part, part]))
        parts = [message_instance()]
        self.assertCorrupt(message_instance(_headers=multipart, _payload=[
            message_instance(_headers=multipart, _payload=parts),
            message_instance(_headers=multipart, _payload=parts)]))
        raw = message_instance()
        for i in range(200):
            raw = message_instance(_headers=multipart, _payload=[raw])
        msg = Storage.message_from_raw(raw)
        self.assertEqual(msg.as_stored_bytes().count(b'\n--b--\n'), 200)
        self.assertCorrupt(message_instance(_headers=multipart,
                                            _payload=[raw]))

        # From a deep stack the message reads, or fails as corrupt.
        def deep(n):
            if n:
                return deep(n - 1)
            try:
                Storage.message_from_raw(raw)
                return 'read'
            except Storage.CorruptDataError:
                return 'corrupt'
        self.assertEqual(deep(200), 'read')
        self.assertEqual(deep(sys.getrecursionlimit() - 100), 'corrupt')

    def test_only_corrupt_data_error(self):
        # Every value of a message state replaced by values of the wrong
        # kind: the message reads or raises CorruptDataError.
        Instance = Storage.Instance
        odd = [None, 0, -1, True, 2 ** 70, 1.5, b'', b'\xff\n:', '',
               '€', '\udc80', 'a\ud800b', b'\xed\xb2\x80',
               b'japanese.euc-jp', b'korean.euc-kr', b'8bit', b'\xff',
               [], {}, (), [None], (b'a',),
               Instance('email.header', 'Header', {}),
               Instance('email.charset', 'Charset', {}),
               Instance('email.message', 'Message', {}),
               Instance('email.errors', 'MessageDefect', {}),
               Instance('Mailman.UserDesc', 'UserDesc', {})]

        def paths(value, path=()):
            yield path
            if isinstance(value, Instance):
                value = value.state
            if isinstance(value, dict):
                for k in value:
                    yield from paths(value[k], path + (k,))
            elif isinstance(value, (list, tuple)):
                for i, v in enumerate(value):
                    yield from paths(v, path + (i,))

        def replaced(value, path, new):
            if not path:
                return new
            if isinstance(value, Instance):
                return Instance(value.module, value.name,
                                replaced(value.state, path, new))
            if isinstance(value, dict):
                value = dict(value)
            else:
                kind, value = type(value), list(value)
            value[path[0]] = replaced(value[path[0]], path[1:], new)
            return value if isinstance(value, dict) else kind(value)

        tried = 0
        for source in ('gen-multicharset.p1.pck', 'gen-hold-notice.p1.pck',
                       'gen-dsn.p1.pck'):
            raw = raw_message(source)
            for path in paths(raw):
                for new in odd:
                    try:
                        Storage.message_from_raw(replaced(raw, path, new))
                    except Storage.CorruptDataError:
                        pass
                    tried += 1
        self.assertGreater(tried, 3000)


# Runs under Python 2.7 with its email package: parses each file that
# Python 3 stored and writes what Python 2's Mailman would see of it.
PY2_TEXTFORM_HELPER = r'''
import email, email.Generator, json, os, sys
from cStringIO import StringIO

class Generator(email.Generator.Generator):
    # Mailman.Message.Generator of 2.1.39
    def __init__(self, outfp, mangle_from_=True,
                 maxheaderlen=78, children_maxheaderlen=0):
        email.Generator.Generator.__init__(self, outfp,
                mangle_from_=mangle_from_, maxheaderlen=maxheaderlen)
        self.__children_maxheaderlen = children_maxheaderlen
    def clone(self, fp):
        return self.__class__(fp, self._mangle_from_,
                self.__children_maxheaderlen, self.__children_maxheaderlen)

def latin1(s):
    if s is None:
        return None
    return s.decode('latin-1')

result = {}
for name in sorted(os.listdir(sys.argv[1])):
    text = open(os.path.join(sys.argv[1], name), 'rb').read()
    msg = email.message_from_string(text)
    fp = StringIO()
    Generator(fp, mangle_from_=False).flatten(
        msg, unixfrom=msg.get_unixfrom() is not None)
    payload = msg.get_payload()
    result[name] = {
        'unixfrom': latin1(msg.get_unixfrom()),
        'headers': [[latin1(k), latin1(v)] for k, v in msg.items()],
        'payload': isinstance(payload, str) and latin1(payload) or None,
        'flattened': latin1(fp.getvalue()),
    }
json.dump(result, sys.stdout)
'''


# =====================================================================
# List configuration: load_config() and dump_config()

def config_fixtures():
    """[(label, marshalled, data)] for every list configuration of the
    fixtures that can be read: config.pck, config.pck.last, config.db
    and config-good.pck.last."""
    out = []
    for label, kind, data in fixture_files():
        base = label.rsplit('/', 1)[-1]
        if label == CORRUPT:
            continue
        if base in ('config.pck', 'config.pck.last', 'config.db',
                    'config-good.pck.last'):
            out.append((label, kind == 'marshal', data))
    # Written by 2.1.39 with lone surrogates in unicode values
    # (tests/fixtures/py2/MANIFEST.txt).
    with open(SURROGATES, 'rb') as fp:
        out.append(('py2/config-surrogates.pck', False, fp.read()))
    return out


SURROGATES = os.path.join(env.SRC, 'tests', 'fixtures', 'py2',
                          'config-surrogates.pck')


def config_typed(value):
    """typed() of a configuration value, _BounceInfo by its attributes."""
    t = type(value)
    if t.__name__ == '_BounceInfo':
        return ('_BounceInfo', config_typed(vars(value)))
    if t in (list, tuple):
        return (t.__name__, [config_typed(x) for x in value])
    if t is dict:
        return ('dict', sorted(((config_typed(k), config_typed(v))
                                for k, v in value.items()), key=repr))
    return typed(value)


def raw_config(**attrs):
    """A config.pck that holds attrs (raw values) with ASCII byte string
    names, as Python 2 pickles it."""
    return Storage.dumps_pickle(
        {name.encode('ascii'): value for name, value in attrs.items()}, 1)


def stored(config, forms=None):
    """The raw value that dumps_config() gives Python 2 for config."""
    return Storage.loads_pickle(Storage.dumps_config(config, forms))


def strings_in(value, found=None):
    """The types of the strings in a configuration value."""
    if found is None:
        found = set()
    if type(value) in (bytes, str):
        found.add(type(value))
    elif type(value) is dict:
        for k, v in value.items():
            strings_in(k, found)
            strings_in(v, found)
    elif type(value) in (list, tuple):
        for v in value:
            strings_in(v, found)
    elif type(value).__name__ == '_BounceInfo':
        strings_in(vars(value), found)
    return found


RU_DESCRIPTION = 'Русский список рассылки'
RU_SMIRNOV = 'Сергей Смирнов'


class ConfigLoadTest(StorageTestCase):
    """load_config() decodes every attribute of the fixtures by its rule."""

    def load(self, label):
        for name, marshalled, data in config_fixtures():
            if name == label:
                return Storage.load_config(io.BytesIO(data), marshalled)
        raise KeyError(label)

    def test_every_fixture_configuration_loads_as_text(self):
        configs = config_fixtures()
        self.assertGreaterEqual(len(configs), 67)
        for label, marshalled, data in configs:
            with self.subTest(label):
                config = Storage.load_config(io.BytesIO(data), marshalled)
                self.assertIs(type(config), dict)
                self.assertTrue(all(type(k) is str for k in config))
                self.assertEqual(strings_in(config), {str})
                for info in config.get('bounce_info', {}).values():
                    if not label.endswith('config.db'):
                        self.assertEqual(type(info).__name__, '_BounceInfo')
                        self.assertEqual(type(info).__module__,
                                         'Mailman.Bouncer')

    def test_2_1_39_lists_have_the_attributes_of_the_schema(self):
        for name in ('plain', 'priv', 'rich', 'russian'):
            config = self.load('2.1.39/lists/%s/config.pck' % name)
            self.assertEqual(len(config), 145)
            self.assertEqual(set(config) - set(Storage.CONFIG_SCHEMA),
                             set())

    def test_german_list(self):
        config = self.load('2.1.39/lists/rich/config.pck')
        self.assertEqual(config['preferred_language'], 'de')
        self.assertEqual(config['description'],
                         'Reichhaltige Liste f\xfcr \xdcberg\xe4nge')
        self.assertEqual(config['subject_prefix'], '[rich] ')
        self.assertEqual(config['usernames']['carol@example.com'],
                         'Carol M\xfcller')
        self.assertEqual(config['usernames']['kenji@example.jp'],
                         '山田健二')
        self.assertEqual(config['members']['bob.upper@example.com'],
                         'Bob.Upper@example.com')
        self.assertEqual(config['digest_members']['dave@example.com'], 0)
        info = config['bounce_info']['ivan@example.com']
        self.assertEqual(info.member, 'ivan@example.com')
        self.assertIs(type(info.score), float)
        self.assertEqual(info.date, (2026, 11, 24))
        self.assertIsNone(info.cookie)
        info = config['bounce_info']['grace@example.com']
        self.assertIs(type(info.score), int)
        self.assertEqual(info.cookie,
                         '3bb45210dd590417c13aa0e6c8710fff5a306e55')
        self.assertEqual(config['topics'][0],
                         ('Announcements', 'announce|ankuendigung',
                          'Ank\xfcndigungen', False))

    def test_english_list(self):
        config = self.load('2.1.39/lists/plain/config.pck')
        self.assertEqual(config['subject_prefix'], '[Plain] ')
        self.assertEqual(config['real_name'], 'Plain')
        self.assertEqual(config['owner'], ['owner@example.com'])
        self.assertEqual(config['usernames']['paula@example.com'],
                         'Paula Plain')
        self.assertEqual(len(config['password']), 40)

    def test_russian_list_at_every_data_version(self):
        # KOI8-R up to 2.1.14 (data_version 98), recoded on loading;
        # UTF-8 from 2.1.20 (108) on.
        for release, version in (('2.1.3', 88), ('2.1.5', 90),
                                 ('2.1.9', 96), ('2.1.14', 98),
                                 ('2.1.20', 108), ('2.1.29', 110),
                                 ('2.1.33', 112), ('2.1.39', 112)):
            with self.subTest(release):
                config = self.load('%s/lists/russian/config.pck' % release)
                self.assertEqual(config['data_version'], version)
                self.assertEqual(config['description'], RU_DESCRIPTION)
                self.assertEqual(config['usernames']['smirnov@example.ru'],
                                 RU_SMIRNOV)
                self.assertEqual(config['subject_prefix'], '[russian] ')
                self.assertEqual(config['usernames']['john@example.com'],
                                 'John Smith')

    def test_config_db_of_2_0(self):
        config = self.load('oldfmt/config.db')
        self.assertEqual(config['data_version'], 21)
        # An English list: ISO-8859-1 stands for US-ASCII.
        self.assertEqual(config['description'], 'Liste f\xfcr alte Daten')
        self.assertEqual(config['members']['bob.smith@example.com'],
                         'Bob.Smith@example.com')
        for value in config['bounce_info'].values():
            self.assertIs(type(value), list)

    def test_undecodable_bytes_are_kept(self):
        data = raw_config(
            preferred_language=b'ru', data_version=112, real_name=b'X',
            description=b'\xd0\x9f\xff\xfe end',
            usernames={b'a@example.com': b'\xd0\x9f\xff'},
            passwords={b'a@example.com': b'p\xe4ss'},
            subject_prefix='[x] ')
        forms = Storage.ConfigForms()
        config = Storage.loads_config(data, forms=forms)
        self.assertEqual(config['description'], 'П\udcff\udcfe end')
        self.assertEqual(config['usernames']['a@example.com'],
                         'П\udcff')
        self.assertEqual(config['passwords']['a@example.com'], 'p\udce4ss')
        self.assertTypedEqual(stored(config, forms),
                              Storage.loads_pickle(data))
        # Without the forms too: a name with surrogate escapes is written
        # as the bytes it was.
        self.assertTypedEqual(stored(config), Storage.loads_pickle(data))
        # Japanese (EUC-JP) with a broken sequence.
        data = raw_config(preferred_language=b'ja', description=(
            '日本'.encode('euc-jp') + b'\xa4'))
        config = Storage.loads_config(data)
        self.assertEqual(config['description'], '日本\udca4')
        self.assertTypedEqual(stored(config), Storage.loads_pickle(data))

    def test_corrupt_configurations(self):
        self.assertRaises(Storage.CorruptDataError, Storage.load_config,
                          io.BytesIO(fixture(CORRUPT)))
        self.assertRaises(Storage.CorruptDataError, Storage.load_config,
                          io.BytesIO(b''))
        with self.assertRaises(Storage.CorruptDataError) as cm:
            Storage.loads_config(Storage.dumps_pickle([1, 2], 1))
        self.assertEqual(str(cm.exception),
                         'Load() expected to return a dictionary')
        for bad in ({1: 2}, {b'\xe9': 1}, {b'x': {b'\xe9': 1, '\xe9': 2}},
                    {b'x': [{b'\xe9': 1, '\xe9': 2}]},
                    {b'x': nested_list(200)}):
            with self.subTest(bad):
                self.assertRaises(Storage.CorruptDataError,
                                  Storage.loads_config,
                                  Storage.dumps_pickle(bad, 1))
        self.assertRaises(Storage.CorruptDataError, Storage.loads_config,
                          Storage.dumps_marshal([1]), marshalled=True)


class ConfigSharedStringsTest(StorageTestCase):
    """A string the configuration refers to many times (a pickle writes
    it once and refers to it again) is converted once, so that reading
    and writing take memory in proportion to the file."""

    BIG = b'B' * 10000

    def assertOneCopy(self, values):
        self.assertEqual(values[0], 'B' * 10000)
        self.assertTrue(all(v is values[0] for v in values),
                        'the string is copied')

    def test_config(self):
        raw = {b'real_name': b'x', b'preferred_language': b'en',
               b'data_version': 112, b'members': {}, b'passwords': {},
               b'accept_these_nonmembers': [self.BIG] * 100}
        data = Storage.dumps_pickle(raw, 1)
        config = Storage.loads_config(data)
        self.assertOneCopy(config['accept_these_nonmembers'])
        config['info'] = config['accept_these_nonmembers'][0]
        self.assertLess(len(Storage.dumps_config(config)), 2 * len(data))


class ConfigRecodeTest(StorageTestCase):
    """Romanian and Russian text stored before data_version 108 is
    recoded as versions.py of 2.1.39 recodes it."""

    def test_as_versions_py_recodes(self):
        koi8 = RU_DESCRIPTION.encode('koi8-r')
        utf8 = 'Ж'.encode('utf-8')      # valid UTF-8 (and KOI8-R)
        data = raw_config(
            preferred_language=b'ru', data_version=107, real_name=b'R',
            description=koi8, info=utf8, msg_footer='unicode stays',
            topics=[(b'name', b're', koi8, False)],
            usernames={b'a@example.com': koi8, b'b@example.com': 'Б'},
            passwords={b'a@example.com': koi8},
            # Dict keys and instances are not recoded.
            language={koi8: b'ru'},
            bounce_info={b'a@example.com': Storage.Instance(
                'Mailman.Bouncer', '_BounceInfo', {
                    'member': koi8, 'cookie': None, 'score': 1.0,
                    'date': (2026, 1, 1), 'noticesleft': 3,
                    'lastnotice': (1970, 1, 2)})})
        forms = Storage.ConfigForms()
        config = Storage.loads_config(data, forms=forms)
        self.assertEqual(config['description'], RU_DESCRIPTION)
        self.assertEqual(config['info'], 'Ж')
        self.assertEqual(config['topics'][0][2], RU_DESCRIPTION)
        self.assertEqual(config['usernames']['a@example.com'],
                         RU_DESCRIPTION)
        out = stored(config, forms)
        self.assertEqual(out[b'description'], RU_DESCRIPTION.encode())
        self.assertEqual(out[b'info'], utf8)
        self.assertEqual(out[b'msg_footer'], 'unicode stays')
        self.assertEqual(out[b'topics'],
                         [(b'name', b're', RU_DESCRIPTION.encode(), False)])
        self.assertTypedEqual(out[b'usernames'], {
            b'a@example.com': RU_DESCRIPTION.encode(),
            b'b@example.com': 'Б'})
        self.assertEqual(out[b'passwords'][b'a@example.com'],
                         RU_DESCRIPTION.encode())
        self.assertEqual(list(out[b'language']), [koi8])
        self.assertEqual(out[b'bounce_info'][b'a@example.com'].state[
            'member'], koi8)
        # Romanian.
        ro = 'Listă de test'
        config = Storage.loads_config(raw_config(
            preferred_language=b'ro', data_version=90,
            description=ro.encode('iso-8859-2')))
        self.assertEqual(config['description'], ro)
        self.assertEqual(stored(config)[b'description'], ro.encode())

    def test_not_recoded(self):
        koi8 = RU_DESCRIPTION.encode('koi8-r')
        for lang, version in ((b'ru', 108), (b'en', 107), (b'de', 1)):
            with self.subTest(lang, version=version):
                data = raw_config(preferred_language=lang,
                                  data_version=version, description=koi8)
                config = Storage.loads_config(data)
                self.assertEqual(stored(config)[b'description'], koi8)


class ConfigDumpTest(StorageTestCase):
    """dumps_config() writes what 2.1.39 stores, by the rules."""

    def test_save_and_reload_is_the_identity(self):
        for label, marshalled, data in config_fixtures():
            with self.subTest(label):
                forms = Storage.ConfigForms()
                config = Storage.loads_config(data, marshalled, forms)
                again = Storage.ConfigForms()
                saved = Storage.dumps_config(config, forms)
                reloaded = Storage.loads_config(saved, forms=again)
                self.assertEqual(config_typed(reloaded),
                                 config_typed(config))
                self.assertEqual(Storage.dumps_config(reloaded, again),
                                 saved)
                if '/russian/' in label and config['data_version'] < 108:
                    continue
                orig = (Storage.loads_marshal if marshalled
                        else Storage.loads_pickle)(data)
                self.assertTypedEqual(Storage.loads_pickle(saved), orig)

    def new_list(self, **attrs):
        config = {'preferred_language': 'de', 'real_name': 'Liste',
                  'data_version': 112}
        config.update(attrs)
        return config

    def test_byte_string_is_written_as_a_byte_string(self):
        # A ByteString is written as a Python 2 str in the list's charset
        # whatever the rule: a name that the NAME rule writes as unicode.
        config = self.new_list(usernames={
            'a@example.com': Storage.ByteString('Jane'),
            'b@example.com': Storage.ByteString('J\xf6rg'),
            'c@example.com': 'Jane'})
        raw = Storage.loads_pickle(Storage.dumps_config(config))
        self.assertTypedEqual(raw[b'usernames'], {
            b'a@example.com': b'Jane', b'b@example.com': b'J\xf6rg',
            b'c@example.com': 'Jane'})
        # It reads back as the text, and is written back as it was read.
        forms = Storage.ConfigForms()
        again = Storage.loads_config(Storage.dumps_config(config),
                                     forms=forms)
        self.assertEqual(again['usernames']['a@example.com'], 'Jane')
        self.assertTypedEqual(Storage.loads_pickle(
            Storage.dumps_config(again, forms))[b'usernames'],
            raw[b'usernames'])

    def test_rules(self):
        from Mailman.Bouncer import _BounceInfo
        info = _BounceInfo('b@example.com', 2.0, (2026, 11, 24), 3)
        info.cookie = 'ab' * 20
        config = self.new_list(
            description='Gr\xfc\xdfe €', subject_prefix='[Liste] ',
            info='', owner=['owner@example.com'],
            members={'a@example.com': 0, 'b@example.com': 'B@example.com'},
            passwords={'a@example.com': 'geheim'},
            usernames={'a@example.com': 'J\xf6rg', 'b@example.com': 'B\udce4'},
            bounce_info={'b@example.com': info},
            delivery_status={'b@example.com': (2, 1795539661.5)},
            topics=[('Hard', 'hard|soft', 'Gr\xfc\xdfe', True)],
            header_filter_rules=[('^Subject: x', 3, False)],
            mod_password=None, last_post_time=0, advertised=True,
            post_id=1.0)
        self.assertTypedEqual(stored(config), {
            b'preferred_language': b'de', b'real_name': b'Liste',
            b'data_version': 112,
            # Text in ISO-8859-1; the euro sign as a browser sends it.
            b'description': b'Gr\xfc\xdfe &#8364;',
            # The default of a new list is a byte string.
            b'subject_prefix': b'[Liste] ',
            b'info': b'', b'owner': [b'owner@example.com'],
            b'members': {b'a@example.com': 0,
                         b'b@example.com': b'B@example.com'},
            b'passwords': {b'a@example.com': b'geheim'},
            b'usernames': {b'a@example.com': 'J\xf6rg',
                           b'b@example.com': b'B\xe4'},
            b'bounce_info': {b'b@example.com': Storage.Instance(
                'Mailman.Bouncer', '_BounceInfo', {
                    'member': b'b@example.com', 'cookie': b'ab' * 20,
                    'score': 2.0, 'date': (2026, 11, 24), 'noticesleft': 3,
                    'lastnotice': info.lastnotice})},
            b'delivery_status': {b'b@example.com': (2, 1795539661.5)},
            b'topics': [(b'Hard', b'hard|soft', b'Gr\xfc\xdfe', True)],
            b'header_filter_rules': [(b'^Subject: x', 3, False)],
            b'mod_password': None, b'last_post_time': 0,
            b'advertised': True, b'post_id': 1.0,
        })
        # A subject prefix set through the web is unicode.
        config['subject_prefix'] = '[Gr\xfc\xdfe] '
        self.assertTypedEqual(stored(config)[b'subject_prefix'],
                              '[Gr\xfc\xdfe] ')

    def test_unchanged_values_keep_their_form(self):
        # 2.1.39 can hold unicode where the rule writes a byte string and
        # the other way round; loading and saving keeps them, a change
        # writes the rule's form.
        data = raw_config(
            preferred_language=b'en', real_name=b'Plain',
            subject_prefix='[Plain] ', description='set by config_list',
            usernames={b'a@example.com': b'From add_members',
                       b'b@example.com': 'From the web'},
            topics=[(b'name', 'regexp', b'text', False)])
        forms = Storage.ConfigForms()
        config = Storage.loads_config(data, forms=forms)
        self.assertEqual(sorted(forms.attributes),
                         ['description', 'subject_prefix', 'topics'])
        self.assertEqual(list(forms.items['usernames']), ['a@example.com'])
        self.assertTypedEqual(stored(config, forms),
                              Storage.loads_pickle(data))
        config['subject_prefix'] = '[New] '
        config['description'] = 'changed'
        config['usernames']['a@example.com'] = 'Changed'
        config['usernames']['c@example.com'] = 'New'
        config['topics'].append(('second', 're', 'more', True))
        out = stored(config, forms)
        self.assertTypedEqual(out[b'subject_prefix'], '[New] ')
        self.assertTypedEqual(out[b'description'], b'changed')
        self.assertTypedEqual(out[b'usernames'], {
            b'a@example.com': 'Changed', b'b@example.com': 'From the web',
            b'c@example.com': 'New'})
        self.assertTypedEqual(out[b'topics'], [
            (b'name', b'regexp', b'text', False),
            (b'second', b're', b'more', True)])
        # A value equal in Python but of another type is a change.
        config = Storage.loads_config(raw_config(x=[1, b'\xe9', 'u']),
                                      forms=forms)
        config['x'][0] = True
        self.assertTypedEqual(stored(config, forms)[b'x'],
                              [True, b'\xe9', b'u'])

    def test_attributes_not_in_the_schema(self):
        # The default rule: text in the list's charset, written as a byte
        # string unless it was read as unicode and did not change.
        self.assertIs(Storage.DEFAULT_RULE, Storage.TEXT)
        self.assertNotIn('site_extra', Storage.CONFIG_SCHEMA)
        data = raw_config(preferred_language=b'de',
                          site_extra=[b'Gr\xfc\xdfe', 'unicode', 1],
                          site_text='Gr\xfc\xdfe')
        forms = Storage.ConfigForms()
        config = Storage.loads_config(data, forms=forms)
        self.assertTypedEqual(config['site_extra'], ['Gr\xfc\xdfe',
                                                     'unicode', 1])
        self.assertTypedEqual(stored(config, forms),
                              Storage.loads_pickle(data))
        config['site_text'] = 'Gr\xfc\xdfe!'
        config['site_new'] = {'k\xe9y': ('€', None, 2.5)}
        out = stored(config, forms)
        self.assertTypedEqual(out[b'site_text'], b'Gr\xfc\xdfe!')
        self.assertTypedEqual(out[b'site_new'],
                              {b'k\xe9y': (b'&#8364;', None, 2.5)})
        self.assertTypedEqual(out[b'site_extra'],
                              [b'Gr\xfc\xdfe', 'unicode', 1])
        # Bytes are a Python 2 str as they are.
        self.assertTypedEqual(stored({'x': b'\xff'})[b'x'], b'\xff')

    def test_values_that_cannot_be_stored(self):
        for bad in ({'x': {1, 2}}, {'x': [object()]}, {1: 2},
                    {'\xe9': 1}, {'x': bytearray(b'a')},
                    {'x': Storage.Instance('os', 'system', {})}):
            with self.subTest(bad):
                fp = io.BytesIO()
                self.assertRaises(TypeError, Storage.dump_config, bad, fp)
                self.assertEqual(fp.getvalue(), b'')
        loop = []
        loop.append(loop)
        self.assertRaises(ValueError, Storage.dumps_config, {'x': loop})
        self.assertRaises(ValueError, Storage.dumps_config,
                          {'x': nested_list(200)})
        self.assertRaises(ValueError, Storage.dumps_config,
                          {'x': {b'a': 1, 'a': 2}})



class HeaderFilterRulesDumpTest(StorageTestCase):
    def new_list(self, **attrs):
        config = {'preferred_language': 'de', 'real_name': 'Liste',
                  'data_version': 112}
        config.update(attrs)
        return config

    def test_non_ascii_header_filter_patterns_are_written_as_unicode(self):
        # As the Privacy page of 2.1.39 stored a pattern
        # (Utils.xml_to_unicode()); an ASCII one as a byte string, which
        # Python 2 takes for the same.
        config = self.new_list(header_filter_rules=[
            ('^Subject: K\xe4se', 3, False), ('^X-Spam: yes', 2, False)])
        raw = Storage.loads_pickle(Storage.dumps_config(config))
        self.assertTypedEqual(raw[b'header_filter_rules'], [
            ('^Subject: K\xe4se', 3, False), (b'^X-Spam: yes', 2, False)])
        # Raw bytes, from a pattern stored by Python 2 as a byte string
        # that does not decode, are written as those bytes.
        config['header_filter_rules'] = [('K\udcc3\udca4se', 3, False)]
        raw = Storage.loads_pickle(Storage.dumps_config(config))
        self.assertTypedEqual(raw[b'header_filter_rules'],
                              [(b'K\xc3\xa4se', 3, False)])


class UnicodeWriterTest(StorageTestCase):
    """Storage.Unicode: a Python 2 unicode with lone surrogates."""

    def test_written_as_python2_writes_it(self):
        # The bytes of Python 2.7's cPickle.dumps(u'Bad \\udce4 utf8', p).
        self.assertEqual(
            Storage.dumps_pickle(Storage.Unicode('Bad \udce4 utf8'), 1),
            b'X\x0c\x00\x00\x00Bad \xed\xb3\xa4 utf8q\x01.')
        self.assertEqual(
            Storage.dumps_pickle(Storage.Unicode('Bad \udce4 utf8'), 0),
            b'VBad \\udce4 utf8\np1\n.')
        self.assertEqual(Storage.loads_pickle(Storage.dumps_pickle(
            [Storage.Unicode('\ud83d x')], 1)), ['\ud83d x'])

    def test_plain_str_with_surrogates_is_still_refused(self):
        self.assertRaises(TypeError, Storage.dumps_pickle, 'a\udce4', 1)
        self.assertRaises(TypeError, Storage.dumps_marshal,
                          Storage.Unicode('a\udce4'))


class ConfigFormsMoreTest(StorageTestCase):
    """Lone surrogates, the ASCII rule, the subject prefix and the
    charset after a change of language."""

    def surrogates(self):
        with open(SURROGATES, 'rb') as fp:
            data = fp.read()
        forms = Storage.ConfigForms()
        return data, Storage.loads_config(data, forms=forms), forms

    def test_lone_surrogates_are_written_back(self):
        data, config, forms = self.surrogates()
        self.assertEqual(config['usernames']['emoji@example.com'],
                         'Emoji \ud83d Fan')
        self.assertEqual(config['subject_prefix'], '[x \ude00] ')
        config['description'] = 'changed'
        out = stored(config, forms)
        orig = Storage.loads_pickle(data)
        for name in (b'usernames', b'subject_prefix', b'passwords'):
            self.assertTypedEqual(out[name], orig[name])
        # A value set by the port with surrogate escapes is bytes; one
        # with other lone surrogates is a unicode that keeps them.
        config['usernames']['emoji@example.com'] = 'New \udcff'
        self.assertTypedEqual(
            stored(config, forms)[b'usernames'][b'emoji@example.com'],
            b'New \xff')
        config['usernames']['emoji@example.com'] = 'New \ud83d'
        self.assertTypedEqual(
            stored(config, forms)[b'usernames'][b'emoji@example.com'],
            'New \ud83d')

    def test_ascii_rule_holds_bytes(self):
        data, config, forms = self.surrogates()
        password = config['passwords']['bytes@example.com']
        self.assertEqual(password, 'p\udce4sswort')
        self.assertEqual(
            stored(config, forms)[b'passwords'][b'bytes@example.com'],
            b'p\xe4sswort')
        self.assertEqual(stored(config)[b'passwords'][b'bytes@example.com'],
                         b'p\xe4sswort')
        config['passwords']['emoji@example.com'] = 'p\xe4sswort'
        with self.assertRaises(ValueError) as cm:
            Storage.dumps_config(config, forms)
        self.assertIn('attribute passwords', str(cm.exception))
        self.assertIn('emoji@example.com', str(cm.exception))
        self.assertRaises(ValueError, Storage.dumps_config,
                          {'owner': ['j\xf6rg@example.com']})
        self.assertRaises(ValueError, Storage.dumps_config,
                          {'password': '\ud800'})
        # A Python 2 unicode password (config_list) is kept as it was.
        data = raw_config(password='p\xe4ss')
        forms = Storage.ConfigForms()
        config = Storage.loads_config(data, forms=forms)
        self.assertTypedEqual(stored(config, forms)[b'password'], 'p\xe4ss')

    def test_prefix_keeps_the_form_it_was_read_in(self):
        from Mailman import mm_cfg
        data = raw_config(real_name=b'Plain', subject_prefix=b'[Plain] ')
        forms = Storage.ConfigForms()
        config = Storage.loads_config(data, forms=forms)
        config['real_name'] = 'PLAIN'
        self.assertTypedEqual(stored(config, forms)[b'subject_prefix'],
                              b'[Plain] ')
        config['subject_prefix'] = '[PLAIN] '
        self.assertTypedEqual(stored(config, forms)[b'subject_prefix'],
                              b'[PLAIN] ')
        config['subject_prefix'] = '[edited] '
        self.assertTypedEqual(stored(config, forms)[b'subject_prefix'],
                              '[edited] ')
        # A site's default with another attribute, as InitVars() fills
        # it in, is still the default of a new list.
        saved = mm_cfg.DEFAULT_SUBJECT_PREFIX
        mm_cfg.DEFAULT_SUBJECT_PREFIX = '[%(real_name)s at %(host_name)s] '
        try:
            config = {'real_name': 'New', 'host_name': 'example.com',
                      'subject_prefix': '[New at example.com] '}
            self.assertTypedEqual(stored(config)[b'subject_prefix'],
                                  b'[New at example.com] ')
        finally:
            mm_cfg.DEFAULT_SUBJECT_PREFIX = saved

    def test_text_follows_the_language(self):
        # 2.1.39 kept the bytes of the old charset when the language
        # changed; the port writes the text in the new one.
        data = raw_config(preferred_language=b'de',
                          description=b'F\xfcr alle')
        forms = Storage.ConfigForms()
        config = Storage.loads_config(data, forms=forms)
        config['preferred_language'] = 'ru'
        self.assertEqual(stored(config, forms)[b'description'],
                         b'F\xc3\xbcr alle')
        # A language that Mailman does not know: US-ASCII, the other
        # characters as character references.
        config['preferred_language'] = 'xx'
        self.assertEqual(stored(config, forms)[b'description'],
                         b'F&#252;r alle')

    def test_shared_container_follows_each_rule(self):
        shared = ['J\xf6rg']
        out = stored({'preferred_language': 'de',
                      'usernames': {'a@example.com': shared},
                      'site_names': shared})
        self.assertTypedEqual(out[b'usernames'][b'a@example.com'],
                              ['J\xf6rg'])
        self.assertTypedEqual(out[b'site_names'], [b'J\xf6rg'])


# Runs under Python 2.7: loads the configurations that the port wrote
# and the originals, under cPickle and pickle (marshal for config.db),
# with stub classic classes for the instances, and compares them type
# for type; a Russian or Romanian original from before data_version 108
# is first recoded by the code of versions.py of 2.1.39.  For the lists
# that the port made it reports the type of every value by path and the
# values of some attributes.
PY2_CONFIG_HELPER = r'''
import cPickle, json, marshal, pickle, sys, types

for module in ('Mailman', 'Mailman.Bouncer'):
    sys.modules[module] = types.ModuleType(module)
sys.modules['Mailman'].Bouncer = sys.modules['Mailman.Bouncer']
sys.modules['Mailman.Bouncer']._BounceInfo = types.ClassType(
    '_BounceInfo', (), {'__module__': 'Mailman.Bouncer'})

def inst(module, name, state):
    return types.InstanceType(getattr(sys.modules[module], name), state)

def norm(v):
    t = type(v)
    if t is types.InstanceType:
        return ('inst', v.__class__.__module__, v.__class__.__name__,
                norm(v.__dict__))
    if t is dict:
        return ('dict', sorted((norm(k), norm(x)) for k, x in v.items()))
    if t in (list, tuple):
        return (t.__name__, [norm(x) for x in v])
    if t is float:
        return ('float', repr(v))
    return (t.__name__, v)

# versions.py of Mailman 2.1.39, UpdateOldVars(): recode(), doitem()
# and convert(), applied to the attributes of a loaded configuration.
def recode(mlist, f, t):
    for x in mlist.keys():
        nv = doitem(mlist[x], f, t)
        if nv:
            mlist[x] = nv

def doitem(v, f, t):
    changed = False
    if isinstance(v, str):
        return convert(v, f, t)
    elif isinstance(v, list):
        for i in range(len(v)):
            nv = doitem(v[i], f, t)
            if nv:
                changed = True
                v[i] = nv
        if changed:
            return v
        else:
            return None
    elif isinstance(v, tuple):
        nt = ()
        for i in range(len(v)):
            nv = doitem(v[i], f, t)
            if nv:
                changed = True
                nt += (nv,)
            else:
                nt += (v[i],)
        if changed:
            return nt
        else:
            return None
    elif isinstance(v, dict):
        for k, ov in v.items():
            nv = doitem(ov, f, t)
            if nv:
                changed = True
                v[k] = nv
        if changed:
            return v
        else:
            return None
    else:
        return None

def convert(s, f, t):
    try:
        u = unicode(s, f)
        is_f = True
    except ValueError:
        is_f = False
    try:
        unicode(s, t)
        is_t = True
    except ValueError:
        is_t = False
    if is_f and not is_t:
        return u.encode(t, 'replace')
    else:
        return None

def paths(v, path, out):
    t = type(v)
    if t is dict:
        for k, x in v.items():
            paths(k, path + '{k}', out)
            paths(x, path + '{v}', out)
    elif t is list:
        for x in v:
            paths(x, path + '[*]', out)
    elif t is tuple:
        for i, x in enumerate(v):
            paths(x, '%s[%d]' % (path, i), out)
    elif t is types.InstanceType:
        out.add('%s:%s.%s' % (path, v.__class__.__module__,
                              v.__class__.__name__))
        for k, x in v.__dict__.items():
            paths(x, path + '.' + k, out)
    else:
        out.add(path + ':' + t.__name__)
    return out

def load(path, mod):
    return mod.load(open(path, 'rb'))

job = json.load(open(sys.argv[1]))
result = {'pairs': [], 'created': {}, 'snapshot': []}
for label, orig, kind, new, charset in job['pairs']:
    for mod in (cPickle, pickle):
        a = load(orig, kind == 'marshal' and marshal or mod)
        if charset:
            recode(a, charset, 'utf-8')
        try:
            b = norm(load(new, mod))
        except Exception, e:
            b = 'cannot load: %s: %s' % (e.__class__.__name__, e)
        a = norm(a)
        result['pairs'].append(
            [label, mod.__name__, a == b and 'same' or repr(b)[:300]])
snapshot = set()
for path in job['snapshot']:
    for k, x in load(path, cPickle).items():
        paths(x, k, snapshot)
result['snapshot'] = sorted(snapshot)
for name, path, expected in job['created']:
    found = {}
    for mod in (cPickle, pickle):
        d = load(path, mod)
        found[mod.__name__] = {
            'paths': sorted(reduce(lambda s, k: paths(d[k], k, s), d,
                                   set())),
            'values': dict((k, norm(d.get(k)) == norm(eval(src))
                            or repr(d.get(k))) for k, src in expected),
        }
    result['created'][name] = found
json.dump(result, sys.stdout)
'''


@unittest.skipUnless(os.path.exists(PYTHON2), 'no %s' % PYTHON2)
class TextFormPython2Test(StorageTestCase):
    """Python 2 parses what message_to_raw() gives into a message with the
    same envelope header, headers and payload, which it writes out as
    the same text."""

    def test_python2_reads_the_text_form(self):
        tmp = tempfile.mkdtemp()
        try:
            msgdir = os.path.join(tmp, 'msg')
            os.mkdir(msgdir)
            messages = {}
            for name, srcs in py2msg_manifest():
                msg = Storage.message_from_raw(raw_message(srcs[0]))
                messages[name] = msg
                with open(os.path.join(msgdir, name), 'wb') as fp:
                    fp.write(Storage.message_to_raw(msg))
            helper = os.path.join(tmp, 'helper.py')
            with open(helper, 'w') as fp:
                fp.write(PY2_TEXTFORM_HELPER)
            environ = dict(os.environ)
            environ.pop('PYTHONPATH', None)
            proc = subprocess.run([PYTHON2, '-E', '-s', helper, msgdir],
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, env=environ,
                                  cwd=tmp, timeout=600)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode())
            result = json.loads(proc.stdout.decode())
        finally:
            shutil.rmtree(tmp)

        def latin1(s):
            if s is None:
                return None
            return s.encode('ascii', 'surrogateescape').decode('latin-1')

        self.assertEqual(sorted(result), sorted(messages))
        unixfroms = 0
        for name, msg in sorted(messages.items()):
            with self.subTest(name):
                got = result[name]
                stored = Storage.message_to_raw(msg)
                self.assertEqual(got['flattened'], stored.decode('latin-1'))
                # what is stored is what both read
                msg = Storage.message_from_raw(stored)
                self.assertEqual(got['unixfrom'], latin1(msg.get_unixfrom()))
                unixfroms += got['unixfrom'] is not None
                self.assertEqual(got['headers'],
                                 [[latin1(k), latin1(v)]
                                  for k, v in msg.raw_items()])
                if not msg.is_multipart():
                    self.assertEqual(got['payload'],
                                     latin1(msg.get_payload()))
        self.assertGreaterEqual(unixfroms, 1)


@unittest.skipUnless(os.path.exists(PYTHON2), 'no %s' % PYTHON2)
class ConfigPython2Test(UnitTestCase):
    """Python 2.7 loads the configurations that the port writes as the
    values and types that Mailman 2.1.39 stores."""

    @classmethod
    def setUpClass(cls):
        UnitTestCase.setUpClass()
        StorageTestCase.setUpClass()
        cls.dir = tempfile.mkdtemp()
        try:
            cls.prepare()
        except BaseException:
            shutil.rmtree(cls.dir)
            raise

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir)

    @classmethod
    def prepare(cls):
        job = {'pairs': [], 'snapshot': [], 'created': []}
        cls.bytes_names = 0
        for i, (label, marshalled, data) in enumerate(config_fixtures()):
            orig = os.path.join(cls.dir, 'orig%d' % i)
            new = os.path.join(cls.dir, 'new%d' % i)
            with open(orig, 'wb') as fp:
                fp.write(data)
            forms = Storage.ConfigForms()
            config = Storage.loads_config(data, marshalled, forms)
            with open(new, 'wb') as fp:
                Storage.dump_config(config, fp, forms)
            raw = (Storage.loads_marshal if marshalled
                   else Storage.loads_pickle)(data)
            if any(type(v) is bytes
                   for v in raw.get(b'usernames', {}).values()):
                cls.bytes_names += 1
            charset = None
            if config.get('data_version', 0) < 108:
                charset = {'ru': 'koi8-r', 'ro': 'iso-8859-2'}.get(
                    config.get('preferred_language'))
            job['pairs'].append((label, orig, marshalled and 'marshal'
                                 or 'pickle', new, charset))
            if label.startswith('2.1.39/') and label.endswith('/config.pck'):
                job['snapshot'].append(orig)
        cls.npairs = len(job['pairs'])
        cls.created = cls.create_lists()
        for name, (path, expected) in sorted(cls.created.items()):
            job['created'].append(
                (name, path, sorted((k, py2_source(v))
                                    for k, v in expected.items())))
        jobfile = os.path.join(cls.dir, 'job.json')
        with open(jobfile, 'w') as fp:
            json.dump(job, fp)
        helper = os.path.join(cls.dir, 'helper.py')
        with open(helper, 'w') as fp:
            fp.write(PY2_CONFIG_HELPER)
        environ = dict(os.environ)
        environ.pop('PYTHONPATH', None)
        proc = subprocess.run([PYTHON2, '-E', '-s', helper, jobfile],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=environ, cwd=cls.dir, timeout=600)
        if proc.returncode:
            raise AssertionError('python2 failed:\n%s'
                                 % proc.stderr.decode())
        cls.result = json.loads(proc.stdout.decode())

    @classmethod
    def create_lists(cls):
        """Make lists as the port's code makes them, save them, and return
        {name: (copy of config.pck, {attribute: raw value that 2.1.39
        stores for the same actions})}."""
        import time
        from Mailman import MailList, MemberAdaptor, mm_cfg
        from Mailman.Bouncer import _BounceInfo
        env.reset_var()
        out = {}
        today = time.localtime()[:3]
        for name, lang, description, names in (
                ('rich', 'de', 'Reichhaltige Liste f\xfcr \xdcberg\xe4nge',
                 {'carol@example.com': 'Carol M\xfcller',
                  'kenji@example.jp': '山田健二'}),
                ('russian', 'ru', RU_DESCRIPTION,
                 {'smirnov@example.ru': RU_SMIRNOV})):
            charset = Storage.config_charset(lang)
            mlist = MailList.MailList()
            mlist.Create(name, 'owner@example.com', 'pw')
            try:
                mlist.preferred_language = lang
                mlist.available_languages = ['en', lang]
                mlist.description = description
                mlist.subject_prefix = '[%s] ' % name
                mlist.topics = [('Announcements', 'announce|news',
                                 description, False)]
                mlist.header_filter_rules = [('^Subject: .*spam', 3, False)]
                for addr, realname in sorted(names.items()):
                    mlist.addNewMember(addr, realname=realname,
                                       password='pw-' + addr[0])
                mlist.addNewMember('Bob.Upper@Example.COM', digest=1,
                                   password='bobpw')
                mlist.addNewMember('grace@example.com', password='gpw')
                info = _BounceInfo('grace@example.com', 1.0, today, 3)
                mlist.setBounceInfo('grace@example.com', info)
                mlist.setDeliveryStatus('bob.upper@example.com',
                                        MemberAdaptor.BYUSER)
                mlist.setMemberOption('grace@example.com', mm_cfg.Moderate,
                                      1)
                mlist.Save()
                status = mlist.delivery_status['bob.upper@example.com']
            finally:
                mlist.Unlock()
            path = os.path.join(cls.dir, 'created-' + name)
            shutil.copy(os.path.join(mlist.fullpath(), 'config.pck'), path)
            enc = lambda s: s.encode(charset)
            expected = {
                'preferred_language': lang.encode(),
                'description': enc(description),
                # Set through the web: unicode.
                'subject_prefix': '[%s] ' % name,
                'usernames': {addr.encode(): realname
                              for addr, realname in names.items()},
                'members': dict(
                    [(addr.encode(), 0) for addr in names] +
                    [(b'grace@example.com', 0)]),
                'digest_members': {
                    b'bob.upper@example.com': b'Bob.Upper@Example.COM'},
                'passwords': dict(
                    [(addr.encode(), ('pw-' + addr[0]).encode())
                     for addr in names] +
                    [(b'bob.upper@example.com', b'bobpw'),
                     (b'grace@example.com', b'gpw')]),
                'topics': [(b'Announcements', b'announce|news',
                            enc(description), False)],
                'header_filter_rules': [(b'^Subject: .*spam', 3, False)],
                'bounce_info': {b'grace@example.com': Storage.Instance(
                    'Mailman.Bouncer', '_BounceInfo', {
                        'member': b'grace@example.com', 'cookie': None,
                        'score': 1.0, 'date': today, 'noticesleft': 3,
                        'lastnotice': info.lastnotice})},
                'delivery_status': {b'bob.upper@example.com': status},
                'user_options': dict(
                    [(addr.encode(), mlist.new_member_options)
                     for addr in names] +
                    [(b'bob.upper@example.com', mlist.new_member_options),
                     (b'grace@example.com',
                      mm_cfg.Moderate | mlist.new_member_options)]),
                'owner': [b'owner@example.com'],
                'available_languages': [b'en', lang.encode()],
                'real_name': name.capitalize().encode(),
            }
            out[name] = (path, expected)
        return out

    def test_rewritten_fixtures_load_equal(self):
        results = self.result['pairs']
        self.assertGreaterEqual(self.npairs, 67)
        # The Russian lists hold names that bin/add_members stored as
        # byte strings next to unicode ones.
        self.assertGreaterEqual(self.bytes_names, 16)
        self.assertEqual(len(results), 2 * self.npairs)
        self.assertEqual([r for r in results if r[2] != 'same'], [])

    def test_lists_made_by_the_port(self):
        snapshot = set(self.result['snapshot'])
        self.assertIn('usernames{v}:unicode', snapshot)
        self.assertEqual(sorted(self.result['created']),
                         ['rich', 'russian'])
        for name, found in sorted(self.result['created'].items()):
            for mod in ('cPickle', 'pickle'):
                with self.subTest(name, module=mod):
                    values = found[mod]['values']
                    self.assertEqual(
                        {k: v for k, v in values.items() if v is not True},
                        {})
                    self.assertEqual(len(values),
                                     len(self.created[name][1]))
                    # Every value has a type that 2.1.39 stores at that
                    # place itself (in its own lists of the snapshot).
                    self.assertEqual(
                        set(found[mod]['paths']) - snapshot, set())


# =====================================================================
# Pending requests: load_pending() and dump_pending()

def pending_fixtures():
    """[(label, data)] for every pending.pck of the fixtures: the old
    format and those of the snapshots (data/pending.pck of 2.1.3 is the
    site-wide database of releases before 2.1.5)."""
    return [(label, data) for label, kind, data in fixture_files()
            if label.rsplit('/', 1)[-1] == 'pending.pck']


def pending_typed(value):
    """typed() of a pending database or record as the port holds it: a
    UserDesc by its attributes, a message by its class and text."""
    t = type(value)
    if t.__name__ == 'UserDesc':
        return ('UserDesc', pending_typed(vars(value)))
    if hasattr(value, 'as_stored_bytes'):
        return ('Message', t.__name__, value.as_stored_bytes())
    if t in (list, tuple):
        return (t.__name__, [pending_typed(x) for x in value])
    if t is dict:
        return ('dict', sorted(((pending_typed(k), pending_typed(v))
                                for k, v in value.items()), key=repr))
    return typed(value)


def userdesc(**attrs):
    """A UserDesc with exactly the attributes attrs."""
    from Mailman.UserDesc import UserDesc
    ud = UserDesc()
    vars(ud).update(attrs)
    return ud


def raw_userdesc(**state):
    return Storage.Instance('Mailman.UserDesc', 'UserDesc', state)


PROBE = (b'From: MAILER-DAEMON@example.com\n'
         b'To: rich-bounces@example.com\n'
         b'Subject: Undelivered Mail Returned to Sender\n\n'
         b'Gr\xc3\xbc\xc3\x9fe, the probe bounced.\n')
ANNA = 'Anna M\xfcller'
C1, C2, C3, C4, C5, C6, C7, C8 = [c * 40 for c in '12345678']


def port_records():
    """{cookie: record} of every kind, as the port's code pends them, and
    {cookie: raw record} that Python 2 is given for them: the records
    that 2.1.39 stores, except that the message of a P record is its
    text."""
    msg = Storage.message_from_raw(PROBE)
    records = {
        C1: ('S', userdesc(address='anna@example.com', fullname=ANNA,
                           password='secret', digest=1, language='de')),
        # MailList.InviteNewMember() adds invitation.
        C2: ('S', userdesc(address='bob@example.com', fullname='',
                           password='bobpw', digest=0, language='en',
                           invitation='rich')),
        C3: ('U', 'carol@example.com'),
        C4: ('C', 'dave@example.com', 'dave@example.org', 1),
        C5: ('H', 7),
        C6: ('E', 'rich', 'grace@example.com'),
        C7: ('P', 'grace@example.com', msg),
        C8: (),
    }
    raw = {
        C1: (b'S', raw_userdesc(address=b'anna@example.com', fullname=ANNA,
                                password=b'secret', digest=1,
                                language=b'de')),
        C2: (b'S', raw_userdesc(address=b'bob@example.com', fullname='',
                                password=b'bobpw', digest=0, language=b'en',
                                invitation=b'rich')),
        C3: (b'U', b'carol@example.com'),
        C4: (b'C', b'dave@example.com', b'dave@example.org', 1),
        C5: (b'H', 7),
        C6: (b'E', b'rich', b'grace@example.com'),
        C7: (b'P', b'grace@example.com', PROBE),
        C8: (),
    }
    return records, raw


def pending_db(records, version=2):
    db = dict(records)
    db['evictions'] = {c: 1795798875.5 + i
                       for i, c in enumerate(sorted(records))}
    db['version'] = version
    return db


def raw_pending(records, version=2):
    raw = {k.encode('ascii'): v for k, v in records.items()}
    raw[b'evictions'] = {c.encode('ascii'): 1795798875.5 + i
                         for i, c in enumerate(sorted(records))}
    raw[b'version'] = version
    return raw


class PendingLoadTest(StorageTestCase):
    """load_pending() gives the records of every pending database of the
    fixtures as the port's values."""

    def load(self, label, forms=None):
        return Storage.loads_pending(fixture(label), forms)

    def test_every_fixture_loads(self):
        from Mailman.Message import Message
        from Mailman.UserDesc import UserDesc
        fixtures = pending_fixtures()
        # oldfmt, data/pending.pck of 2.1.3 and three lists of each of
        # the seven other releases.
        self.assertEqual(len(fixtures), 23)
        layouts = {
            'S': (str, UserDesc), 'U': (str, str), 'C': (str, str, str, int),
            'H': (str, int), 'E': (str, str, str), 'P': (str, str, Message),
        }
        kinds = set()
        for label, data in fixtures:
            with self.subTest(label):
                db = Storage.load_pending(io.BytesIO(data))
                self.assertIs(type(db['version']), int)
                for cookie, when in db['evictions'].items():
                    self.assertRegex(cookie, '^[0-9a-f]{40}$')
                    self.assertIs(type(when), float)
                for key, rec in db.items():
                    self.assertIs(type(key), str)
                    if key in ('evictions', 'version'):
                        continue
                    self.assertRegex(key, '^[0-9a-f]{40}$')
                    self.assertIs(type(rec), tuple)
                    kinds.add(rec[:1])
                    if not rec:
                        continue
                    self.assertEqual(len(rec), len(layouts[rec[0]]))
                    for value, cls in zip(rec, layouts[rec[0]]):
                        self.assertIsInstance(value, cls)
                    if rec[0] == 'S':
                        ud = rec[1]
                        self.assertEqual(
                            {k: type(v) for k, v in vars(ud).items()},
                            {'address': str, 'fullname': str,
                             'password': str, 'digest': int,
                             'language': str})
        self.assertEqual(kinds, {(), ('S',), ('U',), ('C',), ('H',),
                                 ('E',), ('P',)})

    def test_old_format(self):
        db = self.load('oldfmt/pending.pck')
        self.assertEqual(db['version'], 1)
        self.assertEqual(db['0034dd45cd730f78b7e7ee22ca9f9a64fbef6396'], ())
        self.assertEqual(
            pending_typed(db['63281777d895fb2afb06a66f789a8f64dee36786']),
            pending_typed(('S', userdesc(
                address='alice@example.com', fullname='Alice Old',
                password='alicepw', digest=1, language='en'))))
        self.assertTypedEqual(
            db['98a22a3238daf513b64b7a7738ffb17fbac3346c'],
            ('C', 'alice@example.com', 'alice@example.net', 0))
        self.assertTypedEqual(
            db['8c58d03096d0169885dcb3da8b65d355c1882b88'],
            ('E', 'oldlist', 'bob@example.com'))
        self.assertTypedEqual(
            db['3a76c55af7849475d2eca44b2fd1dc005c966809'], ('H', 99))
        self.assertTypedEqual(
            db['evictions']['98a22a3238daf513b64b7a7738ffb17fbac3346c'],
            1075259203.0)

    def test_records_of_2139(self):
        db = self.load('2.1.39/lists/plain/pending.pck')
        self.assertEqual(db['version'], 2)
        self.assertEqual(
            pending_typed(db['76d4f655e305014d373ca3694c2692a18e9e0365']),
            pending_typed(('S', userdesc(
                address='victor@example.com', fullname='Victor Pending',
                password='victor-pw', digest=0, language='en'))))
        self.assertTypedEqual(db['0f037f50c28e3c3ff8b37c3a76ee77f2b719d31f'],
                              ('U', 'quentin@example.com'))
        self.assertTypedEqual(
            db['d14720fc27a8feafca8bd0e8e024b5599af45e74'],
            ('C', 'rachel@example.com', 'rachel@example.org', 0))
        db = self.load('2.1.39/lists/rich/pending.pck')
        op, member, msg = db['bcc53f1a3cee200e7556baec6313add3b71de821']
        self.assertEqual((op, member), ('P', 'grace@example.com'))
        self.assertEqual(type(msg).__name__, 'Message')
        self.assertEqual(msg.as_stored_bytes(),
                         py2msg('2.1.39-pending-rich.txt'))
        self.assertTypedEqual(db['3bb45210dd590417c13aa0e6c8710fff5a306e55'],
                              ('E', 'rich', 'grace@example.com'))
        self.assertTypedEqual(db['d41bcae8bae2282fcbbb2f7203f8f2f40cdd329f'],
                              ('H', 2))

    def test_site_wide_database_of_213(self):
        db = self.load('2.1.3/data/pending.pck')
        self.assertEqual(db['version'], 1)
        self.assertTypedEqual(db['e8420011c4dcc9e2a765ef68b40da40884d9ec00'],
                              ('E', 'rich', 'ivan@example.com'))

    def test_strings_of_both_python2_types(self):
        # A fullname is unicode from the web and a byte string from an
        # email command; the other strings are byte strings, 8-bit bytes
        # kept as surrogate escapes.
        raw = raw_pending({
            C1: (b'S', raw_userdesc(address=b'j@example.com',
                                    fullname='J\xf6rg', password=b'p\xe4ss',
                                    digest=True, language=b'de')),
            C2: (b'S', raw_userdesc(address=b'k@example.com',
                                    fullname=b'K\xe4the', digest=None)),
            C3: (b'H', 1, 'text', None, 2.5),
        })
        db = Storage.loads_pending(Storage.dumps_pickle(raw, 0))
        self.assertEqual(pending_typed(db[C1][1]), pending_typed(userdesc(
            address='j@example.com', fullname='J\xf6rg',
            password='p\udce4ss', digest=True, language='de')))
        self.assertEqual(pending_typed(db[C2][1]), pending_typed(userdesc(
            address='k@example.com', fullname='K\udce4the', digest=None)))
        self.assertTypedEqual(db[C3], ('H', 1, 'text', None, 2.5))

    def test_message_of_a_probe_read_from_either_form(self):
        for form in (PROBE, raw_message(
                '2.1.39/lists/rich/pending.pck'
                '#bcc53f1a3cee200e7556baec6313add3b71de821')):
            raw = raw_pending({C1: (b'P', b'grace@example.com', form)})
            db = Storage.loads_pending(Storage.dumps_pickle(raw, 0))
            self.assertEqual(db[C1][2].as_stored_bytes(),
                             Storage.message_from_raw(form).as_stored_bytes())

    def test_mailman_20_pending_subscriptions(self):
        with open(os.path.join(OLDFMT, 'pending_subscriptions.db'),
                  'rb') as fp:
            db = Storage.load_pending_subscriptions(fp)
        self.assertTypedEqual(db, {
            123456: ('victor@example.com', 'victorpw', 0, 1012345600),
            234567: ('alice@example.com', 'alicepw', 1, 1012345660),
            'lastculltime': 1012345000,
        })


class PendingCorruptTest(StorageTestCase):
    """What Python 2's Mailman never stores in a pending database raises
    CorruptDataError."""

    def assertCorrupt(self, raw):
        data = Storage.dumps_pickle(raw, 0)
        with self.assertRaises(Storage.CorruptDataError):
            Storage.loads_pending(data)

    def test_not_a_pickle(self):
        for data in (b'', b'garbage', fixture(CORRUPT)[:50]):
            with self.assertRaises(Storage.CorruptDataError):
                Storage.loads_pending(data)

    def test_values_python2_never_stored(self):
        ud = raw_userdesc(address=b'a@example.com')
        bounce = Storage.Instance('Mailman.Bouncer', '_BounceInfo', {})
        for raw in (
                [],
                {1: (b'H', 1)},
                {b'k': [b'H', 1]},
                {b'k': (b'H', [1])},
                {b'k': (b'H', {})},
                {b'k': (b'H', bounce)},
                {b'k': (b'S', raw_userdesc(address=b'a', shoesize=42))},
                {b'k': (b'S', raw_userdesc(address=[b'a']))},
                {b'k': (b'S', raw_userdesc(digest=b'1'))},
                {b'k': (b'P', b'a@example.com', 5)},
                {b'k': (b'P', b'a@example.com', ud)},
                {b'evictions': []},
                {b'evictions': {b'k': b'soon'}},
                {b'evictions': {7: 1.0}},
                {b'version': b'2'}):
            with self.subTest(raw=raw):
                self.assertCorrupt(raw)

    def test_messages_do_not_name_the_cookie(self):
        # Cookies confirm requests: they must not reach the logs.
        c = C1.encode('ascii')
        for raw, where in (
                ({c: [b'U', b'x']}, 'not a tuple'),
                ({c: (b'U', [b'x'])}, 'pending record U[1]'),
                ({c: (b'S', raw_userdesc(shoesize=1))}, 'S[1]'),
                ({c: (b'S', raw_userdesc(address=[b'a']))},
                 'S[1].address'),
                ({c: (b'H', 1), b'evictions': {c: b'soon'}}, 'soon'),
                ({c: (b'H', 1), C1: (b'H', 2)}, 'same text')):
            with self.subTest(where=where):
                data = Storage.dumps_pickle(raw, 0) if C1 not in raw else (
                    b"(dp0\nS'" + c + b"'\np1\n(S'H'\np2\nI1\ntp3\n"
                    b"sV" + c + b"\np4\n(S'H'\np5\nI2\ntp6\ns.")
                with self.assertRaises(Storage.CorruptDataError) as cm:
                    Storage.loads_pending(data)
                self.assertIn(where, str(cm.exception))
                self.assertNotIn(C1, str(cm.exception))
        for db in ({'evictions': {C1: 'soon'}},
                   {'evictions': {C1[:-1] + '\xe9': 1.0}},
                   {C1[:-1] + '\xe9': ('H', 1)}):
            with self.subTest(db=db):
                with self.assertRaises((TypeError, ValueError)) as cm:
                    Storage.dumps_pending(db)
                self.assertNotIn(C1[:-1], str(cm.exception))

    def test_user_description_without_attributes(self):
        # ('S', UserDesc) whose state is the list [1]
        data = (b"(dp0\nS'k'\np1\n(S'S'\np2\n(iMailman.UserDesc\n"
                b"UserDesc\np3\n(lp4\nI1\nabtp5\ns.")
        self.assertIs(type(Storage.loads_pickle(data)[b'k'][1].state), list)
        with self.assertRaises(Storage.CorruptDataError):
            Storage.loads_pending(data)

    def test_mailman_20_file_python2_never_stored(self):
        for raw in ([], {1: [b'a', b'b', 0, 1]}, {1: (b'a', [b'b'], 0, 1)},
                    {b'other': 1}, {1.5: (b'a', b'b', 0, 1)}):
            with self.subTest(raw=raw):
                with self.assertRaises(Storage.CorruptDataError):
                    Storage.load_pending_subscriptions(
                        io.BytesIO(Storage.dumps_marshal(raw)))


class PendingDumpTest(StorageTestCase):
    """dump_pending() writes what 2.1.39 stores, at protocol 0."""

    def test_rewrite_keeps_the_records_as_they_were_read(self):
        for label, data in pending_fixtures():
            with self.subTest(label):
                forms = Storage.PendingForms()
                db = Storage.loads_pending(data, forms)
                out = io.BytesIO()
                Storage.dump_pending(db, out, forms)
                self.assertEqual(protocol_of(out.getvalue()), 0)
                self.assertTypedEqual(Storage.loads_pickle(out.getvalue()),
                                      Storage.loads_pickle(data))

    def test_save_and_reload(self):
        for label, data in pending_fixtures():
            with self.subTest(label):
                db = Storage.loads_pending(data)
                out = Storage.dumps_pending(db)
                self.assertEqual(protocol_of(out), 0)
                self.assertEqual(pending_typed(Storage.loads_pending(out)),
                                 pending_typed(db))
                # Written by the rules: a fullname as unicode, the message
                # of a probe as its text.
                raw = Storage.loads_pickle(out)
                for key, rec in raw.items():
                    if type(rec) is not tuple:
                        continue
                    if rec and rec[0] == b'S':
                        self.assertIs(type(rec[1].state['fullname']), str)
                    if rec and rec[0] == b'P':
                        self.assertIs(type(rec[2]), bytes)

    def test_records_written_as_python2_stores_them(self):
        records, raw = port_records()
        out = Storage.dumps_pending(pending_db(records))
        self.assertTypedEqual(Storage.loads_pickle(out), raw_pending(raw))
        self.assertEqual(pending_typed(Storage.loads_pending(out)),
                         pending_typed(pending_db(records)))

    def test_a_changed_record_is_written_by_the_rules(self):
        data = fixture('oldfmt/pending.pck')
        alice = '63281777d895fb2afb06a66f789a8f64dee36786'
        victor = '82b9419422d8dbe5081472c16d8c430a746a1f16'
        forms = Storage.PendingForms()
        db = Storage.loads_pending(data, forms)
        db[alice] = ('S', userdesc(**vars(db[alice][1])))
        raw = Storage.loads_pickle(Storage.dumps_pending(db, forms))
        self.assertTypedEqual(raw[alice.encode()][1].state['fullname'],
                              'Alice Old')
        self.assertTypedEqual(raw[victor.encode()][1].state['fullname'],
                              b'Victor Old')

    def test_fullnames(self):
        for fullname, stored in (
                ('Jörg', 'Jörg'),
                ('', ''),
                # bytes that did not decode: the byte string they were
                ('K\udce4the', b'K\xe4the'),
                # lone surrogates of a unicode (Utils.canonstr('&#55357;'))
                ('x\ud83dy', 'x\ud83dy')):
            with self.subTest(fullname=fullname):
                db = pending_db({C1: ('S', userdesc(fullname=fullname))})
                raw = Storage.loads_pickle(Storage.dumps_pending(db))
                self.assertTypedEqual(raw[C1.encode()][1].state['fullname'],
                                      stored)
                self.assertTypedEqual(
                    Storage.loads_pending(
                        Storage.dumps_pending(db))[C1][1].fullname,
                    fullname)

    def assertRefused(self, exc, db, *words):
        out = io.BytesIO()
        with self.assertRaises(exc) as cm:
            Storage.dump_pending(db, out)
        for word in words:
            self.assertIn(word, str(cm.exception))
        self.assertEqual(out.getvalue(), b'')
        return str(cm.exception)

    def test_strings_python2_could_not_store(self):
        # A password typed by a user must be made the bytes Python 2
        # would have stored before it is pended; the message does not
        # show it.
        msg = self.assertRefused(
            ValueError, pending_db({C1: ('S', userdesc(
                address='a@example.com', password='p\xe4ssword'))}),
            'password', 'S[1]')
        self.assertNotIn('ssword', msg.replace('password', ''))
        self.assertRefused(ValueError, pending_db({C1: ('U', 'j\xf6rg@x')}),
                           'U[1]')
        self.assertRefused(ValueError, pending_db({C1: ('S', userdesc(
            address='j\xf6rg@example.com'))}), 'address')
        self.assertRefused(ValueError, pending_db({C1: ('S', userdesc(
            fullname='J\xf6rg \udce4'))}), 'fullname')
        self.assertRefused(ValueError, pending_db({'k\xe9': ('H', 1)}))

    def test_types_python2_never_stored(self):
        for db in (
                pending_db({C1: ['H', 1]}),
                pending_db({C1: ('H', b'bytes')}),
                pending_db({C1: ('H', [1])}),
                pending_db({C1: ('H', {1})}),
                pending_db({C1: ('S', userdesc(address=b'a@example.com'))}),
                pending_db({C1: ('S', userdesc(fullname=b'J\xf6rg'))}),
                pending_db({C1: ('S', userdesc(digest='1'))}),
                pending_db({C1: ('S', userdesc(shoesize=42))}),
                pending_db({C1: ('P', 'a@example.com', PROBE)}),
                pending_db({C1: ('P', 'a@example.com', 'text')}),
                pending_db({C1: ('H', Storage.Instance(
                    'Mailman.UserDesc', 'UserDesc', {}))}),
                {1: ('H', 1)},
                {'evictions': {C1: '1.0'}},
                {'evictions': [C1]},
                {'version': '2'},
                [('H', 1)]):
            with self.subTest(db=db):
                self.assertRefused(TypeError, db)


@unittest.skipUnless(os.path.exists(PYTHON2), 'no %s' % PYTHON2)
class PendingPython2Test(UnitTestCase):
    """Python 2.7 loads the port's rewrite of every pending database of
    the fixtures as it loads the original, and the records the port
    pends as the values that Mailman 2.1.39 stores for them (the message
    of a probe as its text), under cPickle and pickle."""

    @classmethod
    def setUpClass(cls):
        UnitTestCase.setUpClass()
        StorageTestCase.setUpClass()
        cls.dir = tempfile.mkdtemp()
        try:
            cls.prepare()
        except BaseException:
            shutil.rmtree(cls.dir)
            raise

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir)

    @classmethod
    def prepare(cls):
        pairs = []
        for i, (label, data) in enumerate(pending_fixtures()):
            orig = os.path.join(cls.dir, 'orig%d' % i)
            new = os.path.join(cls.dir, 'new%d' % i)
            with open(orig, 'wb') as fp:
                fp.write(data)
            forms = Storage.PendingForms()
            db = Storage.loads_pending(data, forms)
            with open(new, 'wb') as fp:
                Storage.dump_pending(db, fp, forms)
            pairs.append((label, orig, new))
        cls.npairs = len(pairs)
        records, raw = port_records()
        written = os.path.join(cls.dir, 'written')
        with open(written, 'wb') as fp:
            Storage.dump_pending(pending_db(records), fp)
        made, expected = cls.make_database()
        job = {
            'whitelist': sorted(Storage.WHITELIST),
            'pairs': pairs,
            'cases': [('written', py2_source(raw_pending(raw)), 'pickle',
                       written),
                      ('list', py2_source(expected), 'pickle', made)],
        }
        jobfile = os.path.join(cls.dir, 'job.json')
        with open(jobfile, 'w') as fp:
            json.dump(job, fp)
        helper = os.path.join(cls.dir, 'helper.py')
        with open(helper, 'w') as fp:
            fp.write(PY2_HELPER)
        environ = dict(os.environ)
        environ.pop('PYTHONPATH', None)
        proc = subprocess.run([PYTHON2, '-E', '-s', helper, 'compare',
                               jobfile, cls.dir], stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=environ,
                              cwd=cls.dir, timeout=600)
        if proc.returncode:
            raise AssertionError('python2 failed:\n%s'
                                 % proc.stderr.decode())
        cls.result = json.loads(proc.stdout.decode())

    @classmethod
    def make_database(cls):
        """Pend a record of every kind on a list, as the port's code
        does; return a copy of its pending.pck and the raw value that
        2.1.39 stores for the same actions."""
        from Mailman import MailList, Pending
        from Mailman.UserDesc import UserDesc
        env.reset_var()
        mlist = MailList.MailList()
        mlist.Create('pend', 'owner@example.com', 'pw')
        mlist.Save()
        mlist.Unlock()
        mlist = MailList.MailList('pend')
        try:
            invited = UserDesc('bob@example.com', '', 'bobpw', 0, 'en')
            # what MailList.InviteNewMember() adds
            invited.invitation = 'pend'
            pends = [
                ((Pending.SUBSCRIPTION,
                  UserDesc('anna@example.com', ANNA, 'secret', 1, 'de')),
                 (b'S', raw_userdesc(address=b'anna@example.com',
                                     fullname=ANNA, password=b'secret',
                                     digest=1, language=b'de'))),
                ((Pending.SUBSCRIPTION, invited),
                 (b'S', raw_userdesc(address=b'bob@example.com',
                                     fullname='', password=b'bobpw',
                                     digest=0, language=b'en',
                                     invitation=b'pend'))),
                ((Pending.UNSUBSCRIPTION, 'carol@example.com'),
                 (b'U', b'carol@example.com')),
                ((Pending.CHANGE_OF_ADDRESS, 'dave@example.com',
                  'dave@example.org', 1),
                 (b'C', b'dave@example.com', b'dave@example.org', 1)),
                ((Pending.HELD_MESSAGE, 7), (b'H', 7)),
                ((Pending.RE_ENABLE, 'pend', 'grace@example.com'),
                 (b'E', b'pend', b'grace@example.com')),
                ((Pending.PROBE_BOUNCE, 'grace@example.com',
                  Storage.message_from_raw(PROBE)),
                 (b'P', b'grace@example.com', PROBE)),
            ]
            expected = {}
            for args, raw in pends:
                expected[mlist.pend_new(*args).encode('ascii')] = raw
            path = os.path.join(cls.dir, 'made')
            shutil.copy(os.path.join(mlist.fullpath(), 'pending.pck'), path)
        finally:
            mlist.Unlock()
        with open(path, 'rb') as fp:
            evictions = Storage.load_pickle(fp)[b'evictions']
        assert set(evictions) == set(expected), evictions
        expected[b'evictions'] = evictions
        expected[b'version'] = 2
        return path, expected

    def test_rewritten_fixtures_load_equal(self):
        results = self.result['pairs']
        self.assertEqual(self.npairs, 23)
        self.assertEqual(len(results), 2 * self.npairs)
        self.assertEqual([r for r in results if r[2] != 'same'], [])

    def test_pended_records_load_as_python2_values(self):
        self.assertEqual(self.result['cases'],
                         [[label, mod, 'same'] for label in ('written', 'list')
                          for mod in ('cPickle', 'pickle')])


# =====================================================================
# Queue files: queue entries and bounce events

def queue_fixtures():
    """[(label, data)] of every file in the queues of the fixtures, the
    text .msg files of 2.0 and 2.1.3 included."""
    out = []
    for dirpath, dirnames, filenames in os.walk(OLDFMT):
        dirnames.sort()
        for fn in sorted(filenames):
            path = os.path.join(dirpath, fn)
            rel = os.path.relpath(path, OLDFMT)
            if rel.startswith('qfiles-'):
                with open(path, 'rb') as fp:
                    out.append(('oldfmt/' + rel, fp.read()))
    for fn in sorted(os.listdir(UPGRADE)):
        if not fn.endswith('.tar.gz'):
            continue
        release = fn[:-len('.tar.gz')]
        with tarfile.open(os.path.join(UPGRADE, fn), 'r:gz') as tar:
            for member in tar.getmembers():
                if member.isfile() and member.name.startswith('qfiles/'):
                    out.append((release + '/' + member.name,
                                tar.extractfile(member).read()))
    return out


def queue_fixture(label):
    for name, data in queue_fixtures():
        if name == label:
            return data
    raise KeyError(label)


# The metadata of every queue entry of the fixtures as 2.1.39 finds it
# under Python 2.7 (cPickle.load() of the second pickle of a .pck or
# .bak file, marshal.load() of a .db file), as text.
QUEUE_METADATA = {
    '2.1.14/qfiles/in/1795539662.92458+'
    'aea4df5a7164bec4715a91d489ec64b7bef027f8.pck':
        {'_parsemsg': True, 'listname': 'russian',
         'received_time': 1795539662.92458, 'tolist': 1, 'version': 3},
    '2.1.14/qfiles/shunt/1795539662.860945+'
    '2733da11839ab952c27889c76e5cd8d8e6945665.pck':
        {'_parsemsg': False, 'listname': 'plain',
         'received_time': 1795539662.860945, 'tolist': 1, 'version': 3,
         'whichq': '/usr/src/tmp/t3/w2.1.14/inst-2.1.14/qfiles/in'},
    '2.1.20/qfiles/in/1795539677.187267+'
    'b03027748e969c5f8907dd5f579c77baa42b74af.pck':
        {'_parsemsg': True, 'listname': 'russian',
         'received_time': 1795539677.187267, 'tolist': 1, 'version': 3},
    '2.1.20/qfiles/shunt/1795539677.107585+'
    'cf9162cdbc4edb7a2294c7ab943fa91454304060.pck':
        {'_parsemsg': False, 'listname': 'plain',
         'received_time': 1795539677.107585, 'tolist': 1, 'version': 3,
         'whichq': '/usr/src/tmp/t3/w2.1.20/inst-2.1.20/qfiles/in'},
    '2.1.29/qfiles/in/1795539677.752969+'
    'f14c50f3e9e1d9758aeaad4460a3433fc5294e3f.pck':
        {'_parsemsg': True, 'listname': 'russian',
         'received_time': 1795539677.752969, 'tolist': 1, 'version': 3},
    '2.1.29/qfiles/shunt/1795539677.668343+'
    '16c014cc03a6a5955ac34bbd0f14480f977acb2a.pck':
        {'_parsemsg': False, 'listname': 'plain',
         'received_time': 1795539677.668343, 'tolist': 1, 'version': 3,
         'whichq': '/usr/src/tmp/t3/w2.1.29/inst-2.1.29/qfiles/in'},
    # 2.1.3 kept the metadata in a marshalled .db file next to the
    # message, the received time as its repr().
    '2.1.3/qfiles/in/1795539663.073048+'
    '11d8a33d1c4074b74aa7e21c61f52edea7ecbabf.db':
        {'listname': 'russian', 'received_time': '1795539663.073048',
         'tolist': 1, 'version': 3},
    '2.1.3/qfiles/shunt/1795539663.024691+'
    'da74b9981e929eacc9fac1bc084a1adc71ea04e3.db':
        {'listname': 'plain', 'received_time': '1795539663.024691',
         'tolist': 1, 'version': 3,
         'whichq': '/usr/src/tmp/t3/w2.1.3/inst-2.1.3/qfiles/in'},
    '2.1.33/qfiles/in/1795539677.787861+'
    'eb7f03391307bd027df629c65111ba7e4ff59cb8.pck':
        {'_parsemsg': True, 'listname': 'russian',
         'received_time': 1795539677.787861, 'tolist': 1, 'version': 3},
    '2.1.33/qfiles/shunt/1795539677.7026+'
    'e4c69382c60fd65230f247b807c48160472c89f4.pck':
        {'_parsemsg': False, 'listname': 'plain',
         'received_time': 1795539677.7026, 'tolist': 1, 'version': 3,
         'whichq': '/usr/src/tmp/t3/w2.1.33/inst-2.1.33/qfiles/in'},
    '2.1.39/qfiles/in/1795539677.782488+'
    '5683d050dc9856d39a66019fa0dc167175eea5ac.pck':
        {'_parsemsg': True, 'listname': 'russian',
         'received_time': 1795539677.782488, 'tolist': 1, 'version': 3},
    '2.1.39/qfiles/shunt/1795539677.696217+'
    '118875999bd8ab895c478462a0a3a5986acfa3f1.pck':
        {'_parsemsg': False, 'listname': 'plain',
         'received_time': 1795539677.696217, 'tolist': 1, 'version': 3,
         'whichq': '/usr/src/tmp/t3/w2.1.39/inst-2.1.39/qfiles/in'},
    '2.1.5/qfiles/in/1795539663.572685+'
    'de7b6fa0d60be83822376c4d97b881980b9834b6.pck':
        {'_parsemsg': True, 'listname': 'russian',
         'received_time': 1795539663.572685, 'tolist': 1, 'version': 3},
    '2.1.5/qfiles/shunt/1795539663.523875+'
    '4e90bc82963c44678698653533224cad99ac3b4a.pck':
        {'_parsemsg': False, 'listname': 'plain',
         'received_time': 1795539663.523875, 'tolist': 1, 'version': 3,
         'whichq': '/usr/src/tmp/t3/w2.1.5/inst-2.1.5/qfiles/in'},
    '2.1.9/qfiles/in/1795539663.719502+'
    '14f3cab099974c3f60a36b2c64c78520d843f264.pck':
        {'_parsemsg': True, 'listname': 'russian',
         'received_time': 1795539663.719502, 'tolist': 1, 'version': 3},
    '2.1.9/qfiles/shunt/1795539663.661583+'
    '42aab055a310cb08cece51073c970ed050b810f1.pck':
        {'_parsemsg': False, 'listname': 'plain',
         'received_time': 1795539663.661583, 'tolist': 1, 'version': 3,
         'whichq': '/usr/src/tmp/t3/w2.1.9/inst-2.1.9/qfiles/in'},
    'oldfmt/qfiles-2.0/48150b250e678ea7fffb9a53287d8aed95541744.db':
        {'filebase': '48150b250e678ea7fffb9a53287d8aed95541744',
         'listname': 'oldlist', 'tolist': 1, 'version': 2},
    'oldfmt/qfiles-2.0/5b455ed1e5201291dd25d0ac92f5a6eeb040945e.db':
        {'approved': 1,
         'filebase': '5b455ed1e5201291dd25d0ac92f5a6eeb040945e',
         'listname': 'oldlist',
         'rejection-notice':
             'Non-members are not allowed to post messages to this list.',
         'tolist': 1, 'version': 2},
    'oldfmt/qfiles-2.0/7870203e400325db87a5d83f4c04f578d9e59351.db':
        {'deliver_until': 1012471200.0,
         'filebase': '7870203e400325db87a5d83f4c04f578d9e59351',
         'last_recip_count': 1, 'listname': 'oldlist',
         'original_sender': 'alice@example.com',
         'pipeline': ['SMTPDirect', 'AfterDelivery', 'Acknowledge'],
         'recips': ['bob@example.com'], 'tolist': 1, 'version': 2},
    'oldfmt/qfiles-2.1/out/1075000000.25+'
    'd94c8027d9c2606f2383b6e15b5abf37aaca0b8d.db':
        {'listname': 'oldlist', 'original_sender': 'alice@example.com',
         'origsubj': 'Queued by Mailman 2.1.4',
         'received_time': '1075000000.25',
         'recips': ['alice@example.com', 'bob@example.com'], 'tolist': 1,
         'version': 3},
    'oldfmt/qfiles-2.1/out/1170000000.5+'
    '079fa55b870cad637d01d1580d4837ffc29c9bab.bak':
        {'_parsemsg': True, 'listname': 'oldlist',
         'received_time': 1170000000.5, 'tolist': 1, 'version': 3},
    'oldfmt/qfiles-2.1/virgin/1075000100.25+'
    '362865f04b8b6f833a3e0252d32548571a87bb25.db':
        {'listname': 'oldlist', 'nodecorate': 1,
         'received_time': '1075000100.25', 'recips': ['bob@example.com'],
         'reduced_list_headers': 1, 'version': 3},
}


def queue_message_reference(label):
    """The text of the message of a queue entry of the fixtures as
    Python 2's Mailman writes it, from py2msg/MANIFEST.txt."""
    for name, srcs in py2msg_manifest():
        if label in srcs:
            return py2msg(name + '.txt')
    raise KeyError(label)


class QueueFixturesTest(StorageTestCase):
    """Every queue file of the fixtures reads as the message and the
    metadata that 2.1.39 finds in it."""

    def test_entries(self):
        entries = 0
        for label, data in queue_fixtures():
            if not label.endswith(('.pck', '.bak')):
                continue
            with self.subTest(label):
                fp = io.BytesIO(data)
                metalabel = label[:-4] + '.db'
                if metalabel in QUEUE_METADATA:
                    # Up to 2.1.4 the .pck file holds the message only:
                    # 2.1.39 fails on it, and bin/update converts it.
                    self.assertRaises(Storage.CorruptDataError,
                                      Storage.load_queue_entry, fp)
                    msg = Storage.message_from_raw(
                        Storage.load_pickle(io.BytesIO(data)))
                    meta = Storage.queue_metadata_from_raw(
                        Storage.load_marshal(io.BytesIO(
                            queue_fixture(metalabel))))
                    metadata = QUEUE_METADATA[metalabel]
                else:
                    msg, meta = Storage.load_queue_entry(fp)
                    metadata = QUEUE_METADATA[label]
                    entries += 1
                self.assertEqual(msg.as_stored_bytes(),
                                 queue_message_reference(label))
                self.assertTypedEqual(meta, metadata)
        self.assertEqual(entries, 15)

    def test_text_files(self):
        # The .msg files of 2.0 and 2.1.3 hold the text of the message,
        # which reads back as Python 2.7's Mailman writes it: as it is,
        # but for the continuation lines of the headers, which start
        # with a space.
        found = 0
        for label, data in queue_fixtures():
            if label.endswith('.msg'):
                with self.subTest(label):
                    from Mailman import Message
                    msg = Message.message_from_bytes(data)
                    headers, sep, body = data.partition(b'\n\n')
                    self.assertEqual(msg.as_stored_bytes(),
                                     headers.replace(b'\n\t', b'\n ') +
                                     sep + body)
                    meta = Storage.queue_metadata_from_raw(
                        Storage.loads_marshal(
                            queue_fixture(label[:-4] + '.db')))
                    self.assertTypedEqual(
                        meta, QUEUE_METADATA[label[:-4] + '.db'])
                    found += 1
        self.assertEqual(found, 4)

    def test_every_entry_has_its_metadata(self):
        labels = {label for label, data in queue_fixtures()
                  if label.endswith(('.pck', '.bak', '.db'))}
        self.assertEqual(labels - set(QUEUE_METADATA),
                         {label for label in labels
                          if label[:-4] + '.db' in QUEUE_METADATA
                          and label.endswith('.pck')})


class QueueMetadataTest(StorageTestCase):
    """Metadata are written as the plain values 2.1.39 stores and read
    back as text."""

    def header(self, *args, **kws):
        from email.header import Header
        return Header(*args, **kws)

    def test_values_as_2139_stores_them(self):
        data = {
            'listname': 'u', 'received_time': 1234.5, 'version': 3,
            'tolist': 1, 'approved': True, 'isdigest': False,
            'deliver_until': None,
            'recips': ['a@example.com', 'b\udce9@example.com'],
            'undelivered': [['a@example.com'], ['b@example.com']],
            'add-dup-header': {'a@example.com': True},
            'rejection_notice': 'Gr\udcfc\udcdfe',
            'realname': 'Grüße',
            'pipeline': ['CookHeaders', 'ToOutgoing'],
            'big': 2 ** 70,
        }
        raw = Storage.queue_metadata_to_raw(data)
        self.assertTypedEqual(raw, {
            b'listname': b'u', b'received_time': 1234.5, b'version': 3,
            b'tolist': 1, b'approved': True, b'isdigest': False,
            b'deliver_until': None,
            b'recips': [b'a@example.com', b'b\xe9@example.com'],
            b'undelivered': [[b'a@example.com'], [b'b@example.com']],
            b'add-dup-header': {b'a@example.com': True},
            b'rejection_notice': b'Gr\xfc\xdfe',
            # Text that is not raw bytes: a unicode.
            b'realname': 'Grüße',
            b'pipeline': [b'CookHeaders', b'ToOutgoing'],
            b'big': 2 ** 70,
        })
        self.assertTypedEqual(Storage.queue_metadata_from_raw(raw), data)
        for protocol in (0, 1):
            pk = Storage.dumps_queue_metadata(data, protocol)
            self.assertEqual(protocol_of(pk), protocol)
            self.assertTypedEqual(Storage.loads_pickle(pk), raw)

    def test_header_values_are_stored_encoded(self):
        subject = self.header('[Rich] Gr\xfc\xdfe', 'iso-8859-1',
                              header_name='Subject')
        ascii = self.header('[u] Hello', header_name='Subject')
        frm = self.header('Ann via u', 'iso-8859-1')
        data = {'origsubj': subject, 'stripped_subject': ascii,
                'add_header': {'From': frm, 'Reply-To': 'u@example.com'}}
        raw = Storage.queue_metadata_to_raw(data)
        self.assertTypedEqual(raw, {
            b'origsubj': subject.encode().encode('ascii'),
            b'stripped_subject': b'[u] Hello',
            b'add_header': {b'From': frm.encode().encode('ascii'),
                            b'Reply-To': b'u@example.com'}})
        self.assertEqual(raw[b'origsubj'],
                         b'=?iso-8859-1?q?=5BRich=5D_Gr=FC=DFe?=')
        # Read back as text.
        self.assertTypedEqual(Storage.queue_metadata_from_raw(raw), {
            'origsubj': '=?iso-8859-1?q?=5BRich=5D_Gr=FC=DFe?=',
            'stripped_subject': '[u] Hello',
            'add_header': {'From': frm.encode(),
                           'Reply-To': 'u@example.com'}})

    def test_python2_headers_are_read_as_their_text(self):
        # Python 2 pickled the Header objects in the metadata; they read
        # as the text str() gave of them in Python 2.
        chunks = [(b'[Rich] ', charset_instance(b'us-ascii',
                                                header_encoding=None,
                                                body_encoding=None)),
                  (b'Gr\xfc\xdfe', charset_instance())]
        raw = {b'origsubj': header_instance(chunks),
               b'add_header': {b'Cc': header_instance(
                   [(b'x@example.com', charset_instance(
                       b'us-ascii', header_encoding=None,
                       body_encoding=None))])},
               b'listname': 'u'}
        self.assertTypedEqual(Storage.queue_metadata_from_raw(raw), {
            'origsubj': '[Rich] =?iso-8859-1?q?Gr=FC=DFe?=',
            'add_header': {'Cc': 'x@example.com'},
            'listname': 'u'})

    def test_values_that_are_not_stored(self):
        for value in ({1, 2}, b'x'.decode, bytearray(b'x'),
                      Storage.Instance('email.message', 'Message', {})):
            with self.subTest(value=value):
                self.assertRaises(TypeError, Storage.queue_metadata_to_raw,
                                  {'key': value})
        loop = []
        loop.append(loop)
        self.assertRaises(ValueError, Storage.queue_metadata_to_raw,
                          {'key': loop})

    def test_text_that_mixes_raw_bytes_with_other_characters(self):
        # Only the port builds such text; it is written as a Python 2
        # str: the raw bytes as they are, the other characters in the
        # charset, or in UTF-8 where it cannot hold them.
        value = 'Gr\udcfc\xdfe \u20ac \u5c71 \ud800'
        latin1 = b'Gr\xfc\xdfe \xe2\x82\xac \xe5\xb1\xb1 \xed\xa0\x80'
        utf8 = b'Gr\xfc\xc3\x9fe \xe2\x82\xac \xe5\xb1\xb1 \xed\xa0\x80'
        for charset, want in (('iso-8859-1', latin1), (None, utf8),
                              ('x-no-such-charset', utf8),
                              ('iso-8859-15',
                               b'Gr\xfc\xdfe \xa4 \xe5\xb1\xb1 '
                               b'\xed\xa0\x80')):
            with self.subTest(charset=charset):
                raw = Storage.queue_metadata_to_raw(
                    {'k': value, 'l': [value]}, charset)
                self.assertTypedEqual(raw, {b'k': want, b'l': [want]})
        # The charset can be found when it is needed, once.
        calls = []

        def find():
            calls.append(1)
            return 'iso-8859-1'
        raw = Storage.queue_metadata_to_raw({'a': value, 'b': 'plain',
                                             'c': value}, find)
        self.assertEqual((raw[b'a'], raw[b'c'], calls), (latin1, latin1,
                                                         [1]))
        self.assertEqual(calls, [1])
        Storage.queue_metadata_to_raw({'b': 'plain'}, find)
        self.assertEqual(calls, [1])

        def broken():
            raise LookupError('no list')
        self.assertEqual(Storage.queue_metadata_to_raw(
            {'k': value}, broken), {b'k': utf8})
        # The text of a message queued as text is UTF-8 with its raw
        # bytes, as the mail scripts decode their input.
        self.assertEqual(Storage.loads_pickle(Storage.dumps_queue_message(
            'Subject: ' + value + '\n\n')), b'Subject: ' + utf8 + b'\n\n')

    def test_shared_values_stay_shared(self):
        shared = ['a@example.com']
        value = [shared] * 3
        raw = Storage.queue_metadata_to_raw({'k': value})
        self.assertIs(raw[b'k'][0], raw[b'k'][2])
        back = Storage.queue_metadata_from_raw(raw)
        self.assertIs(back['k'][0], back['k'][1])
        # Deeply shared data read from a file costs no more than its size.
        deep = []
        for i in range(60):
            deep = [deep, deep]
        back = Storage.queue_metadata_from_raw({b'k': deep})
        self.assertEqual(len(back['k']), 2)

    def test_what_is_not_metadata(self):
        for raw in ([], b'x', None,
                    {b'k': Storage.Instance('email.message', 'Message',
                                            {})},
                    {b'k': {1, 2}}):
            with self.subTest(raw=raw):
                self.assertRaises(Storage.CorruptDataError,
                                  Storage.queue_metadata_from_raw, raw)
        deep = []
        for i in range(500):
            deep = [deep]
        self.assertRaises(Storage.CorruptDataError,
                          Storage.queue_metadata_from_raw, {b'k': deep})


class QueueSharedStringsTest(StorageTestCase):
    """A string queue metadata refers to many times (a pickle writes it
    once and refers to it again) is converted once, so that reading and
    writing take memory in proportion to the file."""

    BIG = b'B' * 10000

    def test_queue_metadata(self):
        data = Storage.queue_metadata_from_raw({b'x': [self.BIG] * 100,
                                                b'y': self.BIG})
        values = data['x'] + [data['y']]
        self.assertEqual(values[0], 'B' * 10000)
        self.assertTrue(all(v is values[0] for v in values),
                        'the string is copied')
        self.assertLess(len(Storage.dumps_queue_metadata(data)),
                        2 * len(self.BIG))


class QueueEntryTest(StorageTestCase):
    """A queue entry: the text of the message and the metadata, two
    pickles at protocol 0."""

    TEXT = (b'From probe@example.org  Wed Nov 25 12:00:00 2026\n'
            b'From: a@example.com\nSubject: Gr\xfc\xdfe\n\n'
            b'From the body\n8-bit \xe9\n')

    def message(self, text=TEXT):
        from Mailman import Message
        return Message.message_from_bytes(text)

    def test_text_form(self):
        msg = self.message()
        pk = Storage.dumps_queue_message(msg)
        # A Python 2 str at protocol 0: S'...'
        self.assertTrue(pk.startswith(b"S'From probe@example.org "), pk)
        self.assertEqual(protocol_of(pk), 0)
        self.assertEqual(Storage.loads_pickle(pk), self.TEXT)
        # Text given as such (queued with _plaintext) is stored as it is.
        self.assertEqual(
            Storage.loads_pickle(Storage.dumps_queue_message(
                self.TEXT.decode('ascii', 'surrogateescape'))), self.TEXT)
        self.assertEqual(Storage.loads_pickle(
            Storage.dumps_queue_message(self.TEXT)), self.TEXT)

    def test_round_trip(self):
        data = {'listname': 'u', '_parsemsg': True, 'tolist': 1,
                'recips': ['b\udce9@example.com']}
        fp = io.BytesIO(Storage.dumps_queue_message(self.message()) +
                        Storage.dumps_queue_metadata(data))
        msg, back = Storage.load_queue_entry(fp)
        self.assertEqual(msg.as_stored_bytes(), self.TEXT)
        self.assertTypedEqual(back, data)
        self.assertEqual(fp.tell(), len(fp.getvalue()))

    def test_a_python3_str_is_text(self):
        # pickle.dumps(str(msg), 0) of Python 3 stores a unicode.
        import pickle
        text = self.TEXT.decode('ascii', 'surrogateescape')
        fp = io.BytesIO(pickle.dumps(text, 0) + Storage.dumps_queue_metadata(
            {'_parsemsg': True}))
        msg, data = Storage.load_queue_entry(fp)
        self.assertEqual(msg.as_stored_bytes(), self.TEXT)

    def test_unreadable_entries(self):
        good = Storage.dumps_queue_message(self.message())
        meta = Storage.dumps_queue_metadata({'_parsemsg': True})
        for data in (b'', good, good + b'garbage', b'garbage' + meta,
                     good + Storage.dumps_pickle([b'not a dict'], 0),
                     Storage.dumps_pickle(5, 1) + meta,
                     good[:-5] + meta):
            with self.subTest(data=data):
                self.assertRaises(Storage.CorruptDataError,
                                  Storage.load_queue_entry, io.BytesIO(data))


class BounceEventTest(StorageTestCase):
    """The events of a bounce runner: (listname, address, day, message)
    with the message as text, at protocol 1."""

    def test_round_trip(self):
        from Mailman import Message
        text = b'From: a@example.com\nSubject: x\n\nbody \xe9\n'
        msg = Message.message_from_bytes(text)
        fp = io.BytesIO()
        Storage.dump_bounce_event(('u', 'b\udce9@example.com',
                                   (2026, 11, 25), msg), fp)
        Storage.dump_bounce_event(('v', 'c@example.com', (2026, 11, 26),
                                   msg), fp)
        fp.seek(0)
        pickles = split_pickles(fp.getvalue())
        self.assertEqual([protocol_of(pk) for pk in pickles], [1, 1])
        self.assertTypedEqual(Storage.loads_pickle(pickles[0]),
                              (b'u', b'b\xe9@example.com', (2026, 11, 25),
                               text))
        events = [Storage.bounce_event_from_raw(raw)
                  for raw in Storage.load_pickles(fp)]
        self.assertEqual([e[:3] for e in events],
                         [('u', 'b\udce9@example.com', (2026, 11, 25)),
                          ('v', 'c@example.com', (2026, 11, 26))])
        self.assertEqual(events[0][3].as_stored_bytes(), text)

    def test_python2_events(self):
        # A message object pickled by Python 2 reads as well.
        raw = (b'u', b'a@example.com', (2026, 11, 25), message_instance())
        listname, addr, day, msg = Storage.bounce_event_from_raw(raw)
        self.assertEqual((listname, addr, day),
                         ('u', 'a@example.com', (2026, 11, 25)))
        self.assertEqual(msg['subject'], 'test')

    def test_what_is_not_an_event(self):
        msg = message_instance()
        for raw in (None, (b'u', b'a', (2026, 11, 25)),
                    [b'u', b'a', (2026, 11, 25), msg],
                    (b'u', b'a', (2026, 11), msg),
                    (b'u', b'a', (2026, 11, b'25'), msg),
                    (b'u', 5, (2026, 11, 25), msg),
                    (b'u', b'a', (2026, 11, 25), 5)):
            with self.subTest(raw=raw):
                self.assertRaises(Storage.CorruptDataError,
                                  Storage.bounce_event_from_raw, raw)


# Runs under Python 2.7 with its email package: pickles queue entries
# with Header objects in the metadata, as 2.1.39 does, and says what
# str() gives of each Header.
PY2_HEADER_QUEUE_HELPER = r'''
import cPickle, json, os, sys
from email.header import Header

class Message:
    pass

out = {}
cases = {
    'ascii': Header('[u] Hello', header_name='Subject'),
    'latin1': Header('[Rich] Gr\xfc\xdfe', 'iso-8859-1',
                     header_name='Subject'),
    'two': Header('[Rich] ', 'us-ascii', header_name='Subject'),
    'long': Header('\xe9' * 60 + ' ' + 'x' * 70, 'iso-8859-1',
                   header_name='Subject', continuation_ws='\t'),
}
cases['two'].append('Gr\xfc\xdfe', 'iso-8859-1')
for name, h in sorted(cases.items()):
    data = {'listname': 'u', 'origsubj': h, 'stripped_subject': h,
            'add_header': {'From': h}, '_parsemsg': True}
    for protocol in (0, 1):
        path = os.path.join(sys.argv[1], '%s-%d.pck' % (name, protocol))
        fp = open(path, 'wb')
        cPickle.dump('From: a@example.com\n\nbody\n', fp, protocol)
        cPickle.dump(data, fp, protocol)
        fp.close()
    out[name] = str(h).decode('latin-1')
json.dump(out, sys.stdout)
'''


# The Header objects CookHeaders builds: (chunks, header_name,
# continuation_ws); the first chunk makes the Header, the others are
# appended.
COOKED_HEADERS = {
    'ascii': ([('[u] Hello world', 'us-ascii')], 'Subject', ' '),
    'ascii-long': ([('[u] ' + ' '.join('word%d' % i for i in range(40)),
                     'us-ascii')], 'Subject', ' '),
    'ascii-long-tab': ([('[u] ' + 'x' * 30 + ' ' + 'y' * 50 + ' ' +
                         'z' * 40, 'us-ascii')], 'Subject', '\t'),
    'prefixed-latin1': ([('[Rich] ', 'us-ascii'), ('', 'us-ascii'),
                         ('Gr\xfc\xdfe aus Berlin', 'iso-8859-1')],
                        'Subject', ' '),
    'prefixed-re-latin1': ([('[Rich] ', 'us-ascii'), ('Re: ', 'us-ascii'),
                            ('Gr\xfc\xdfe', 'iso-8859-1')], 'Subject', ' '),
    'stripped-latin1': ([('', 'us-ascii'),
                         ('Gr\xfc\xdfe aus Berlin', 'iso-8859-1')],
                        'Subject', ' '),
    'prefixed-utf8': ([('[ru] ', 'us-ascii'), ('', 'us-ascii'),
                       ('\u041f\u0440\u0438\u0432\u0435\u0442 '
                        '\u043c\u0438\u0440', 'utf-8')], 'Subject', ' '),
    'prefixed-utf8-tab': ([('[ja] ', 'us-ascii'), ('', 'us-ascii'),
                           ('\u5c71\u7530\u3055\u3093\u306e\u4ef6',
                            'utf-8')], 'Subject', '\t'),
    'long-latin1': ([('[Rich] ', 'us-ascii'), ('', 'us-ascii'),
                     ('\xe9' * 60 + ' ' + 'x' * 70, 'iso-8859-1')],
                    'Subject', ' '),
    'long-utf8': ([('[ru] ', 'us-ascii'), ('', 'us-ascii'),
                   ('\u041f\u0440\u0438\u0432\u0435\u0442 ' * 12,
                    'utf-8')], 'Subject', ' '),
    'from-latin1': ([('Ann M\xfcller via Rich', 'iso-8859-1')], None, ' '),
    'reply-to': ([('Liste f\xfcr alles', 'iso-8859-1')], 'Reply-To', ' '),
}

# Runs under Python 2.7: str() of each Header of COOKED_HEADERS (read as
# JSON from argv[1]), built from byte strings as CookHeaders does.
PY2_COOKED_HEADER_HELPER = r'''
import json, sys
from email.header import Header
out = {}
for name, (chunks, hname, ws) in json.load(open(sys.argv[1])).items():
    if hname is not None:
        hname = str(hname)
    (t, c) = chunks[0]
    h = Header(t.encode(c), str(c), None, hname, str(ws))
    for t, c in chunks[1:]:
        h.append(t.encode(c), str(c))
    out[name] = str(h).decode('latin-1')
json.dump(out, sys.stdout)
'''


@unittest.skipUnless(os.path.exists(PYTHON2), 'no %s' % PYTHON2)
class CookedHeaderPython2Test(StorageTestCase):
    """The Header objects that the port puts into metadata are written
    as the text str() gave in Python 2 of the same Header."""

    def test_header_text_as_in_python2(self):
        from email.header import Header
        tmp = tempfile.mkdtemp()
        try:
            job = os.path.join(tmp, 'headers.json')
            with open(job, 'w') as fp:
                json.dump(COOKED_HEADERS, fp)
            helper = os.path.join(tmp, 'helper.py')
            with open(helper, 'w') as fp:
                fp.write(PY2_COOKED_HEADER_HELPER)
            environ = dict(os.environ)
            environ.pop('PYTHONPATH', None)
            proc = subprocess.run([PYTHON2, '-E', '-s', helper, job],
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, env=environ,
                                  cwd=tmp, timeout=600)
        finally:
            shutil.rmtree(tmp)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        expected = json.loads(proc.stdout.decode())
        self.assertEqual(sorted(expected), sorted(COOKED_HEADERS))
        for name, (chunks, hname, ws) in sorted(COOKED_HEADERS.items()):
            with self.subTest(name):
                (t, c) = chunks[0]
                h = Header(t, c, None, hname, ws)
                for t, c in chunks[1:]:
                    h.append(t, c)
                raw = Storage.queue_metadata_to_raw({'origsubj': h})
                self.assertEqual(raw[b'origsubj'],
                                 expected[name].encode('latin-1'))


@unittest.skipUnless(os.path.exists(PYTHON2), 'no %s' % PYTHON2)
class QueueHeaderPython2Test(StorageTestCase):
    """The Header objects that 2.1.39 pickles into the metadata read as
    the text str() gives of them in Python 2."""

    def test_headers_read_as_python2_text(self):
        tmp = tempfile.mkdtemp()
        try:
            helper = os.path.join(tmp, 'helper.py')
            with open(helper, 'w') as fp:
                fp.write(PY2_HEADER_QUEUE_HELPER)
            environ = dict(os.environ)
            environ.pop('PYTHONPATH', None)
            proc = subprocess.run([PYTHON2, '-E', '-s', helper, tmp],
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, env=environ,
                                  cwd=tmp, timeout=600)
            self.assertEqual(proc.returncode, 0, proc.stderr.decode())
            expected = json.loads(proc.stdout.decode())
            self.assertEqual(len(expected), 4)
            for name, text in sorted(expected.items()):
                text = text.encode('latin-1').decode('ascii',
                                                     'surrogateescape')
                for protocol in (0, 1):
                    with self.subTest(name, protocol=protocol):
                        path = os.path.join(tmp, '%s-%d.pck'
                                            % (name, protocol))
                        with open(path, 'rb') as fp:
                            msg, data = Storage.load_queue_entry(fp)
                        self.assertEqual(data, {
                            'listname': 'u', 'origsubj': text,
                            'stripped_subject': text,
                            'add_header': {'From': text},
                            '_parsemsg': True})
        finally:
            shutil.rmtree(tmp)


# =====================================================================
# Administrative requests: load_requests() and dump_requests()

def request_fixtures():
    """[(label, marshalled, data)] for every requests database of the
    fixtures: request.pck, request.db (2.0 to 2.1.4) and the old formats
    of tests/fixtures/oldfmt."""
    out = []
    for label, kind, data in fixture_files():
        base = label.rsplit('/', 1)[-1]
        if base.startswith('request') and base.endswith(('.pck', '.db')):
            out.append((label, kind == 'marshal', data))
    return out


def raw_requests(label, marshalled, data):
    return (Storage.loads_marshal if marshalled
            else Storage.loads_pickle)(data)


def stored_requests(db, language='en', forms=None, data_version=None):
    """The raw value that dumps_requests() gives Python 2 for db."""
    return Storage.loads_pickle(Storage.dumps_requests(db, language, forms,
                                                       data_version))


def heldmsg_fixtures():
    """[(label, data)] for every held message pickle of the fixtures."""
    return [(label, data) for label, kind, data in fixture_files()
            if label.rsplit('/', 1)[-1].startswith('heldmsg-')]


REQ_PIPELINE = ['Hold', 'MimeDel', 'Scrubber', 'Emergency', 'Tagger',
                'CalcRecips', 'AvoidDuplicates', 'Cleanse', 'CleanseDKIM',
                'CookHeaders', 'ToDigest', 'ToArchive', 'ToUsenet',
                'AfterDelivery', 'Acknowledge', 'ToOutgoing']
OLD_SUB_4 = (2, (1012345678.25, 'dave@example.com', 'davepw', 0))
OLD_SUB_5 = (2, (1012345679.5, 'erin@example.com', 'erinpw', 1, 'de'))
REQ_SUB_6 = (2, (1012345680.75, 'frank@example.com', 'Frank Old',
                 'frankpw', 0, 'fr'))
OLD_HELD_5 = (1, (1012345681.0, 'gina@example.com', 'Old style hold',
                  'Post by non-member to a members-only list',
                  'heldmsg-oldlist-6.txt'))
REQ_HELD_6 = (1, (1012345682.125, 'hank@example.com', 'Too big',
                  "Message body is too big: 50000 bytes but there's a limit"
                  " of 40 KB", 'heldmsg-oldlist-7.txt',
                  {'listname': 'oldlist', 'tolist': 1}))
RU_SUBJECT = 'Можно вопрос?'
RU_REASON = 'Сообщение слишком велико'
RU_NOTICE = 'Сообщения от не-подписчиков не принимаются.'


def snapshot_requests(label, db):
    """The port's values that the requests database of label (a list of
    an installation snapshot) holds, the times taken from db."""
    release, _, path = label.partition('/')
    listname = path.split('/')[1]
    version = tuple(map(int, release.split('.')))
    expected = {'version': (0, 1)}
    if listname == 'priv':
        expected[1] = (2, (db[1][1][0], 'uma@example.com', 'Uma Waiting',
                           'uma-pw', 0, 'en'))
        expected[2] = (3, 'tina@example.com')
        return expected
    pipeline = list(REQ_PIPELINE)
    if version < (2, 1, 9):
        pipeline.remove('Scrubber')
        pipeline.remove('CleanseDKIM')
    if version >= (2, 1, 20):
        pipeline.insert(pipeline.index('ToOutgoing'), 'WrapMessage')
    if listname == 'rich':
        held = [(1, 'stranger@example.net', 'Frage zur Liste'),
                (2, 'outsider@example.org', 'Datei anbei')]
    else:
        held = [(1, 'chuzhoi@example.net',
                 '=?koi8-r?b?7c/Wzs8g18/Q0s/TPw==?=')]
    for id, sender, subject in held:
        msgdata = {
            'lang': 'de' if listname == 'rich' else 'ru',
            'listname': listname,
            'pipeline': pipeline,
            'received_time': db[id][1][5]['received_time'],
            'rejection_notice': 'Non-members are not allowed to post '
                                'messages to this list.',
            'tolist': 1, 'version': 3}
        if version >= (2, 1, 5):
            msgdata['_parsemsg'] = True
        if version >= (2, 1, 20):
            msgdata['from_is_list'] = 0
        expected[id] = (1, (db[id][1][0], sender, subject,
                            'Post by non-member to a members-only list',
                            'heldmsg-%s-%d.pck' % (listname, id), msgdata))
    return expected


class RequestsLoadTest(StorageTestCase):
    """load_requests() gives the port's values of every requests database
    of the fixtures."""

    def load(self, label, language='en', forms=None):
        for name, marshalled, data in request_fixtures():
            if name == label:
                return Storage.load_requests(io.BytesIO(data), language,
                                             marshalled, forms)
        raise KeyError(label)

    def test_every_fixture(self):
        fixtures = request_fixtures()
        # oldfmt: request.db, request-buggy.pck, request-new.pck; three
        # lists in each of eight snapshots.
        self.assertEqual(len(fixtures), 3 + 8 * 3)
        for label, marshalled, data in fixtures:
            with self.subTest(label):
                db = Storage.loads_requests(data, 'en', marshalled)
                self.assertEqual(strings_in(db), {str} if db else set())
                if label.startswith('oldfmt/'):
                    continue
                self.assertTypedEqual(db, snapshot_requests(label, db))

    def test_new_format(self):
        self.assertTypedEqual(self.load('oldfmt/request-new.pck'), {
            5: REQ_SUB_6, 7: REQ_HELD_6, 8: (3, 'ivan@example.com'),
            'version': (0, 1)})

    def test_marshalled_layouts_of_mailman_2_0(self):
        # Subscriptions of 4, 5 and 6 items, held messages of 5 and 6,
        # no version entry: ListAdmin._UpdateRecords() converts them.
        db = self.load('oldfmt/request.db', 'en')
        self.assertTypedEqual(db, {3: OLD_SUB_4, 4: OLD_SUB_5, 5: REQ_SUB_6,
                                   6: OLD_HELD_5, 7: REQ_HELD_6})

    def test_buggy_bare_tuples_of_2_1_5_to_2_1_11(self):
        # Kept as they are, for ListAdmin._UpdateRecords().
        db = self.load('oldfmt/request-buggy.pck')
        self.assertTypedEqual(db, {
            3: (1012345678.25, 'dave@example.com', '', 'davepw', 0, 'en'),
            4: (1012345679.5, 'erin@example.com', '', 'erinpw', 1, 'de'),
            5: REQ_SUB_6,
            6: OLD_HELD_5[1] + ({},),
            7: REQ_HELD_6,
            'version': (0, 1)})

    def test_marshalled_unicode_fullname_of_2_1_3(self):
        db = self.load('2.1.3/lists/priv/request.db')
        self.assertTypedEqual(db[1][1][2], 'Uma Waiting')

    def test_strings_by_their_place(self):
        raw = {b'version': (0, 1),
               1: (1, (1.5, b'ivan@example.ru', b'\xf0\xd2\xc9 ?',
                       RU_REASON.encode('utf-8'), b'heldmsg-ru-1.txt',
                       {b'rejection_notice': RU_NOTICE.encode('utf-8'),
                        b'lang': b'ru', b'listname': b'ru',
                        b'original_sender': b'iv\xe1n@example.ru',
                        b'pipeline': [b'Hold'], b'note': 'unicod\xe9',
                        b'_parsemsg': True, b'received_time': 1.25,
                        b'tolist': 1})),
               2: (2, (2.5, b'a@example.ru', RU_SMIRNOV, b'p\xe4ss', 0,
                       b'ru')),
               3: (2, (3.5, b'b@example.ru', RU_SMIRNOV.encode('utf-8'),
                       b'pw', 1, b'ru')),
               4: (3, b'c\xff@example.ru')}
        db = Storage.loads_requests(Storage.dumps_pickle(raw, 1), 'ru')
        held = db[1][1]
        # Addresses, file names, passwords, language codes: the bytes of
        # the Python 2 str, those outside ASCII as surrogate escapes.
        self.assertEqual(held[1], 'ivan@example.ru')
        self.assertEqual(held[4], 'heldmsg-ru-1.txt')
        # The subject is text in the list's charset; raw bytes that do
        # not decode in it (KOI8-R on a UTF-8 list) stay surrogate
        # escapes.
        self.assertEqual(held[2], '\udcf0\udcd2\udcc9 ?')
        self.assertEqual(held[5]['original_sender'],
                         'iv\udce1n@example.ru')
        self.assertEqual(db[2][1][3], 'p\udce4ss')
        self.assertEqual(db[4], (3, 'c\udcff@example.ru'))
        # The reason and the rejection notice: text in the list's charset.
        self.assertEqual(held[3], RU_REASON)
        self.assertEqual(held[5]['rejection_notice'], RU_NOTICE)
        # unicode is the text it holds.
        self.assertEqual(held[5]['note'], 'unicod\xe9')
        # The full name: unicode, or before 2.1.3 a byte string in the
        # list's charset.
        self.assertEqual(db[2][1][2], RU_SMIRNOV)
        self.assertEqual(db[3][1][2], RU_SMIRNOV)
        self.assertTypedEqual(held[5]['received_time'], 1.25)
        self.assertTypedEqual(held[5]['_parsemsg'], True)

    def test_charset_as_of_the_data_version(self):
        # Russian text was KOI8-R before data_version 108.
        raw = {1: (1, (1.5, b'a@example.ru', RU_SUBJECT.encode('koi8-r'),
                       RU_REASON.encode('koi8-r'), b'heldmsg-ru-1.txt',
                       {}))}
        data = Storage.dumps_pickle(raw, 1)
        held = Storage.loads_requests(data, 'ru', data_version=98)[1][1]
        self.assertEqual(held[2:4], (RU_SUBJECT, RU_REASON))
        held = Storage.loads_requests(data, 'ru', data_version=110)[1][1]
        self.assertEqual(held[2],
                         RU_SUBJECT.encode('koi8-r').decode(
                             'utf-8', 'surrogateescape'))

    def test_text_of_an_english_list_in_latin_1(self):
        # As the list configuration: the browsers of English lists send
        # 8-bit text in ISO-8859-1.
        raw = {1: (1, (1.5, b'a@example.com', b'S', b'Gr\xfc\xdfe',
                       b'heldmsg-en-1.txt', {}))}
        db = Storage.loads_requests(Storage.dumps_pickle(raw, 1), 'en')
        self.assertEqual(db[1][1][3], 'Gr\xfc\xdfe')

    def test_subject_of_an_english_list_keeps_its_bytes(self):
        # The subject is the raw header, which Python 2 wrote into the
        # pages as it was: on an English (US-ASCII) list its 8-bit bytes
        # are surrogate escapes, not ISO-8859-1 text; on other lists it
        # is text in the list's charset.
        raw = {1: (1, (1.5, b'a@example.com', b'Caf\xe9', b'Caf\xe9',
                       b'heldmsg-en-1.txt', {}))}
        data = Storage.dumps_pickle(raw, 1)
        db = Storage.loads_requests(data, 'en')
        self.assertEqual(db[1][1][2], 'Caf\udce9')
        self.assertEqual(db[1][1][3], 'Caf\xe9')
        self.assertEqual(Storage.loads_pickle(
            Storage.dumps_requests(db, 'en'))[1][1][2], b'Caf\xe9')
        self.assertEqual(Storage.loads_requests(data, 'de')[1][1][2],
                         'Caf\xe9')

    def test_header_in_metadata_is_its_text(self):
        # A Header that a handler of Python 2 left in the metadata reads
        # as the text Python 2 writes for it in a header.
        header = header_instance([(b'Gr\xfc\xdfe', charset_instance())])
        raw = {1: (1, (1.5, b'a@example.com', b'S', b'R',
                       b'heldmsg-en-1.txt',
                       {b'origsubj': header,
                        b'add_header': {b'X-Topic': header}}))}
        msgdata = Storage.loads_requests(Storage.dumps_pickle(raw, 1),
                                         'de')[1][1][5]
        self.assertEqual(msgdata['origsubj'], '=?iso-8859-1?q?Gr=FC=DFe?=')
        self.assertEqual(msgdata['add_header'],
                         {'X-Topic': '=?iso-8859-1?q?Gr=FC=DFe?='})

    def test_corrupt(self):
        data = fixture('oldfmt/request-new.pck')
        for bad in (data[:len(data) // 2], b'', Storage.dumps_pickle([], 1),
                    Storage.dumps_pickle({1.5: (3, b'a@example.com')}, 1),
                    Storage.dumps_pickle({b'version': (0, 1),
                                          'versioN': (0, 1)}, 1).replace(
                                              b'versioN', b'version'),
                    Storage.dumps_pickle({b'v\xe9rsion': (0, 1)}, 1)):
            with self.subTest(bad=bad[:20]):
                self.assertRaises(Storage.CorruptDataError,
                                  Storage.loads_requests, bad, 'en')

    def test_file_left_at_its_end(self):
        fp = io.BytesIO(fixture('oldfmt/request-new.pck'))
        Storage.load_requests(fp, 'en')
        self.assertEqual(fp.read(), b'')


class RequestsSharedStringsTest(StorageTestCase):
    """A string the requests database refers to many times is converted
    once, as in the configuration (ConfigSharedStringsTest)."""

    BIG = b'B' * 10000

    def test_requests(self):
        raw = {b'version': (2,), b'next': 1,
               1: (1, (0.0, b'a', b's', b'r', b'f',
                       {b'x': [self.BIG] * 100}))}
        data = Storage.dumps_pickle(raw, 1)
        db = Storage.loads_requests(data, 'en')
        values = db[1][1][5]['x']
        self.assertEqual(values[0], 'B' * 10000)
        self.assertTrue(all(v is values[0] for v in values),
                        'the string is copied')
        self.assertLess(len(Storage.dumps_requests(db, 'en')),
                        2 * len(data))


class RequestsDumpTest(StorageTestCase):
    """dumps_requests() writes what 2.1.39 stores."""

    def port_made(self):
        from email.header import Header
        return {
            'version': (0, 1),
            1: (1, (1795539675.5, 'ivan@example.ru', '\udcf0\udcd2 ?',
                    RU_REASON, 'heldmsg-ru-1.txt',
                    {'rejection_notice': RU_NOTICE, 'lang': 'ru',
                     'listname': 'ru', 'pipeline': ['Hold', 'ToOutgoing'],
                     '_parsemsg': True, 'received_time': 1795539675.25,
                     'tolist': 1, 'version': 3,
                     'origsubj': Header('Привет', 'utf-8')})),
            2: (2, (1795539676.5, 'a@example.ru', RU_SMIRNOV, 'p\udce4ss',
                    0, 'ru')),
            3: (3, 'c@example.ru'),
        }

    def test_values_that_2_1_39_stores(self):
        out = stored_requests(self.port_made(), 'ru')
        self.assertTypedEqual(out, {
            b'version': (0, 1),
            1: (1, (1795539675.5, b'ivan@example.ru', b'\xf0\xd2 ?',
                    RU_REASON.encode('utf-8'), b'heldmsg-ru-1.txt',
                    {b'rejection_notice': RU_NOTICE.encode('utf-8'),
                     b'lang': b'ru', b'listname': b'ru',
                     b'pipeline': [b'Hold', b'ToOutgoing'],
                     b'_parsemsg': True, b'received_time': 1795539675.25,
                     b'tolist': 1, b'version': 3,
                     b'origsubj': b'=?utf-8?b?0J/RgNC40LLQtdGC?='})),
            2: (2, (1795539676.5, b'a@example.ru', RU_SMIRNOV, b'p\xe4ss',
                    0, b'ru')),
            3: (3, b'c@example.ru'),
        })

    def test_protocol_1(self):
        data = Storage.dumps_requests(self.port_made(), 'ru')
        self.assertEqual(protocol_of(data), 1)

    def test_header_as_python2_str_gave_it(self):
        # A Header in the metadata is written as the text Python 2's
        # str() gave of it, as in queue entries, not as Python 3's
        # encode() folds and joins it.
        from email.header import Header
        h = Header('[Rich] ', 'us-ascii', None, 'Subject')
        h.append('Re: ', 'us-ascii')
        h.append('Gr\xfc\xdfe ' * 12, 'iso-8859-1')
        db = self.port_made()
        db[1][1][5]['origsubj'] = h
        out = stored_requests(db, 'ru')
        self.assertEqual(out[1][1][5][b'origsubj'],
                         Storage.queue_metadata_to_raw(
                             {'origsubj': h})[b'origsubj'])
        self.assertNotEqual(out[1][1][5][b'origsubj'],
                            h.encode().encode('ascii'))

    def test_text_set_by_the_port_round_trips(self):
        # The translated '(no subject)' and '<missing>' that HoldMessage()
        # gives a message without them, a translated reason, an 8-bit
        # subject as the port's message holds it.
        for language, data_version, subject, sender in (
                ('ru', None, '(без темы)', 'ivan@example.ru'),
                ('ru', 98, '(без темы)', 'ivan@example.ru'),
                ('de', None, '(kein Betreff)', '<fehlend>'),
                ('ru', None, '\udcf0\udcd2 ?', 'j\udcc3\udcb6rg@example.ru')):
            with self.subTest(language=language, subject=subject,
                              data_version=data_version):
                db = {'version': (0, 1),
                      1: (1, (1.5, sender, subject,
                              RU_REASON if language == 'ru'
                              else 'Nachricht zu gro\xdf',
                              'heldmsg-x-1.txt', {}))}
                data = Storage.dumps_requests(db, language,
                                              data_version=data_version)
                self.assertTypedEqual(
                    Storage.loads_requests(data, language,
                                           data_version=data_version), db)
        out = stored_requests(db, 'ru')
        self.assertEqual(out[1][1][2], b'\xf0\xd2 ?')
        db[1] = (1, (1.5, '<отсутствует>', '(без темы)', RU_REASON,
                     'heldmsg-x-1.txt', {}))
        out = stored_requests(db, 'ru', data_version=98)
        self.assertEqual(out[1][1][1:4], (
            '<отсутствует>'.encode('koi8-r'), '(без темы)'.encode('koi8-r'),
            RU_REASON.encode('koi8-r')))

    def test_sender_holds_bytes(self):
        # An 8-bit address keeps its surrogate escapes across save and
        # reload, whatever the list's charset: admindb adds it to lists
        # of the configuration that hold bytes.
        for language in ('de', 'ru', 'el'):
            with self.subTest(language):
                db = {1: (1, (1.5, 'j\udcc3\udcb6rg@example.com', 'S',
                              'R', 'heldmsg-x-1.txt', {}))}
                data = Storage.dumps_requests(db, language)
                self.assertEqual(Storage.loads_pickle(data)[1][1][1],
                                 b'j\xc3\xb6rg@example.com')
                self.assertTypedEqual(
                    Storage.loads_requests(data, language), db)
        # The translated '<missing>' is written in the list's charset and
        # reads back as escapes of those bytes (it is only displayed).
        missing = '<δεν υπάρχει>'
        db = {1: (1, (1.5, missing, 'S', 'R', 'heldmsg-x-1.txt', {}))}
        data = Storage.dumps_requests(db, 'el')
        self.assertEqual(Storage.loads_pickle(data)[1][1][1],
                         missing.encode('iso-8859-7'))
        self.assertEqual(Storage.loads_requests(data, 'el')[1][1][1],
                         missing.encode('iso-8859-7').decode(
                             'ascii', 'surrogateescape'))

    def test_metadata_character_the_charset_lacks_in_utf_8(self):
        db = {1: (1, (1.5, 'a@example.com', 'S', 'R', 'heldmsg-x-1.txt',
                      {'note': 'Gr\xfc\xdfe \u041f\u0440\u0438'}))}
        self.assertEqual(stored_requests(db, 'de')[1][1][5][b'note'],
                         b'Gr\xfc\xdfe \xd0\x9f\xd1\x80\xd0\xb8')

    def test_text_in_the_lists_charset(self):
        # The subject that HoldMessage() gives a message without one is
        # translated text: the list's charset, as the other text.
        db = {1: (1, (1.5, 'a@example.com', '(без темы)', RU_REASON,
                      'heldmsg-ru-1.txt', {}))}
        held = stored_requests(db, 'ru')[1][1]
        self.assertEqual(held[2], '(без темы)'.encode('utf-8'))
        held = stored_requests(db, 'de')[1][1]
        # A character that the charset lacks: a character reference.
        self.assertEqual(held[3][:14], b'&#1057;&#1086;')

    def test_save_and_reload_every_fixture(self):
        for label, marshalled, data in request_fixtures():
            with self.subTest(label):
                forms = Storage.RequestForms()
                db = Storage.loads_requests(data, 'en', marshalled, forms)
                new = Storage.dumps_requests(db, 'en', forms)
                self.assertEqual(protocol_of(new), 1)
                self.assertTypedEqual(Storage.loads_pickle(new),
                                      raw_requests(label, marshalled, data))
                self.assertTypedEqual(Storage.loads_requests(new, 'en'), db)

    def test_rules_give_what_2_1_39_stored(self):
        # Without the forms read, the rules alone write every database of
        # the snapshots as it was.
        for label, marshalled, data in request_fixtures():
            if label.startswith('oldfmt/'):
                continue
            with self.subTest(label):
                db = Storage.loads_requests(data, 'en', marshalled)
                self.assertTypedEqual(stored_requests(db, 'en'),
                                      raw_requests(label, marshalled, data))

    def test_records_read_are_written_as_read(self):
        raw = {b'version': (0, 1),
               5: (2, (1.5, b'frank@example.com', b'Frank Old', b'pw', 0,
                       b'fr')),
               7: (1, (2.5, b'a@example.com', b'S', 'R', b'held.txt',
                       {b'note': 'unicode', b'lang': b'fr'}))}
        forms = Storage.RequestForms()
        db = Storage.loads_requests(Storage.dumps_pickle(raw, 1), 'en',
                                    forms=forms)
        self.assertTypedEqual(stored_requests(db, 'en', forms), raw)
        # A record that changed is written by the rules.
        db[7][1][5]['approved'] = 1
        out = stored_requests(db, 'en', forms)
        self.assertTypedEqual(out[7][1][3], b'R')
        self.assertTypedEqual(out[7][1][5], {b'note': b'unicode',
                                             b'lang': b'fr', b'approved': 1})
        self.assertTypedEqual(out[5], raw[5])
        # A record that the forms do not know of, too.
        db[8] = (2, (3.5, 'g@example.com', 'Frank Old', 'pw', 0, 'fr'))
        self.assertTypedEqual(stored_requests(db, 'en', forms)[8][1][2],
                              'Frank Old')

    def test_buggy_tuples_converted_keep_their_strings(self):
        # ListAdmin._UpdateRecords() puts the op in front of a bare tuple.
        forms = Storage.RequestForms()
        data = fixture('oldfmt/request-buggy.pck')
        db = Storage.loads_requests(data, 'en', forms=forms)
        db[3] = (2, db[3])
        out = stored_requests(db, 'en', forms)
        self.assertTypedEqual(out[3], (2, Storage.loads_pickle(data)[3]))

    def test_metadata_reduced_to_plain_values(self):
        from Mailman.Logging import Syslog
        logged = []
        saved = Syslog.syslog
        Syslog.syslog = lambda kind, fmt, *args: logged.append(
            (kind, fmt % args))
        try:
            db = {1: (1, (1.5, 'a@example.com', 'S', 'R', 'held.txt',
                          {'listname': 'u', 'thing': object(),
                           'more': [1, {2: object()}],
                           'recips': ('a@example.com',),
                           'deliver_until': 2.5, 'approved': True}))}
            out = Storage.loads_pickle(Storage.dumps_requests(
                db, 'en', listname='mylist'))
        finally:
            Syslog.syslog = saved
        self.assertTypedEqual(out[1][1][5], {
            b'listname': b'u', b'recips': (b'a@example.com',),
            b'deliver_until': 2.5, b'approved': True})
        self.assertEqual(len(logged), 1)
        self.assertEqual(logged[0][0], 'error')
        self.assertEqual(logged[0][1],
                         'mylist request 1: metadata not stored: more, thing')

    def test_addresses_and_passwords_hold_bytes(self):
        # As in the configuration: the bytes of a Python 2 str, as
        # surrogate escapes; any other character is refused, naming the
        # item.
        sub = (1.5, 'a@example.com', 'Name', 'p\udce4ss', 0, 'de')
        self.assertEqual(stored_requests({1: (2, sub)}, 'de')[1][1][3],
                         b'p\xe4ss')
        for db, item in (
                ({1: (2, sub[:3] + ('p\xe4ss',) + sub[4:])}, 'password'),
                ({1: (2, (1.5, 'j\xf6rg@example.com') + sub[2:])},
                 'address'),
                ({1: (3, 'j\xf6rg@example.com')}, 'address'),
                ({1: (2, (1.5, 'a@example.com', 'p\xe4ss', 0, 'de'))},
                 'password'),
                ({1: (2, sub[:5] + ('d\xe9',))}, 'language'),
                ({1: (1, (1.5, 'a@example.com', 'S', 'R', 'h\xe9ld.txt',
                          {}))}, 'filename')):
            with self.subTest(item=item, db=db):
                with self.assertRaises(ValueError) as cm:
                    Storage.dumps_requests(db, 'de')
                self.assertIn('request 1, %s' % item, str(cm.exception))

    def test_refused(self):
        for db, error in (
                ({1.5: (3, 'a@example.com')}, TypeError),
                ({'v\xe9rsion': (0, 1)}, TypeError),
                ({1: (3, object())}, TypeError),
                ({1: (1, (1.5, 'a@example.com', 'S', 'R', object(), {}))},
                 TypeError)):
            with self.subTest(db=db):
                self.assertRaises(error, Storage.dumps_requests, db, 'en')


class HeldMessageFixturesTest(UnitTestCase):
    """ListAdmin.readMessage() reads the held messages that Python 2
    pickled as the messages Python 2 wrote."""

    def test_every_held_message_pickle(self):
        from Mailman import ListAdmin
        StorageTestCase.setUpClass()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        held = heldmsg_fixtures()
        self.assertEqual(len(held), 8 * 3)
        for label, data in held:
            with self.subTest(label):
                path = os.path.join(tmp, label.rsplit('/', 1)[-1])
                with open(path, 'wb') as fp:
                    fp.write(data)
                msg = ListAdmin.readMessage(path)
                name = label.replace('/data/', '-')[:-len('.pck')] + '.txt'
                self.assertEqual(msg.as_stored_bytes(), py2msg(name))


# Runs under Python 2.7: loads the requests databases that the port
# wrote and the originals (marshal for request.db), under cPickle and
# pickle, and compares them type for type; for the databases that the
# port's ListAdmin made it compares the values with those given, and
# parses the held message that it wrote as 2.1.39's readMessage() does.
PY2_REQUESTS_HELPER = r'''
import cPickle, email, json, marshal, pickle, sys

def norm(v):
    t = type(v)
    if t is dict:
        return ('dict', sorted((norm(k), norm(x)) for k, x in v.items()))
    if t in (list, tuple):
        return (t.__name__, [norm(x) for x in v])
    if t is float:
        return ('float', repr(v))
    return (t.__name__, v)

def load(path, mod):
    return mod.load(open(path, 'rb'))

job = json.load(open(sys.argv[1]))
result = {'pairs': [], 'created': {}}
for label, orig, kind, new in job['pairs']:
    for mod in (cPickle, pickle):
        a = norm(load(orig, kind == 'marshal' and marshal or mod))
        try:
            b = norm(load(new, mod))
        except Exception, e:
            b = 'cannot load: %s: %s' % (e.__class__.__name__, e)
        result['pairs'].append(
            [label, mod.__name__, a == b and 'same' or repr(b)[:300]])
for name, path, expected, heldpath in job['created']:
    found = {}
    for mod in (cPickle, pickle):
        d = load(path, mod)
        found[mod.__name__] = norm(d) == norm(eval(expected)) or repr(d)
    msg = email.message_from_file(open(heldpath))
    found['held'] = [x and x.decode('latin-1') for x in (
        msg.get_unixfrom(), msg['subject'], msg['message-id'],
        msg.get_payload())]
    result['created'][name] = found
print json.dumps(result)
'''


@unittest.skipUnless(os.path.exists(PYTHON2), 'no %s' % PYTHON2)
class RequestsPython2Test(UnitTestCase):
    """Python 2.7 loads the requests databases that the port writes as
    the values and types that Mailman 2.1.39 stores, and reads the held
    messages it writes."""

    @classmethod
    def setUpClass(cls):
        UnitTestCase.setUpClass()
        StorageTestCase.setUpClass()
        cls.dir = tempfile.mkdtemp()
        try:
            cls.prepare()
        except BaseException:
            shutil.rmtree(cls.dir)
            raise

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir)

    @classmethod
    def prepare(cls):
        job = {'pairs': [], 'created': []}
        for i, (label, marshalled, data) in enumerate(request_fixtures()):
            orig = os.path.join(cls.dir, 'orig%d' % i)
            with open(orig, 'wb') as fp:
                fp.write(data)
            kind = marshalled and 'marshal' or 'pickle'
            forms = Storage.RequestForms()
            db = Storage.loads_requests(data, 'en', marshalled, forms)
            new = os.path.join(cls.dir, 'new%d' % i)
            with open(new, 'wb') as fp:
                Storage.dump_requests(db, fp, 'en', forms)
            job['pairs'].append((label, orig, kind, new))
            if not label.startswith('oldfmt/'):
                # The rules alone, without the forms read.
                new = os.path.join(cls.dir, 'rules%d' % i)
                with open(new, 'wb') as fp:
                    Storage.dump_requests(db, fp, 'en')
                job['pairs'].append((label + ' (rules)', orig, kind, new))
        cls.npairs = len(job['pairs'])
        cls.created = cls.create_requests()
        for name, (path, expected, heldpath, held) in sorted(
                cls.created.items()):
            job['created'].append((name, path, py2_source(expected),
                                   heldpath))
        jobfile = os.path.join(cls.dir, 'job.json')
        with open(jobfile, 'w') as fp:
            json.dump(job, fp)
        helper = os.path.join(cls.dir, 'helper.py')
        with open(helper, 'w') as fp:
            fp.write(PY2_REQUESTS_HELPER)
        environ = dict(os.environ)
        environ.pop('PYTHONPATH', None)
        proc = subprocess.run([PYTHON2, '-E', '-s', helper, jobfile],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=environ, cwd=cls.dir, timeout=600)
        if proc.returncode:
            raise AssertionError('python2 failed:\n%s'
                                 % proc.stderr.decode())
        cls.result = json.loads(proc.stdout.decode())

    @classmethod
    def create_requests(cls):
        """Hold a message with a non-ASCII subject, a subscription with a
        non-ASCII full name and an unsubscription on lists made as the
        port makes them, and return {name: (copy of request.pck, raw
        value that 2.1.39 stores for the same actions, copy of the held
        message, the message held)}."""
        from Mailman import MailList, Message, mm_cfg
        env.reset_var()
        out = {}
        for name, lang, subject, reason, notice, fullname in (
                ('rich', 'de', b'Gr\xfc\xdfe aus K\xf6ln',
                 'Nachricht zu gro\xdf', 'Nur f\xfcr Mitglieder.',
                 'Carol M\xfcller'),
                ('russian', 'ru', RU_SUBJECT.encode('koi8-r'), RU_REASON,
                 RU_NOTICE, RU_SMIRNOV)):
            charset = Storage.config_charset(lang)
            mlist = MailList.MailList()
            mlist.Create(name, 'owner@example.com', 'pw')
            try:
                mlist.Save()
            finally:
                mlist.Unlock()
            # Loaded again: an instance that Create() made looks for its
            # requests relative to the current directory.
            mlist = MailList.MailList(name)
            try:
                mlist.preferred_language = lang
                mlist.available_languages = ['en', lang]
                mlist.admin_immed_notify = 0
                msg = Message.message_from_bytes(
                    b'From: Stranger <Stranger@Example.NET>\n'
                    b'To: %s@example.com\nSubject: %s\n'
                    b'Message-ID: <held-%s@example.net>\n\nBody\n'
                    % (name.encode(), subject, name.encode()))
                msgdata = {'listname': name, 'lang': lang, 'tolist': 1,
                           'version': 3, '_parsemsg': True,
                           'received_time': 1795539675.25,
                           'pipeline': ['Hold', 'ToOutgoing'],
                           'rejection_notice': notice}
                hid = mlist.HoldMessage(msg, reason, msgdata)
                mlist.HoldSubscription('carol@example.com', fullname,
                                       'carolpw', 0, lang)
                mlist.HoldUnsubscription('tina@example.com')
                sid, = mlist.GetSubscriptionIds()
                uid, = mlist.GetUnsubscriptionIds()
                htime = mlist.GetRecord(hid)[0]
                stime = mlist.GetRecord(sid)[0]
                mlist.Save()
            finally:
                mlist.Unlock()
            path = os.path.join(cls.dir, 'created-' + name)
            shutil.copy(os.path.join(mlist.fullpath(), 'request.pck'), path)
            filename = 'heldmsg-%s-%d.txt' % (name, hid)
            heldpath = os.path.join(cls.dir, filename)
            shutil.copy(os.path.join(mm_cfg.DATA_DIR, filename), heldpath)
            expected = {
                b'version': (0, 1),
                hid: (1, (htime, b'stranger@example.net', subject,
                          reason.encode(charset), filename.encode(),
                          {b'listname': name.encode(), b'lang': lang.encode(),
                           b'tolist': 1, b'version': 3, b'_parsemsg': True,
                           b'received_time': 1795539675.25,
                           b'pipeline': [b'Hold', b'ToOutgoing'],
                           b'rejection_notice': notice.encode(charset)})),
                sid: (2, (stime, b'carol@example.com', fullname, b'carolpw',
                          0, lang.encode())),
                uid: (3, b'tina@example.com'),
            }
            out[name] = (path, expected, heldpath, msg)
        return out

    def test_rewritten_fixtures_load_equal(self):
        results = self.result['pairs']
        self.assertEqual(self.npairs, 3 + 2 * 8 * 3)
        self.assertEqual(len(results), 2 * self.npairs)
        self.assertEqual([r for r in results if r[2] != 'same'], [])

    def test_requests_made_by_the_port(self):
        self.assertEqual(sorted(self.result['created']),
                         ['rich', 'russian'])
        for name, found in sorted(self.result['created'].items()):
            for mod in ('cPickle', 'pickle'):
                with self.subTest(name, module=mod):
                    self.assertIs(found[mod], True)

    def test_8bit_subject_written_by_python2(self):
        # Held by 2.1.39 on Python 2 from messages with raw 8-bit
        # subjects: ISO-8859-1 on a German list, KOI8-R on a Russian one
        # (not UTF-8: it does not decode).
        script = (
            "import cPickle, sys\n"
            "db = {'version': (0, 1), 1: (1, (1795539675.5, "
            "'a@example.com', sys.argv[1].decode('hex'), 'R', "
            "'heldmsg-x-1.pck', {'lang': 'de'}))}\n"
            "sys.stdout.write(cPickle.dumps(db, 1))\n")
        for language, subject, text in (
                ('de', b'Gr\xfc\xdfe', 'Gr\xfc\xdfe'),
                ('ru', RU_SUBJECT.encode('koi8-r'),
                 RU_SUBJECT.encode('koi8-r').decode('utf-8',
                                                    'surrogateescape'))):
            with self.subTest(language):
                environ = dict(os.environ)
                environ.pop('PYTHONPATH', None)
                proc = subprocess.run(
                    [PYTHON2, '-E', '-s', '-c', script, subject.hex()],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env=environ, cwd=self.dir, timeout=60)
                self.assertEqual(proc.returncode, 0, proc.stderr.decode())
                data = proc.stdout
                forms = Storage.RequestForms()
                db = Storage.loads_requests(data, language, forms=forms)
                self.assertEqual(db[1][1][2], text)
                raw = Storage.loads_pickle(data)
                self.assertEqual(typed(stored_requests(db, language, forms)),
                                 typed(raw))
                # By the rules alone too: the same bytes.
                self.assertEqual(typed(stored_requests(db, language)),
                                 typed(raw))

    def test_held_message_read_by_python2(self):
        for name, found in sorted(self.result['created'].items()):
            with self.subTest(name):
                msg = self.created[name][3]
                unixfrom, subject, msgid, payload = found['held']
                self.assertIsNone(unixfrom)
                self.assertEqual(subject.encode('latin-1'),
                                 msg['subject'].encode('ascii',
                                                       'surrogateescape'))
                self.assertEqual(msgid, '<held-%s@example.net>' % name)
                self.assertEqual(payload, 'Body\n')


# =====================================================================
# Archive databases: pipermail.pck, the indexes and the articles

# The charset of the language of each list of the snapshots that has one
# other than English (Russian was KOI8-R before 2.1.19: its bytes read
# as surrogate escapes then, which is just as lossless).
ARCHIVE_CHARSETS = {'rich': 'iso-8859-1', 'russian': 'utf-8'}


def archive_fixtures():
    """[(label, kind, charset, index, data)] for every pipermail.pck
    (kind 'state', index None) and archive index (kind 'index') of the
    snapshots."""
    out = []
    for label, kind, data in fixture_files():
        parts = label.split('/')
        if 'archives' not in parts:
            continue
        if parts[-1] == 'pipermail.pck':
            out.append((label, 'state', 'us-ascii', None, data))
        elif 'database' in parts:
            listname = parts[parts.index('database') - 1]
            out.append((label, 'index',
                        ARCHIVE_CHARSETS.get(listname, 'us-ascii'),
                        parts[-1].rsplit('-', 1)[1], data))
    return out


def article_instance(**state):
    return Storage.Instance('Mailman.Archiver.HyperArch', 'Article', state)


def article_state(**changes):
    """The state of an article as HyperArch.Article.__getstate__() gives
    it in the port, for a message of a German list."""
    state = {
        '__listname': 'u', '_lang': 'de', 'sequence': 0,
        'subject': 'Gr\xfc\xdfe', 'author': '=?utf-8?q?J=C3=B6rg?=',
        'email': 'j at example.com', 'msgid': '1@x',
        '_message_id': '<1@x>', '_in_reply_to': None, '_references': None,
        'in_reply_to': '', 'references': [], 'parentID': None,
        'threadKey': '01673776800.0-', 'date': '01673776800',
        'datestr': 'Sun, 15 Jan 2023 10:00:00 +0000',
        'fromdate': 'Sun Jan 15 10:00:00 2023', 'filename': '000000.html',
        '_last_article_time': 1673776800, 'headers': {}, 'body': [],
        'ctype': 'text/plain; charset=iso-8859-1', 'cenc': '8bit',
        'decoded': {'author': 'J\xf6rg', 'email': 'j at example.com',
                    'subject': 'Gr\xfc\xdfe', 'stripped': 'gr\xfc\xdfe'},
    }
    state.update(changes)
    return state


# What 2.1.39 stores for article_state(): the byte strings in ISO-8859-1.
ARTICLE_RAW = {
    '__listname': b'u', '_lang': b'de', 'sequence': 0,
    'subject': b'Gr\xfc\xdfe', 'author': b'=?utf-8?q?J=C3=B6rg?=',
    'email': b'j at example.com', 'msgid': b'1@x',
    '_message_id': b'<1@x>', '_in_reply_to': None, '_references': None,
    'in_reply_to': b'', 'references': [], 'parentID': None,
    'threadKey': b'01673776800.0-', 'date': b'01673776800',
    'datestr': b'Sun, 15 Jan 2023 10:00:00 +0000',
    'fromdate': b'Sun Jan 15 10:00:00 2023', 'filename': b'000000.html',
    '_last_article_time': 1673776800, 'headers': {}, 'body': [],
    'ctype': b'text/plain; charset=iso-8859-1', 'cenc': b'8bit',
    'decoded': {b'author': 'J\xf6rg', b'email': 'j at example.com',
                b'subject': 'Gr\xfc\xdfe', b'stripped': 'gr\xfc\xdfe'},
}


class ArchiveLoadTest(StorageTestCase):
    def test_fixtures_load_and_are_written_as_read(self):
        counts = {'state': 0, 'index': 0, 'article': 0}
        for label, kind, charset, index, data in archive_fixtures():
            with self.subTest(label):
                counts[kind] += 1
                if kind == 'state':
                    state = Storage.loads_pipermail_state(data)
                    self.assertIsInstance(state['sequence'], int)
                    self.assertIsInstance(state['archives'], list)
                    self.assertEqual([k for k in state if type(k) is not str],
                                     [])
                    self.assertTypedEqual(
                        Storage.loads_pickle(
                            Storage.dumps_pipermail_state(state)),
                        Storage.loads_pickle(data))
                    continue
                forms = Storage.ArchiveIndexForms()
                db = Storage.loads_archive_index(data, charset, index, forms)
                self.assertTypedEqual(
                    Storage.loads_marshal(Storage.dumps_archive_index(
                        db, charset, index, forms)),
                    Storage.loads_marshal(data))
                if index != 'article':
                    for key, value in db.items():
                        self.assertEqual(key[-1], value)
                        self.assertEqual([x for x in key
                                          if type(x) is not str], [])
                    continue
                for msgid, pickled in db.items():
                    counts['article'] += 1
                    state = Storage.loads_article(pickled, charset)
                    self.assertEqual(state['msgid'], msgid)
                    self.assertEqual(state['body'], [])
                    self.assertEqual(
                        [v for v in state['decoded'].values()
                         if type(v) is not str], [])
                    # The rules write what Python 2 stored.
                    self.assertTypedEqual(
                        Storage.loads_pickle(
                            Storage.dumps_article(state, charset)),
                        Storage.loads_pickle(pickled))
        self.assertEqual(counts, {'state': 24, 'index': 240, 'article': 96})

    def test_byte_strings_are_text_in_the_list_charset(self):
        raw = {(u'gr\xfc\xdfe', b'01', b'm\xe9@x'): b'm\xe9@x'}
        data = Storage.dumps_marshal(raw)
        self.assertEqual(
            Storage.loads_archive_index(data, 'iso-8859-1', 'subject'),
            {('gr\xfc\xdfe', '01', 'm\xe9@x'): 'm\xe9@x'})
        self.assertEqual(
            Storage.loads_archive_index(data, 'us-ascii', 'subject'),
            {('gr\xfc\xdfe', '01', 'm\udce9@x'): 'm\udce9@x'})
        # A charset that Python does not know reads as US-ASCII.
        self.assertEqual(
            Storage.loads_archive_index(data, 'no-such', 'subject'),
            {('gr\xfc\xdfe', '01', 'm\udce9@x'): 'm\udce9@x'})
        pickled = Storage.dumps_pickle(article_instance(**ARTICLE_RAW), 0)
        self.assertTypedEqual(Storage.loads_article(pickled, 'iso-8859-1'),
                              article_state())
        # The pickled articles of the article index stay bytes.
        data = Storage.dumps_marshal({b'1@x': pickled})
        self.assertTypedEqual(
            Storage.loads_archive_index(data, 'iso-8859-1', 'article'),
            {'1@x': pickled})

    def test_pipermail_state(self):
        raw = {b'archives': [b'2023-January'], b'sequence': 3,
               b'_volre': {b'month': b'^(?P<year>[0-9]{4,4})$'},
               b'basedir': b'/var/\xe9'}
        state = Storage.loads_pipermail_state(Storage.dumps_pickle(raw, 0))
        self.assertTypedEqual(state, {
            'archives': ['2023-January'], 'sequence': 3,
            '_volre': {'month': '^(?P<year>[0-9]{4,4})$'},
            'basedir': '/var/\udce9'})
        self.assertTypedEqual(
            Storage.loads_pickle(Storage.dumps_pipermail_state(state)), raw)

    def test_keys_sort_as_python2_sorted_them(self):
        # Byte strings by their bytes, whatever their text: in UTF-8 the
        # bytes that do not decode are surrogate escapes, which sort
        # before U+E000 and later, but their bytes sort after all others.
        raw = {(b'\xef\xbc\xa1', b'01', b'a'): b'a',
               (b'\xff', b'01', b'b'): b'b',
               (b'z', b'01', b'c'): b'c',
               (b'z', b'00', b'd'): b'd'}
        forms = Storage.ArchiveIndexForms()
        db = Storage.loads_archive_index(Storage.dumps_marshal(raw), 'utf-8',
                                         'subject', forms)
        order = sorted(db, key=lambda k: Storage.archive_sort_key(
            k, 'utf-8', 'subject', forms))
        self.assertEqual([db[k] for k in order], ['d', 'c', 'a', 'b'])
        # Without the forms the keys are those the port writes: the
        # subject unicode, sorted by its code points (and one with bytes
        # that do not decode cannot be written).
        del db[('\udcff', '01', 'b')]
        order = sorted(db, key=lambda k: Storage.archive_sort_key(
            k, 'utf-8', 'subject'))
        self.assertEqual([db[k] for k in order], ['d', 'c', 'a'])
        self.assertRaises(ValueError, Storage.archive_sort_key,
                          ('\udcff', '01', 'b'), 'utf-8', 'subject')
        # ASCII byte strings and unicode compare as Python 2 compared them.
        self.assertLess(Storage.archive_sort_key(('a', 'b'), 'utf-8', 'date'),
                        Storage.archive_sort_key(('a', 'c'), 'utf-8'))


class SharedValuesTest(StorageTestCase):
    """A string or container that a file refers to many times (a pickle
    writes it once and refers to it again) is converted once and stays
    shared, so that reading the file takes memory in proportion to it.
    (A value 40 levels deep in pairs of itself would otherwise take 2**40
    times the memory; 16 levels keep a failure quick.)"""

    def dag(self, depth=16):
        x = (b'A' * 1000,)
        for i in range(depth):
            x = (x, x)
        return x

    def assertShared(self, value, depth=16):
        for i in range(depth):
            # (assertIs would print 2**16 copies)
            self.assertTrue(value[0] is value[1], 'not shared at level %d'
                            % i)
            value = value[0]
        self.assertEqual(value, ('A' * 1000,))

    def test_archive_state(self):
        data = Storage.dumps_pickle({b'archives': self.dag()}, 1)
        state = Storage.loads_pipermail_state(data)
        self.assertShared(state['archives'])
        self.assertLess(len(Storage.dumps_pipermail_state(state)),
                        2 * len(data))

    def test_article(self):
        raw = Storage.Instance('Mailman.Archiver.HyperArch', 'Article',
                               {'references': self.dag()})
        data = Storage.dumps_pickle(raw, 0)
        state = Storage.loads_article(data, 'us-ascii')
        self.assertShared(state['references'])
        self.assertLess(len(Storage.dumps_article(state, 'us-ascii')),
                        2 * len(data))


class ArchiveCorruptTest(StorageTestCase):
    def assertCorrupt(self, load, *args):
        with self.assertRaises(Storage.CorruptDataError):
            load(*args)

    def test_indexes_mailman_never_stored(self):
        m = Storage.dumps_marshal
        for index, raw in (
                ('date', [b'x']),
                ('date', {b'x': b'y'}),
                ('date', {(b'a', b'b', b'c'): b'c'}),
                ('author', {(b'a', 1, b'c'): b'c'}),
                ('thread', {(b'a', b'b'): 1}),
                ('article', {(b'a',): b'pickle'}),
                ('article', {b'a': u'pickle'}),
                # Python 2 cannot sort these either.
                ('author', {(u'\xe9', b'1', b'a'): b'a',
                            (b'\xe9', b'1', b'a'): b'a'}),
                (None, {b'a': [b'x', 1.5, {b'k': (None, True)}],
                        b'b': Storage.Instance('Mailman.UserDesc',
                                               'UserDesc', {})})):
            with self.subTest(index=index, raw=raw):
                try:
                    data = m(raw)
                except TypeError:
                    data = Storage.dumps_pickle(raw, 1)
                self.assertCorrupt(Storage.loads_archive_index, data,
                                   'iso-8859-1', index)
        self.assertCorrupt(Storage.loads_archive_index, b'', 'us-ascii')

    def test_articles_mailman_never_stored(self):
        p = lambda v: Storage.dumps_pickle(v, 0)
        for raw in ({b'msgid': b'x'},
                    Storage.Instance('Mailman.UserDesc', 'UserDesc', {}),
                    article_instance(msgid=Storage.Instance(
                        'Mailman.UserDesc', 'UserDesc', {}))):
            with self.subTest(raw=raw):
                self.assertCorrupt(Storage.loads_article, p(raw), 'us-ascii')
        # An article whose state is not a dict.
        self.assertCorrupt(Storage.loads_article,
                           b'(iMailman.Archiver.HyperArch\nArticle\np0\n'
                           b'(lp1\nI1\nab.', 'us-ascii')
        self.assertCorrupt(Storage.loads_article,
                           b'cMailman.MailList\nMailList\n.', 'us-ascii')

    def test_states_mailman_never_stored(self):
        p = lambda v: Storage.dumps_pickle(v, 0)
        for raw in ([b'x'], {1: b'x'}, {b'a': article_instance()}):
            with self.subTest(raw=raw):
                self.assertCorrupt(Storage.loads_pipermail_state, p(raw))


class ArchiveDumpTest(StorageTestCase):
    def test_article_written_as_python2_stores_it(self):
        data = Storage.dumps_article(article_state(), 'iso-8859-1')
        self.assertEqual(protocol_of(data), 0)
        self.assertTypedEqual(Storage.loads_pickle(data),
                              article_instance(**ARTICLE_RAW))
        # Surrogate escapes are the bytes they stand for; a list without a
        # name has None.
        state = article_state(subject='Gr\udcfc\udcdfe', __listname=None)
        raw = Storage.loads_pickle(Storage.dumps_article(state, 'us-ascii'))
        self.assertEqual(raw.state['subject'], b'Gr\xfc\xdfe')
        self.assertIsNone(raw.state['__listname'])

    def test_articles_python2_could_not_store(self):
        for state, exc in (
                (article_state(subject='€'), ValueError),
                (article_state(decoded={'subject': 'x\udcfc'}), ValueError),
                (article_state(decoded=['x']), TypeError),
                (article_state(prev=object()), TypeError),
                ({1: 'x'}, TypeError),
                ({'\xe9': 'x'}, TypeError),
                ([], TypeError)):
            with self.subTest(state=state):
                self.assertRaises(exc, Storage.dumps_article, state,
                                  'iso-8859-1')

    def test_new_keys_written_as_2_1_39_stores_them(self):
        db = {('j\xf6rg', '01', 'm\udce9@x'): 'm\udce9@x'}
        raw = Storage.loads_marshal(Storage.dumps_archive_index(
            db, 'iso-8859-1', 'author'))
        self.assertTypedEqual(raw, {(u'j\xf6rg', b'01', b'm\xe9@x'):
                                    b'm\xe9@x'})
        raw = Storage.loads_marshal(Storage.dumps_archive_index(
            {('01', 'm@x'): 'm@x'}, 'us-ascii', 'date'))
        self.assertTypedEqual(raw, {(b'01', b'm@x'): b'm@x'})
        raw = Storage.loads_marshal(Storage.dumps_archive_index(
            {'m@x': b'pickle'}, 'us-ascii', 'article'))
        self.assertTypedEqual(raw, {b'm@x': b'pickle'})

    def test_byte_string_first_items(self):
        # pipermail's keys of an article without decoded author or
        # subject, which 2.1.39 stores as byte strings.
        key = (Storage.ByteString(', '), '01', 'm@x')
        raw = Storage.loads_marshal(Storage.dumps_archive_index(
            {key: 'm@x'}, 'us-ascii', 'author'))
        self.assertTypedEqual(raw, {(b', ', b'01', b'm@x'): b'm@x'})
        self.assertEqual(Storage.archive_sort_key(key, 'us-ascii', 'author'),
                         (', ', '01', 'm@x'))

    def test_changed_values_of_read_keys_are_written_by_the_rules(self):
        raw = {(u'j\xf6rg', b'01', b'm@x'): b'm@x'}
        forms = Storage.ArchiveIndexForms()
        db = Storage.loads_archive_index(Storage.dumps_marshal(raw),
                                         'us-ascii', 'author', forms)
        db[('j\xf6rg', '01', 'm@x')] = 'n@x'
        db[('neu', '02', 'n@x')] = 'n@x'
        self.assertTypedEqual(
            Storage.loads_marshal(Storage.dumps_archive_index(
                db, 'us-ascii', 'author', forms)),
            {(u'j\xf6rg', b'01', b'm@x'): b'n@x',
             (u'neu', b'02', b'n@x'): b'n@x'})

    def test_indexes_python2_could_not_store(self):
        for db, index, exc in (
                ({('€', 'm@x'): 'm@x'}, 'date', ValueError),
                ({('a\udcfc', '1', 'm@x'): 'm@x'}, 'subject', ValueError),
                ({('a', 'm@x'): 'm@x'}, 'subject', TypeError),
                ({'m@x': 'pickle'}, 'article', TypeError),
                ({('a', 'm@x'): b'm@x'}, 'date', TypeError),
                ({('a', 'm@x'): object()}, None, TypeError),
                ([], 'date', TypeError)):
            with self.subTest(db=db, index=index):
                self.assertRaises(exc, Storage.dumps_archive_index, db,
                                  'iso-8859-1', index)

    def test_states_python2_could_not_store(self):
        for state, exc in (({'a': '\xe9'}, ValueError),
                           ({'a': object()}, TypeError),
                           ({1: 'a'}, TypeError), ([], TypeError)):
            with self.subTest(state=state):
                self.assertRaises(exc, Storage.dumps_pipermail_state, state)


ARCHIVE_PY2_HELPER = r'''
import cPickle, json, marshal, pickle, sys, types

class StubModule(types.ModuleType):
    pass

def stub(module, name):
    parts = module.split('.')
    for i in range(1, len(parts) + 1):
        prefix = '.'.join(parts[:i])
        if prefix not in sys.modules:
            sys.modules[prefix] = StubModule(prefix)
            if i > 1:
                setattr(sys.modules['.'.join(parts[:i - 1])], parts[i - 1],
                        sys.modules[prefix])
    setattr(sys.modules[module], name,
            types.ClassType(name, (), {'__module__': module}))

def inst(module, name, state):
    return types.InstanceType(getattr(sys.modules[module], name), state)

def norm(v):
    t = type(v)
    if t is types.InstanceType:
        return ('inst', v.__class__.__module__, v.__class__.__name__,
                norm(v.__dict__))
    if t is dict:
        return ('dict', sorted((norm(k), norm(x)) for k, x in v.items()))
    if t in (list, tuple):
        return (t.__name__, [norm(x) for x in v])
    if t is float:
        return ('float', repr(v))
    return (t.__name__, v)

def load(kind, data, mod):
    # an index (its articles loaded too), an article or a state
    if kind in ('index', 'article index'):
        d = marshal.loads(data)
        if kind == 'article index':
            d = dict((k, mod.loads(v)) for k, v in d.items())
        return d
    return mod.loads(data)

def outcome(kind, path, mod, expected):
    try:
        got = norm(load(kind, open(path, 'rb').read(), mod))
    except Exception, e:
        return 'cannot load: %s: %s' % (e.__class__.__name__, e)
    return got == expected and 'same' or repr(got)[:300]

stub('Mailman.Archiver.HyperArch', 'Article')
job = json.load(open(sys.argv[1]))
result = {'pairs': [], 'cases': [], 'orders': []}
for label, kind, orig, new in job['pairs']:
    for mod in (cPickle, pickle):
        expected = norm(load(kind, open(orig, 'rb').read(), mod))
        result['pairs'].append([label, mod.__name__,
                                outcome(kind, new, mod, expected)])
for label, kind, src, path in job['cases']:
    for mod in (cPickle, pickle):
        result['cases'].append([label, mod.__name__,
                                outcome(kind, path, mod, norm(eval(src)))])
for label, path in job['orders']:
    d = marshal.load(open(path, 'rb'))
    # the msgids: the values, or the keys of an article index
    result['orders'].append([label, [label.endswith('-article') and k
                                     or d[k] for k in sorted(d)]])
json.dump(result, sys.stdout)
'''


def run_archive_python2(testcase, workdir, job):
    """Run ARCHIVE_PY2_HELPER on job in workdir; return its result.

    job has 'pairs' [(label, kind, original file, rewritten file)],
    'cases' [(label, kind, Python 2 source of the value, file)] and
    'orders' [(label, index file)]; kind is 'index', 'article index'
    (its values loaded as pickles too), 'article' or 'state'.  Python 2
    loads each file with cPickle and pickle and compares the values (for
    'orders': gives the values in the order of its sorted keys, the keys
    if the label ends with '-article')."""
    jobfile = os.path.join(workdir, 'archive-job.json')
    with open(jobfile, 'w') as fp:
        json.dump(job, fp)
    helper = os.path.join(workdir, 'archive-helper.py')
    with open(helper, 'w') as fp:
        fp.write(ARCHIVE_PY2_HELPER)
    environ = dict(os.environ)
    environ.pop('PYTHONPATH', None)
    proc = subprocess.run([PYTHON2, '-E', '-s', helper, jobfile],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env=environ, cwd=workdir, timeout=600)
    if proc.returncode:
        raise AssertionError('python2 failed:\n%s' % proc.stderr.decode())
    return json.loads(proc.stdout.decode())


def py2_key_order(db, charset, index, forms=None):
    """The values of an index in the order of archive_sort_key()."""
    return [db[k] for k in sorted(db, key=lambda k: Storage.archive_sort_key(
        k, charset, index, forms))]


@unittest.skipUnless(os.path.exists(PYTHON2), 'no %s' % PYTHON2)
class ArchivePython2Test(StorageTestCase):
    """Python 2.7 loads what the port writes for the archives of the
    snapshots (every index, every article, every pipermail.pck) as it
    loads the originals, and what the rules write for new values as the
    values 2.1.39 stores; and it sorts the keys of every index as
    archive_sort_key() does.  (The Python 2 here is a narrow build:
    unicode beyond U+FFFF, which it sorts by UTF-16 code units, is left
    out of the comparison of orders.)"""

    @classmethod
    def setUpClass(cls):
        StorageTestCase.setUpClass()
        cls.dir = tempfile.mkdtemp()
        try:
            cls.prepare()
        except BaseException:
            shutil.rmtree(cls.dir)
            raise

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir)

    @classmethod
    def write(cls, name, data):
        path = os.path.join(cls.dir, name)
        with open(path, 'wb') as fp:
            fp.write(data)
        return path

    @classmethod
    def prepare(cls):
        job = {'pairs': [], 'cases': [], 'orders': []}
        cls.orders = {}
        for i, (label, kind, charset, index, data) in enumerate(
                archive_fixtures()):
            orig = cls.write('orig%d' % i, data)
            if kind == 'state':
                new = Storage.dumps_pipermail_state(
                    Storage.loads_pipermail_state(data))
            else:
                forms = Storage.ArchiveIndexForms()
                db = Storage.loads_archive_index(data, charset, index, forms)
                if index == 'article':
                    # Each article written again by the rules.
                    kind = 'article index'
                    db = {k: Storage.dumps_article(
                        Storage.loads_article(v, charset), charset)
                        for k, v in db.items()}
                else:
                    cls.orders[label] = py2_key_order(db, charset, index,
                                                      forms)
                    job['orders'].append((label, orig))
                new = Storage.dumps_archive_index(db, charset, index, forms)
            job['pairs'].append((label, kind, orig,
                                 cls.write('new%d' % i, new)))
        cls.npairs = len(job['pairs'])
        # New values, written by the rules.
        path = cls.write('article', Storage.dumps_article(article_state(),
                                                          'iso-8859-1'))
        job['cases'].append(('article', 'article',
                             py2_source(article_instance(**ARTICLE_RAW)),
                             path))
        state = {'archives': ['2023-January'], 'sequence': 1,
                 'basedir': '/var/arch/\udce9', 'update_TOC': 0,
                 '_volre': {'year': '^(?P<year>[0-9]{4,4})$'}}
        path = cls.write('state', Storage.dumps_pipermail_state(state))
        job['cases'].append(('state', 'state', py2_source(
            {b'archives': [b'2023-January'], b'sequence': 1,
             b'basedir': b'/var/arch/\xe9', b'update_TOC': 0,
             b'_volre': {b'year': b'^(?P<year>[0-9]{4,4})$'}}), path))
        # No character beyond U+FFFF: /usr/bin/python2 is a narrow build,
        # which sorts those by their UTF-16 code units, below U+E000 to
        # U+FFFF; a wide build (as most installations ran) sorts by code
        # point, as archive_sort_key() does.
        names = ['zed', 'Zed', '\xe9mile', '\xc4rger', '中文',
                 'Ａ', 'a b', '']
        db = {(name, '0%d' % i, 'm%d@x' % i): 'm%d@x' % i
              for i, name in enumerate(names)}
        db[('\xe9mile', '00', 'm9@x')] = 'm9@x'
        path = cls.write('author', Storage.dumps_archive_index(
            db, 'iso-8859-1', 'author'))
        job['cases'].append(('author', 'index', py2_source(
            {(k[0], k[1].encode(), k[2].encode()): v.encode()
             for k, v in db.items()}), path))
        cls.orders['author'] = py2_key_order(db, 'iso-8859-1', 'author')
        job['orders'].append(('author', path))
        cls.result = run_archive_python2(cls, cls.dir, job)

    def test_rewritten_fixtures_load_equal(self):
        results = self.result['pairs']
        self.assertEqual(self.npairs, 24 + 240)
        self.assertEqual(len(results), 2 * self.npairs)
        self.assertEqual([r for r in results if r[2] != 'same'], [])

    def test_new_values_load_as_python2_values(self):
        self.assertEqual(self.result['cases'],
                         [[label, mod, 'same']
                          for label in ('article', 'state', 'author')
                          for mod in ('cPickle', 'pickle')])

    def test_keys_sorted_as_python2_sorts_them(self):
        self.assertEqual(len(self.result['orders']), 24 * 8 + 1)
        for label, values in self.result['orders']:
            with self.subTest(label):
                self.assertEqual(values, self.orders[label])


class Python2ReprTest(StorageTestCase):
    """py2repr(), py2str() and load_objects(), which the commands of
    bin/ use to show stored data as Python 2 showed it."""

    def test_py2repr(self):
        self.assertEqual(Storage.py2repr(b"it's \xe9"), '"it\'s \\xe9"')
        self.assertEqual(Storage.py2repr('caf\xe9 €'),
                         "u'caf\\xe9 \\u20ac'")
        self.assertEqual(Storage.py2repr((b'a',)), "('a',)")
        self.assertEqual(Storage.py2repr([1, (None, True), 1.5]),
                         '[1, (None, True), 1.5]')
        # Items sorted as Python 2 sorts them: None, numbers, strings.
        self.assertEqual(Storage.py2repr({b'c': 1, 2: b'x', None: 0,
                                          'b': [], b'a': 3}),
                         "{None: 0, 2: 'x', 'a': 3, u'b': [], 'c': 1}")
        self.assertEqual(Storage.py2repr(2**64), '18446744073709551616L')
        self.assertEqual(Storage.py2repr(Storage.Instance(
            'Mailman.Bouncer', '_BounceInfo', {'member': b'a@example.com',
                                               'score': 1.0})).split(
            '\n')[:2], ['<bounce info for member a@example.com',
                        '        current score: 1.0'])

    def test_py2str(self):
        self.assertEqual(Storage.py2str(b'caf\xe9'), 'caf\udce9')
        self.assertEqual(Storage.py2str('caf\xe9'), 'caf\xe9')
        self.assertEqual(Storage.py2str(1e20), '1e+20')
        self.assertEqual(Storage.py2str(3.0), '3.0')
        self.assertEqual(Storage.py2str([b'a']), "['a']")

    def test_load_objects(self):
        self.assertEqual(Storage.load_objects(io.BytesIO(b''), marshal=True),
                         [])
        self.assertEqual(Storage.load_objects(io.BytesIO(
            Storage.dumps_marshal({b'k': 1})), marshal=True), [{b'k': 1}])
        self.assertEqual(list(Storage.load_objects(io.BytesIO(
            Storage.dumps_pickle(1, 1) + Storage.dumps_pickle(b'x', 1)))),
            [1, b'x'])
        from Mailman import Message
        msg = Message.message_from_bytes(b'Subject: s\n\nbody\n')
        objects = Storage.load_objects(io.BytesIO(
            Storage.dumps_queue_message(msg) +
            Storage.dumps_queue_metadata({'listname': 'test'})))
        self.assertEqual(len(objects), 2)
        self.assertEqual(objects[0]['subject'], 's')
        self.assertEqual(objects[1][b'listname'], b'test')
