# -*- coding: utf-8 -*-
"""Mailman.Pending (the confirmation database) and Mailman.UserDesc.

The database is a pickle in the list directory, in the format of
Mailman 2.1 on Python 2.  Strings in records are byte strings there:
the port holds them as text whose 8-bit bytes are surrogate escapes,
and refuses other non-ASCII text; the fullname of a UserDesc is stored
as unicode.
"""
from __future__ import print_function

import hashlib
import os
import pickle
import re
import shutil
import time
import unittest

from mmtest import env
from unit.base import UnitTestCase

JOERG_UTF8 = b'J\xc3\xb6rg'
JOERG_LATIN1 = b'J\xf6rg'
JOERG_TEXT = u'J\xf6rg'
# The bytes above as the port holds them when they did not decode.
JOERG_ESCAPED_UTF8 = JOERG_UTF8.decode('ascii', 'surrogateescape')
JOERG_ESCAPED_LATIN1 = JOERG_LATIN1.decode('ascii', 'surrogateescape')


class FakeTime(object):
    """Stands in for the time module of Mailman.Pending."""
    offset = 0

    def time(self):
        return time.time() + self.offset

    def process_time(self):
        return time.process_time()


class PendingTestCase(UnitTestCase):
    def setUp(self):
        UnitTestCase.setUp(self)
        from Mailman import Pending, UserDesc, mm_cfg
        self.Pending = Pending
        self.UserDesc = UserDesc
        self.mm_cfg = mm_cfg
        self.mlist = self.reopen_list(self.make_list())
        self.clock = FakeTime()
        self.patch(Pending, 'time', self.clock)

    def pending_file(self):
        return os.path.join(self.mlist.fullpath(), 'pending.pck')

    def load_db(self):
        with open(self.pending_file(), 'rb') as fp:
            return pickle.load(fp)


class RoundTripTest(PendingTestCase):
    def test_new_returns_a_hex_cookie(self):
        cookie = self.mlist.pend_new(self.Pending.SUBSCRIPTION, 'x')
        self.assertIsInstance(cookie, str)
        self.assertTrue(re.match('^[0-9a-f]{40}$', cookie), cookie)

    def test_cookies_are_unique(self):
        cookies = set(self.mlist.pend_new(self.Pending.HELD_MESSAGE, i)
                      for i in range(20))
        self.assertEqual(len(cookies), 20)

    def test_confirm_returns_the_operation_and_content(self):
        cookie = self.mlist.pend_new(self.Pending.HELD_MESSAGE, 42, 'abc')
        self.assertEqual(self.mlist.pend_confirm(cookie),
                         ('H', 42, 'abc'))

    def test_confirm_removes_the_record(self):
        cookie = self.mlist.pend_new(self.Pending.HELD_MESSAGE, 1)
        self.assertIsNotNone(self.mlist.pend_confirm(cookie))
        self.assertIsNone(self.mlist.pend_confirm(cookie))
        db = self.load_db()
        self.assertNotIn(cookie, db)
        self.assertNotIn(cookie, db['evictions'])

    def test_confirm_without_expunge_keeps_the_record(self):
        cookie = self.mlist.pend_new(self.Pending.RE_ENABLE, 'a@example.com')
        self.assertEqual(self.mlist.pend_confirm(cookie, expunge=False),
                         ('E', 'a@example.com'))
        self.assertEqual(self.mlist.pend_confirm(cookie),
                         ('E', 'a@example.com'))

    def test_unknown_cookie(self):
        self.assertIsNone(self.mlist.pend_confirm('0' * 40))
        self.assertIsNone(self.mlist.pend_confirm('0' * 40, expunge=False))

    def test_every_record_type(self):
        for op in 'SUCHEP':
            cookie = self.mlist.pend_new(op, 'v')
            self.assertEqual(self.mlist.pend_confirm(cookie), (op, 'v'))

    def test_unknown_record_type_is_refused(self):
        self.assertRaises(AssertionError, self.mlist.pend_new, 'Z', 'v')

    def test_the_list_must_be_locked_to_change_the_database(self):
        cookie = self.mlist.pend_new(self.Pending.HELD_MESSAGE, 1)
        self.mlist.Unlock()
        self.assertRaises(AssertionError, self.mlist.pend_new, 'H', 1)
        self.assertRaises(AssertionError, self.mlist.pend_confirm, cookie)
        # Reading without removing needs no lock.
        self.assertEqual(self.mlist.pend_confirm(cookie, expunge=False),
                         ('H', 1))

    def test_database_file_has_a_version_and_eviction_times(self):
        before = time.time()
        cookie = self.mlist.pend_new(self.Pending.HELD_MESSAGE, 1)
        db = self.load_db()
        self.assertEqual(db['version'],
                         self.mm_cfg.PENDING_FILE_SCHEMA_VERSION)
        life = self.mm_cfg.PENDING_REQUEST_LIFE
        self.assertTrue(before + life <= db['evictions'][cookie]
                        <= time.time() + life)
        self.assertEqual(oct(os.stat(self.pending_file()).st_mode & 0o777),
                         oct(0o660))


class NonAsciiContentTest(PendingTestCase):
    def raw_record(self, cookie):
        from Mailman import Storage
        with open(self.pending_file(), 'rb') as fp:
            return Storage.load_pickle(fp)[cookie.encode('ascii')]

    def test_8bit_bytes_round_trip_as_surrogate_escapes(self):
        content = (JOERG_ESCAPED_UTF8, JOERG_ESCAPED_LATIN1)
        cookie = self.mlist.pend_new(self.Pending.HELD_MESSAGE, *content)
        # Stored as the byte strings Python 2 had.
        self.assertEqual(self.raw_record(cookie),
                         (b'H', JOERG_UTF8, JOERG_LATIN1))
        self.assertEqual(self.mlist.pend_confirm(cookie), ('H',) + content)

    def test_non_ascii_text_is_refused_where_bytes_are_stored(self):
        with self.assertRaisesRegex(ValueError, r'H\[1\]'):
            self.mlist.pend_new(self.Pending.HELD_MESSAGE, JOERG_TEXT)
        self.assertFalse(os.path.exists(self.pending_file()))

    def test_a_user_description_round_trips(self):
        for name, stored in ((JOERG_TEXT, JOERG_TEXT),
                             (JOERG_ESCAPED_LATIN1, JOERG_LATIN1)):
            ud = self.UserDesc.UserDesc('j@example.com', name, 'p\udce4ss',
                                        1, 'de')
            cookie = self.mlist.pend_new(self.Pending.SUBSCRIPTION, ud)
            # A fullname as text is unicode in the file, one with bytes
            # that did not decode the byte string; the 8-bit password is
            # the byte string it stands for.
            state = self.raw_record(cookie)[1].state
            self.assertEqual(state['fullname'], stored)
            self.assertIs(type(state['fullname']), type(stored))
            self.assertEqual(state['password'], b'p\xe4ss')
            op, back = self.mlist.pend_confirm(cookie)
            self.assertEqual(op, 'S')
            self.assertEqual(back.address, 'j@example.com')
            self.assertEqual(back.fullname, name)
            self.assertEqual((back.password, back.digest, back.language),
                             ('p\udce4ss', 1, 'de'))

    def test_non_ascii_content_survives_a_second_load(self):
        ud = self.UserDesc.UserDesc('j@example.com', JOERG_TEXT, 'pw', 0,
                                    'de')
        cookie = self.mlist.pend_new(self.Pending.SUBSCRIPTION, ud)
        other = self.mlist.pend_new(self.Pending.HELD_MESSAGE,
                                    JOERG_ESCAPED_UTF8)
        # Saving for the second record rewrote the file: the first is
        # still readable, without removing it.
        op, back = self.mlist.pend_confirm(cookie, expunge=False)
        self.assertEqual(back.fullname, JOERG_TEXT)
        self.assertEqual(self.mlist.pend_confirm(other),
                         ('H', JOERG_ESCAPED_UTF8))

    def test_list_instance_reads_the_database_of_another(self):
        ud = self.UserDesc.UserDesc('j@example.com', JOERG_TEXT, 'pw', 0,
                                    'de')
        cookie = self.mlist.pend_new(self.Pending.SUBSCRIPTION, ud)
        again = self.reopen_list(self.mlist)
        op, back = again.pend_confirm(cookie)
        self.assertEqual((op, back.fullname), ('S', JOERG_TEXT))


class ExpiryTest(PendingTestCase):
    def test_entry_of_negative_lifetime_is_gone_at_once(self):
        cookie = self.mlist.pend_new(self.Pending.HELD_MESSAGE, 1,
                                     lifetime=-1)
        self.assertIsNone(self.mlist.pend_confirm(cookie))

    def test_stale_entries_are_dropped_on_the_next_save(self):
        old = self.mlist.pend_new(self.Pending.HELD_MESSAGE, 'old',
                                  lifetime=60)
        fresh = self.mlist.pend_new(self.Pending.HELD_MESSAGE, 'fresh',
                                    lifetime=3600)
        self.assertIn(old, self.load_db())
        self.clock.offset = 120
        # Not removed by reading, only when the database is saved again.
        self.assertEqual(self.mlist.pend_confirm(old, expunge=False),
                         ('H', 'old'))
        newest = self.mlist.pend_new(self.Pending.HELD_MESSAGE, 'newest')
        db = self.load_db()
        self.assertNotIn(old, db)
        self.assertNotIn(old, db['evictions'])
        self.assertIn(fresh, db)
        self.assertIn(newest, db)
        self.assertIsNone(self.mlist.pend_confirm(old))

    def test_default_lifetime_is_the_configured_one(self):
        self.patch(self.mm_cfg, 'PENDING_REQUEST_LIFE', 100)
        cookie = self.mlist.pend_new(self.Pending.HELD_MESSAGE, 1)
        self.clock.offset = 50
        self.mlist.pend_new(self.Pending.HELD_MESSAGE, 2)
        self.assertIn(cookie, self.load_db())
        self.clock.offset = 150
        self.mlist.pend_new(self.Pending.HELD_MESSAGE, 3)
        self.assertNotIn(cookie, self.load_db())

    def test_repend_replaces_the_data_and_the_lifetime(self):
        cookie = self.mlist.pend_new(self.Pending.HELD_MESSAGE, 1,
                                     lifetime=60)
        self.mlist.pend_repend(cookie, ('H', 'replaced'), lifetime=3600)
        self.clock.offset = 120
        self.mlist.pend_new(self.Pending.HELD_MESSAGE, 2)
        self.assertEqual(self.mlist.pend_confirm(cookie),
                         ('H', 'replaced'))


class StoredDataTest(PendingTestCase):
    """The database is the file of Mailman 2.1 on Python 2."""

    def storage(self):
        from Mailman import Storage
        return Storage

    def test_cookie_is_the_sha1_of_the_seed(self):
        class Fixed(object):
            def time(self):
                return 1000.5

            def process_time(self):
                return 3.125

        class Random(object):
            def random(self):
                return 0.25

        self.patch(self.Pending, 'time', Fixed())
        self.patch(self.Pending, 'random', Random())
        cookie = self.mlist.pend_new(self.Pending.HELD_MESSAGE, 1)
        # 0.25 + 1000.5 % 1.0 + 3.125 % 1.0
        self.assertEqual(cookie, hashlib.sha1(b'0.875').hexdigest())

    def test_database_of_python2_is_read(self):
        src = os.path.join(env.SRC, 'tests', 'fixtures', 'oldfmt',
                           'pending.pck')
        shutil.copy(src, self.pending_file())
        op, ud = self.mlist.pend_confirm(
            '63281777d895fb2afb06a66f789a8f64dee36786', expunge=False)
        self.assertEqual(op, 'S')
        self.assertEqual(
            (ud.address, ud.fullname, ud.password, ud.digest, ud.language),
            ('alice@example.com', 'Alice Old', 'alicepw', 1, 'en'))
        # Saving keeps the records that are not touched as they were,
        # here after the stale ones (all of them, from 2004) are gone.
        cookie = self.mlist.pend_new(self.Pending.UNSUBSCRIPTION,
                                     'a@example.com')
        self.assertEqual(sorted(self.load_db()),
                         sorted([cookie, 'evictions', 'version']))

    def test_written_as_python2_stores_it(self):
        Storage = self.storage()
        ud = self.UserDesc.UserDesc('j@example.com', JOERG_TEXT, 'secret', 0,
                                    'de')
        cookie = self.mlist.pend_new(self.Pending.SUBSCRIPTION, ud)
        with open(self.pending_file(), 'rb') as fp:
            data = fp.read()
        self.assertTrue(data.startswith(b'(dp'), data[:20])
        raw = Storage.loads_pickle(data)
        self.assertEqual(raw[cookie.encode()][0], b'S')
        self.assertEqual(raw[cookie.encode()][1].state, {
            'address': b'j@example.com', 'fullname': JOERG_TEXT,
            'password': b'secret', 'digest': 0, 'language': b'de'})
        self.assertEqual(raw[b'version'], 2)

    def test_password_python2_could_not_store_is_refused(self):
        cookie = self.mlist.pend_new(self.Pending.HELD_MESSAGE, 1)
        with open(self.pending_file(), 'rb') as fp:
            before = fp.read()
        ud = self.UserDesc.UserDesc('j@example.com', JOERG_TEXT,
                                    u'p\xe4ss', 0, 'de')
        with self.assertRaisesRegex(ValueError, 'password') as cm:
            self.mlist.pend_new(self.Pending.SUBSCRIPTION, ud)
        self.assertNotIn(u'p\xe4ss', str(cm.exception))
        with open(self.pending_file(), 'rb') as fp:
            self.assertEqual(fp.read(), before)
        self.assertEqual(sorted(os.listdir(self.mlist.fullpath())),
                         sorted(n for n in os.listdir(self.mlist.fullpath())
                                if '.tmp.' not in n))
        self.assertEqual(self.mlist.pend_confirm(cookie), ('H', 1))

    def test_corrupt_database_raises(self):
        Storage = self.storage()
        with open(self.pending_file(), 'wb') as fp:
            fp.write(b'(dp0\nS\'trunc')
        self.assertRaises(Storage.CorruptDataError, self.mlist.pend_confirm,
                          '0' * 40, expunge=False)
        self.assertRaises(Storage.CorruptDataError, self.mlist.pend_new,
                          self.Pending.HELD_MESSAGE, 1)


class UserDescTest(UnitTestCase):
    def setUp(self):
        UnitTestCase.setUp(self)
        from Mailman.UserDesc import UserDesc
        self.UserDesc = UserDesc

    def test_only_given_attributes_are_set(self):
        ud = self.UserDesc(address='a@example.com', lang='de')
        self.assertEqual(ud.address, 'a@example.com')
        self.assertEqual(ud.language, 'de')
        for attr in ('fullname', 'password', 'digest'):
            self.assertFalse(hasattr(ud, attr), attr)

    def test_digest_zero_is_kept(self):
        self.assertEqual(self.UserDesc(digest=0).digest, 0)

    def test_inplace_add_overrides_with_the_attributes_that_are_set(self):
        ud = self.UserDesc('a@example.com', JOERG_TEXT, 'pw', 0, 'en')
        ud += self.UserDesc(fullname=JOERG_UTF8, lang='ja')
        self.assertEqual(ud.address, 'a@example.com')
        self.assertEqual(ud.fullname, JOERG_UTF8)
        self.assertEqual((ud.password, ud.digest, ud.language),
                         ('pw', 0, 'ja'))

    def test_repr_is_ascii_for_text_names(self):
        ud = self.UserDesc('a@example.com', JOERG_TEXT, u'p\xe4ss', 1, 'de')
        res = repr(ud)
        self.assertEqual(
            res, '<UserDesc a@example.com (J?rg) [p?ss] [digest? yes] [de]>')
        self.assertIsInstance(res, str)

    def test_repr_shows_bytes_that_did_not_decode_as_ascii(self):
        ud = self.UserDesc('a@example.com', JOERG_ESCAPED_UTF8,
                           'p\udce4ss', 0, 'de')
        self.assertEqual(
            repr(ud),
            '<UserDesc a@example.com (J??rg) [p?ss] [digest? no] [de]>')

    def test_repr_of_an_empty_description(self):
        self.assertEqual(
            repr(self.UserDesc()),
            '<UserDesc n/a (n/a) [n/a] [digest? n/a] [n/a]>')


if __name__ == '__main__':
    unittest.main()
