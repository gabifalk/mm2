# -*- coding: utf-8 -*-
"""Callables for ``bin/withlist -l -r mmtest.py2reads.<name> <list> ...``
used by tests/e2e/test_python2_reads.py.

The actions (everything before "the check") run in two installations:
in the Mailman under test (Python 3) and in Mailman 2.1.39 (Python 2.7,
built by mmtest.oldmailman), on lists of the same name, so that 2.1.39
shows what it stores for the same actions.  The input differs only as
the entry points receive it: a web form gives a CGI of 2.1.39 the bytes
of the page's charset, and a CGI of Python 3 the text decoded from them
with surrogateescape; bin/add_members reads the bytes of its input (as
text in the locale's encoding, UTF-8 here, with surrogateescape on
Python 3).

Where the entry point itself cannot run yet on Python 3, an action
makes the MailList calls that the entry point makes; its docstring
names the entry point it stands for.

The check (``dump``) runs in 2.1.39 only.  It reads every file with
2.1.39's own code (cPickle and the MailList, Pending, ListAdmin and
Switchboard code) and writes one JSON line per value: its path, its
Python 2 type and its repr().

Mailman is imported inside the functions only, and the module is
written for both Pythons.
"""
from __future__ import print_function

import sys

PY2 = sys.version_info[0] == 2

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

# Bounces as BounceRunner registers them: a member with a score, and
# one whose score reaches the threshold (a probe is sent, VERP_PROBES).
BOUNCE_SCORED = {'rtde': 'carol@example.de', 'rtru': 'smirnov@example.ru'}
BOUNCE_PROBED = {'rtde': 'joerg.gross@example.de'}

# The time the incoming runner received the held posts.
RECEIVED = 1700000000.5

# The news gateway; the port of the NNTP server is given to the action.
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
    """The bytes of the file for bin/config_list -i: the settings as
    string literals in the list's charset, with a coding line."""
    charset = CHARSET[listname]
    lines = [u'# -*- coding: %s -*-' % charset]
    for key, value in list(SETTINGS[listname]) + list(extra):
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

def _form(text, charset):
    # A field of a web form as the CGI has it.
    data = text.encode(charset)
    if PY2:
        return data
    return data.decode(charset, 'surrogateescape')


def _form_password(text, charset):
    # A password typed into a web form, as the CGI stores it.
    from Mailman import Utils
    value = _form(text, charset)
    if PY2:
        return value
    return Utils.stored_password(value, charset)


def _parse(data):
    from Mailman import Message
    if PY2:
        import email
        return email.message_from_string(data, Message.Message)
    return Message.message_from_bytes(data)


# -- the actions ---------------------------------------------------------

def set_admin_passwords(mlist):
    """The passwords page of the admin CGI: a new list password and
    moderator password, typed on the page in the list's language."""
    # Stands for the admin CGI (passwords page).
    from Mailman import Utils
    charset = CHARSET[mlist.internal_name()]
    admin, mod = ADMIN_PASSWORDS[mlist.internal_name()]
    mlist.password = Utils.sha_new(_form_password(admin, charset)).hexdigest()
    mlist.mod_password = Utils.sha_new(
        _form_password(mod, charset)).hexdigest()
    mlist.Save()


def _subscribe(mlist, addr, fullname, password, digest, lang, cookies=None):
    # The subscribe CGI: AddMember with the form's values.  The cookies
    # of the confirmations it pends are appended to cookies.
    from Mailman import Utils
    from Mailman.UserDesc import UserDesc
    charset = CHARSET[mlist.internal_name()]
    fullname = Utils.canonstr(_form(fullname, charset), lang)
    password = _form_password(password, charset)
    if cookies is None:
        cookies = []
    pend_new = mlist.pend_new

    def capture(*args, **kws):
        cookie = pend_new(*args, **kws)
        cookies.append(cookie)
        return cookie
    mlist.pend_new = capture
    try:
        mlist.AddMember(UserDesc(addr, fullname, password, digest, lang),
                        '192.0.2.1')
    finally:
        del mlist.pend_new


def web_subscribe(mlist):
    """Members who subscribe on the subscribe page and confirm on the
    confirm page (the cookie is taken from the confirmation, which the
    test does not read from the mail)."""
    # Stands for the subscribe and confirm CGIs.
    from Mailman import Errors
    mlist.subscribe_policy = 1
    for addr, fullname, password, digest, lang in \
            WEB_MEMBERS[mlist.internal_name()]:
        cookies = []
        try:
            _subscribe(mlist, addr, fullname, password, digest, lang,
                       cookies)
        except Errors.MMSubscribeNeedsConfirmation:
            pass
        else:
            raise AssertionError('subscription of %s not pended' % addr)
        [cookie] = cookies
        mlist.ProcessConfirmation(cookie)
    mlist.Save()


def held_subscription(mlist):
    """A subscription on the subscribe page that waits for the moderator
    (subscribe_policy 2)."""
    # Stands for the subscribe CGI.
    from Mailman import Errors
    mlist.subscribe_policy = 2
    addr, fullname, password = HELD_SUBSCRIPTION[mlist.internal_name()]
    try:
        _subscribe(mlist, addr, fullname, password, 0,
                   mlist.preferred_language)
    except Errors.MMNeedApproval:
        pass
    else:
        raise AssertionError('subscription of %s not held' % addr)
    mlist.Save()


def pending_subscription(mlist):
    """A subscription on the subscribe page that waits for its
    confirmation (subscribe_policy 1)."""
    # Stands for the subscribe CGI.
    from Mailman import Errors
    mlist.subscribe_policy = 1
    addr, fullname, password = PENDING_SUBSCRIPTION[mlist.internal_name()]
    try:
        _subscribe(mlist, addr, fullname, password, 0,
                   mlist.preferred_language)
    except Errors.MMSubscribeNeedsConfirmation:
        pass
    else:
        raise AssertionError('subscription of %s not pended' % addr)
    mlist.Save()


def bounces(mlist):
    """Bounces as BounceRunner registers them: a score for one member,
    and the threshold for another, which sends a probe."""
    # Stands for BounceRunner.
    from Mailman import Message
    name = mlist.internal_name()
    msg = Message.Message()
    msg['From'] = 'MAILER-DAEMON@example.com'
    msg['To'] = mlist.GetBouncesEmail()
    msg['Subject'] = 'Undelivered Mail Returned to Sender'
    msg.set_payload('This is the mail system.\n')
    mlist.registerBounce(BOUNCE_SCORED[name], msg, 1.0)
    if name in BOUNCE_PROBED:
        mlist.registerBounce(BOUNCE_PROBED[name], msg,
                             mlist.bounce_score_threshold)
    mlist.Save()


def hold_post(mlist):
    """A post of a non-member, held by the pipeline of the incoming
    runner."""
    # Stands for IncomingRunner (the Moderate handler).
    from Mailman.Handlers import Hold
    from Mailman import Errors
    name = mlist.internal_name()
    msg = _parse(raw_post(name, **HELD_POSTS[name]))
    msgdata = {'listname': name, 'tolist': 1, 'received_time': RECEIVED,
               'original_sender': msg.get_sender()}
    try:
        Hold.hold_for_approval(mlist, msg, msgdata, Hold.NonMemberPost)
    except Errors.HoldMessage:
        pass
    mlist.Save()


def queue_news(mlist, nntp_port):
    """A post that the pipeline gated to the news queue (ToUsenet), with
    the metadata CookHeaders gives it: the original subject and the
    subject without the prefix, a Header."""
    # Stands for IncomingRunner (CookHeaders and ToUsenet).
    from Mailman import mm_cfg
    from Mailman.Handlers import CookHeaders
    from Mailman.Queue.Switchboard import Switchboard
    name = mlist.internal_name()
    mlist.nntp_host = '127.0.0.1:%s' % nntp_port
    mlist.linked_newsgroup = NEWSGROUP
    mlist.gateway_to_news = 1
    mlist.news_prefix_subject_too = 0
    msg = _parse(raw_post(name, **QUEUED_NEWS))
    cset = CHARSET[name]
    subject = QUEUED_NEWS['subject']
    if PY2:
        subject = subject.encode(cset)
    prefix = mlist.subject_prefix.strip() + ' '
    msgdata = {'listname': name, 'tolist': 1, 'received_time': RECEIVED,
               'original_sender': msg.get_sender(),
               'origsubj': msg['subject']}
    # CookHeaders.prefix_subject for a subject in cset.
    h = CookHeaders.uheader(mlist, prefix, 'Subject', continuation_ws=' ')
    h.append(subject, cset)
    del msg['subject']
    msg['Subject'] = h
    ss = CookHeaders.uheader(mlist, '', 'Subject', continuation_ws=' ')
    ss.append(subject, cset)
    msgdata['stripped_subject'] = ss
    Switchboard(mm_cfg.NEWSQUEUE_DIR).enqueue(msg, msgdata, listname=name)
    mlist.Save()


def inject_post(mlist):
    """A post of a member put into qfiles/in as bin/inject does it."""
    # Stands for bin/inject (Post.inject with the bytes of the file).
    from Mailman import Post
    name = mlist.internal_name()
    Post.inject(name, raw_post(name, **INJECTED))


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
            d('queue/%s/stored' % key, _type_name(raw))
            d('queue/%s/message' % key, msg)
            d('queue/%s/metadata' % key, data)
    fp = open(outfile, 'w')
    try:
        fp.write('\n'.join(out) + '\n')
    finally:
        fp.close()


def probe_tokens(mlist):
    """Print the cookies of the list's pending probes."""
    db = mlist._Pending__load()
    for cookie in sorted(db):
        if cookie not in ('evictions', 'version') and db[cookie][0] == 'P':
            print('probe %s %s' % (cookie, db[cookie][1]))


def approve_requests(mlist):
    """The moderator approves the held subscription and the held post
    (admindb CGI)."""
    from Mailman import mm_cfg
    for id in mlist.GetSubscriptionIds():
        mlist.HandleRequest(id, mm_cfg.SUBSCRIBE)
    for id in mlist.GetHeldMessageIds():
        mlist.HandleRequest(id, mm_cfg.APPROVE)
    mlist.Save()
