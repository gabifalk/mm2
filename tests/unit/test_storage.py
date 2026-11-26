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
