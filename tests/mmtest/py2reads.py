# -*- coding: utf-8 -*-
"""The data of the actions of tests/e2e/test_python2_reads.py, the input
as the entry points receive it, and callables for ``bin/withlist -l -r
mmtest.py2reads.<name> <list> ...``.

The test plays the actions in two installations: in the Mailman under
test (Python 3) and in Mailman 2.1.39 (Python 2.7, built by
mmtest.oldmailman), on lists of the same name, so that 2.1.39 shows what
it stores for the same actions.  Each action goes through Mailman's own
entry point with the same input: the CGIs get the form fields as a
browser sends them (the bytes of the page's charset), bin/add_members,
bin/config_list and bin/inject the bytes of their input files, and the
queue runners the messages bin/inject queues.

The check (``dump``) runs in 2.1.39 only.  It reads every file with
2.1.39's own code (cPickle and the MailList, Pending, ListAdmin and
Switchboard code) and writes one JSON line per value: its path, its
Python 2 type and its repr().

Mailman is imported inside the functions only, and the module is
written for both Pythons.
"""
from __future__ import print_function

DOMAIN = 'localhost.localdomain'
OWNER = 'owner@example.com'
LIST_PASSWORD = 'listpass'
LISTS = {'rtde': 'de', 'rtru': 'ru'}
# The charsets of the lists' languages in 2.1.39 and today.
CHARSET = {'rtde': 'iso-8859-1', 'rtru': 'utf-8'}

# bin/config_list -i, from a file in the list's charset.
SETTINGS = {
    'rtde': [
        ('description', u'Liste für Übergänge'),
        ('info', u'Hier schreibt man Umlaute: äöüß ÄÖÜ.\nZweite Zeile.'),
        ('subject_prefix', u'[Grüße] '),
        ('welcome_msg', u'Schön, dass Sie da sind.'),
    ],
    'rtru': [
        ('description', u'Русский список рассылки'),
        ('info', u'Здесь обсуждают всё по-русски.\nВторая строка.'),
        ('subject_prefix', u'[Рус] '),
        ('welcome_msg', u'Добро пожаловать в рассылку!'),
    ],
}

# The passwords page of the admin CGI: (list password, moderator).
ADMIN_PASSWORDS = {
    'rtde': (u'Geheimnis-ä', u'Moderatör'),
    'rtru': (u'пароль-владельца', u'модератор'),
}

# The subscribe CGI, confirmed with the confirm CGI:
# (address, full name, password, digest, language).
WEB_MEMBERS = {
    'rtde': [
        ('anna@example.de', u'Anna Bäcker', u'Pässwort', 0, 'de'),
        ('Dora@Example.DE', u'Dóra Dürr', u'dora-pw', 1, 'en'),
    ],
    'rtru': [
        ('ivanov@example.ru', u'Иван Иванов', u'пароль', 1, 'ru'),
        ('John@Example.COM', u'John Smith', u'john-pw', 0, 'en'),
    ],
}

# bin/add_members: (address, full name, digest).
CLI_MEMBERS = {
    'rtde': [
        ('Joerg.Gross@Example.DE', u'Jörg Groß', 0),
        ('carol@example.de', u'Carol Müller', 1),
    ],
    'rtru': [
        ('smirnov@example.ru', u'Сергей Смирнов', 0),
        ('kuznetsova@example.ru', u'Ольга Кузнецова', 1),
    ],
}

# The subscribe CGI, left waiting for the moderator (subscribe_policy
# 2) and for the confirmation (subscribe_policy 1): (address, full
# name, password).
HELD_SUBSCRIPTION = {
    'rtde': ('helene@example.de', u'Hélène Faß', u'Gehëim'),
    'rtru': ('olga@example.ru', u'Ольга Петрова', u'секрет'),
}
PENDING_SUBSCRIPTION = {
    'rtde': ('penelope@example.de', u'Penélope Weiß', u'Wärten'),
    'rtru': ('pavel@example.ru', u'Павел Ждущий', u'ждать'),
}

# Bounces, which BounceRunner registers: a member with a score, and one
# whose score reaches the threshold (a probe is sent, VERP_PROBES).
# BounceRunner scores one bounce a day, so the list of the second has a
# threshold of one bounce (EXTRA_SETTINGS).
BOUNCE_SCORED = {'rtru': 'smirnov@example.ru'}
BOUNCE_PROBED = {'rtde': 'joerg.gross@example.de'}

# bin/config_list -i of the lists' settings, beside SETTINGS.
EXTRA_SETTINGS = {'rtde': [('bounce_score_threshold', 1)]}

# The news gateway of rtru (the port of the NNTP server is the test's).
NEWSGROUP = 'comp.lists.rtru'

# Posts.  Text is encoded in the given charset, 8bit.
HELD_POSTS = {
    'rtde': dict(sender=u'Fremder Groß <fremder@example.net>',
                 subject=u'Grüße aus Köln', msgid='held-de@example.net',
                 body=u'Darf ich hier schreiben?  Schöne Grüße.\n',
                 charset='iso-8859-1', encode_subject=True),
    # A raw 8-bit Subject: as some mail programs send it.
    'rtru': dict(sender=u'Чужой <chuzhoi@example.net>',
                 subject=u'Можно вопрос?', msgid='held-ru@example.net',
                 body=u'Я не подписан, но хочу спросить.\n',
                 charset='utf-8', encode_subject=False),
}
QUEUED_NEWS = dict(sender=u'Иван Иванов <ivanov@example.ru>',
                   subject=u'Письмо в очереди', msgid='news-ru@example.ru',
                   body=u'Это письмо ждёт в очереди новостей.\n',
                   charset='utf-8', encode_subject=True)
INJECTED = dict(sender=u'Anna Bäcker <anna@example.de>',
                subject=u'Über die Liste', msgid='inject-de@example.de',
                body=u'Eine Nachricht für alle Mitglieder.  Tschüß!\n',
                charset='iso-8859-1', encode_subject=True)


def _ew(text, charset):
    from email.header import Header
    try:
        text.encode('ascii')
        return text
    except UnicodeError:
        return Header(text, charset).encode()


def raw_post(listname, sender, subject, msgid, body, charset,
             encode_subject):
    """The bytes of a post to listname."""
    name, addr = sender.rsplit(u' <', 1)
    if encode_subject:
        subject = _ew(subject, charset)
    lines = [u'From: %s <%s' % (_ew(name, charset), addr),
             u'To: %s@%s' % (listname, DOMAIN),
             u'Subject: ' + subject,
             u'Date: Tue, 14 Nov 2023 22:13:20 +0000',
             u'Message-ID: <%s>' % msgid,
             u'MIME-Version: 1.0',
             u'Content-Type: text/plain; charset=' + charset,
             u'Content-Transfer-Encoding: 8bit',
             u'', body]
    return u'\n'.join(lines).encode(charset)


def config_file(listname, extra=()):
    """The bytes of the file for bin/config_list -i of SETTINGS and
    extra; see settings_file()."""
    return settings_file(listname, list(SETTINGS[listname]) + list(extra))


def settings_file(listname, settings):
    """The bytes of the file for bin/config_list -i: the settings, (name,
    value) pairs, as string literals in the list's charset, with a coding
    line."""
    charset = CHARSET[listname]
    lines = [u'# -*- coding: %s -*-' % charset]
    for key, value in settings:
        if isinstance(value, int):
            lines.append(u'%s = %d' % (key, value))
        else:
            lit = value.replace(u'\\', u'\\\\').replace(u"'", u"\\'")
            lit = lit.replace(u'\n', u'\\n')
            lines.append(u"%s = '%s'" % (key, lit))
    return (u'\n'.join(lines) + u'\n').encode(charset)


def add_members_input(listname, digest):
    """The bytes bin/add_members reads for the regular or digest members
    of CLI_MEMBERS: typed in the locale's charset, UTF-8, whatever the
    list's charset (2.1.39 keeps them as they are)."""
    lines = [u'%s <%s>\n' % (name, addr)
             for addr, name, dig in CLI_MEMBERS[listname]
             if dig == digest]
    return u''.join(lines).encode('utf-8')


# -- the input as the entry points receive it ---------------------------

def form_value(text, charset):
    """A field of a web form as the browser sends it: the bytes of text
    in the charset of the page, with a character reference for what that
    charset cannot hold."""
    return text.encode(charset, 'xmlcharrefreplace')


def bounce_raw(listname, addr):
    """The bytes of a bounce of a post to addr, sent back to the list's
    VERP bounce address."""
    mailbox, host = addr.split('@')
    return ('From: MAILER-DAEMON@example.com\n'
            'To: %s-bounces+%s=%s@%s\n'
            'Subject: Undelivered Mail Returned to Sender\n\n'
            'This is the mail system.\n'
            % (listname, mailbox, host, DOMAIN)).encode('ascii')


# -- the check (2.1.39 only) ---------------------------------------------

def _dump_value(out, path, v, seen, depth=0):
    import json
    from email.message import Message
    from email.header import Header
    t = type(v)
    if depth > 30:
        raise AssertionError('nested too deeply: ' + path)
    if isinstance(v, Message):
        # The message as 2.1.39 flattens it.
        out.append(json.dumps([path, 'message:%s.%s' % (
            t.__module__, t.__name__), repr(v.as_string())]))
        return
    if isinstance(v, Header):
        out.append(json.dumps([path, 'Header', repr(str(v))]))
        for i, (s, cs) in enumerate(v._chunks):
            _dump_value(out, '%s/chunk%d' % (path, i), s, seen, depth + 1)
            out.append(json.dumps(['%s/chunk%d/charset' % (path, i),
                                   'Charset', repr(str(cs))]))
        return
    if t is dict:
        out.append(json.dumps([path, 'dict', str(len(v))]))
        for k in sorted(v, key=repr):
            _dump_value(out, '%s/%r' % (path, k), v[k], seen, depth + 1)
        return
    if t in (list, tuple):
        out.append(json.dumps([path, t.__name__, str(len(v))]))
        for i, x in enumerate(v):
            _dump_value(out, '%s/%d' % (path, i), x, seen, depth + 1)
        return
    if hasattr(v, '__dict__') and not callable(v):
        out.append(json.dumps([path, 'instance:%s.%s' % (
            v.__class__.__module__, v.__class__.__name__), '']))
        _dump_value(out, path + '/__dict__', v.__dict__, seen, depth + 1)
        return
    out.append(json.dumps([path, t.__name__, repr(v)]))


def _type_name(v):
    if hasattr(v, '__class__') and hasattr(v, '__dict__'):
        return '%s.%s' % (v.__class__.__module__, v.__class__.__name__)
    return type(v).__name__


def _subject_key(subject):
    # The decoded subject, as ASCII.
    from email.Header import decode_header
    if subject is None:
        return ''
    parts = []
    for text, charset in decode_header(str(subject)):
        try:
            parts.append(unicode(text, charset or 'us-ascii'))
        except (UnicodeError, LookupError):
            parts.append(unicode(text, 'latin-1'))
    return repr(u''.join(parts))


def _load_pickles(path):
    import cPickle
    fp = open(path, 'rb')
    try:
        values = []
        while True:
            try:
                values.append(cPickle.load(fp))
            except EOFError:
                return values
    finally:
        fp.close()


def dump(mlist, outfile, qcopy):
    """Write what 2.1.39 reads from the list's files to outfile (JSON
    lines [path, type, repr]).  qcopy is a copy of qfiles/, which
    Switchboard reads (it renames what it dequeues)."""
    import os
    from Mailman import mm_cfg
    from Mailman.Queue.Switchboard import Switchboard
    name = mlist.internal_name()
    out = []

    def d(path, value):
        _dump_value(out, path, value, None)

    # The files as cPickle reads them.
    for fname in ('config.pck', 'pending.pck', 'request.pck'):
        path = os.path.join(mlist.fullpath(), fname)
        if os.path.exists(path):
            d('file:' + fname, _load_pickles(path))
    # The held messages, as ListAdmin reads them (by the extension).
    for id in sorted(mlist.GetHeldMessageIds()):
        rec = mlist.GetRecord(id)
        d('held/%d/record' % id, rec)
        filename = rec[4]
        d('held/%d/filename-extension' % id, os.path.splitext(filename)[1])
        path = os.path.join(mm_cfg.DATA_DIR, filename)
        fp = open(path)
        try:
            if path.endswith('.pck'):
                import cPickle
                msg = cPickle.load(fp)
            else:
                import email
                from Mailman.Message import Message
                msg = email.message_from_file(fp, Message)
        finally:
            fp.close()
        d('held/%d/message' % id, msg)
    for id in sorted(mlist.GetSubscriptionIds()):
        d('subscription/%d' % id, mlist.GetRecord(id))
    # The pending confirmations, by type and address, as Pending reads
    # them.
    db = mlist._Pending__load()
    for cookie in sorted(db):
        if cookie in ('evictions', 'version'):
            continue
        rec = mlist.pend_confirm(cookie, expunge=False)
        who = rec[1]
        if hasattr(who, 'address'):
            who = who.address
        d('pending/%s/%s/cookie' % (rec[0], who), cookie)
        d('pending/%s/%s/record' % (rec[0], who), rec)
        d('pending/%s/%s/eviction' % (rec[0], who),
          db['evictions'][cookie])
    # The members through the MemberAdaptor.
    for addr in sorted(mlist.getMembers()):
        p = 'member/' + addr
        d(p + '/cpaddress', mlist.getMemberCPAddress(addr))
        d(p + '/name', mlist.getMemberName(addr))
        d(p + '/password', mlist.getMemberPassword(addr))
        d(p + '/language', mlist.getMemberLanguage(addr))
        d(p + '/digest', mlist.getMemberOption(addr, mm_cfg.Digests))
        d(p + '/delivery', mlist.getDeliveryStatus(addr))
        d(p + '/bounceinfo', mlist.getBounceInfo(addr))
    d('list/password', mlist.password)
    d('list/mod_password', mlist.mod_password)
    for attr, value in SETTINGS[name]:
        d('list/' + attr, getattr(mlist, attr))
    # The queue entries, as Switchboard dequeues them.
    for q in sorted(os.listdir(qcopy)):
        sb = Switchboard(os.path.join(qcopy, q))
        entries = []
        for filebase in sb.files():
            raw = _load_pickles(os.path.join(qcopy, q, filebase + '.pck'))
            msg, data = sb.dequeue(filebase)
            if data.get('listname') == name:
                # Mailman makes up the Message-ID of its notices: the
                # entries are told apart by their recipient and subject.
                entries.append(('%s/%s|%s' % (q, msg['to'], _subject_key(
                    msg['subject'])), raw[0], msg, data))
        entries.sort(key=lambda e: e[0])
        for key, raw, msg, data in entries:
            if isinstance(data.get('recips'), list):
                # CalcRecips takes the recipients from a dict: their
                # order depends on the hash seed on either side.
                data = dict(data)
                data['recips'] = sorted(data['recips'])
            d('queue/%s/stored' % key, _type_name(raw))
            d('queue/%s/message' % key, msg)
            d('queue/%s/metadata' % key, data)
    fp = open(outfile, 'w')
    try:
        fp.write('\n'.join(out) + '\n')
    finally:
        fp.close()


def pending_tokens(mlist):
    """Print the type, the cookie and the address of the list's pending
    probes (P) and subscriptions (S), one per line."""
    db = mlist._Pending__load()
    if isinstance(db, tuple):
        # Mailman on Python 3 also returns the form the records were
        # read in.
        db = db[0]
    for cookie in sorted(db):
        if cookie in ('evictions', 'version'):
            continue
        rec = db[cookie]
        if rec[0] == 'P':
            print('P %s %s' % (cookie, rec[1]))
        elif rec[0] == 'S':
            print('S %s %s' % (cookie, rec[1].address))


def approve_requests(mlist):
    """The moderator approves the held subscription and the held post
    (admindb CGI)."""
    from Mailman import mm_cfg
    for id in mlist.GetSubscriptionIds():
        mlist.HandleRequest(id, mm_cfg.SUBSCRIBE)
    for id in mlist.GetHeldMessageIds():
        mlist.HandleRequest(id, mm_cfg.APPROVE)
    mlist.Save()
