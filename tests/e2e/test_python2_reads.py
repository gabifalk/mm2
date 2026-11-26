# -*- coding: utf-8 -*-
"""Mailman 2.1.39 on Python 2.7 reads the data that Mailman writes.

A site that upgrades must be able to go back to 2.1.39: every file
Mailman writes must load in an unmodified 2.1.39 on Python 2.7 as the
values and types 2.1.39 would have stored for the same actions.

The test plays the same actions (mmtest.py2reads) twice, once with
2.1.39 itself (built for Python 2.7 by mmtest.oldmailman, once per
build directory) on its own lists, once with the Mailman under test,
whose lists/, held messages and qfiles/ are then copied into the 2.1.39
installation.  Both times 2.1.39 then reads everything with its own
commands: bin/dumpdb, bin/list_members -f, bin/show_qfiles, bin/withlist
running mmtest.py2reads.dump (values and types of every stored value,
through 2.1.39's code), the moderator approving the held requests, a
bounce of the probe, and its queue runners on all queued messages (the
mail and the news article they send).  The results of the two runs are
compared, type for type.

The actions: two lists with non-ASCII settings, a Latin-1 one (rtde,
German) and a UTF-8 one (rtru, Russian); list and moderator passwords;
members subscribed on the web (8-bit passwords, a language) and with
bin/add_members (regular and digest, non-ASCII names); a held
subscription and a pending one; a member with a bounce score and one
with a probe; a held post with a non-ASCII subject; a post waiting in
the news queue with Header metadata; a post in qfiles/in from
bin/inject.

Differences that are accepted are asserted as such (ACCEPTED and the
tests named after them), so that they stay deliberate.

Skipped without /usr/bin/python2.
"""
from __future__ import print_function

import email
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from urllib.parse import urlencode

from mmtest import env, oldmailman
from mmtest import py2reads as rt
from mmtest.cgirun import Response
from mmtest.nntpsink import NNTPSink
from mmtest.smtpsink import SMTPSink

TESTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUEUES = ['archive', 'bounces', 'commands', 'in', 'news', 'out', 'retry',
          'virgin']
QFILE = re.compile(r'\d{10}\.\d+\+[0-9a-f]{40}')


class _Side(object):
    """Where the actions are played: run(name, *args) runs bin/<name>,
    driver(script, cgienv, stdin) the CGI script through scripts/driver,
    and qfiles(q) is the directory of the queue q."""

    label = None

    def check(self, res, what):
        rc, out, err = res
        if rc:
            raise AssertionError('%s %s failed (%s):\n%s\n%s' % (
                self.label, what, rc, out.decode('utf-8', 'replace'),
                err.decode('utf-8', 'replace')))
        return out

    def withlist(self, func, listname, *args, **kw):
        lock = ['-l'] if kw.pop('lock', True) else []
        return self.check(self.run(
            'withlist', *(lock + ['-q', '-r', 'mmtest.py2reads.' + func,
                                  listname] + list(args))),
            'withlist %s %s' % (func, listname))

    def cgi(self, script, path, params=(), method='POST'):
        """Run a CGI as the web server does for /mailman/<script>/<path>
        with the form fields params, (name, bytes) pairs; return the
        Response."""
        data = urlencode(list(params)).encode('ascii')
        e = {'GATEWAY_INTERFACE': 'CGI/1.1', 'SERVER_NAME': rt.DOMAIN,
             'SERVER_PORT': '80', 'HTTP_HOST': rt.DOMAIN,
             'SCRIPT_NAME': '/mailman/' + script, 'PATH_INFO': '/' + path,
             'REQUEST_METHOD': method, 'REMOTE_ADDR': '127.0.0.1',
             'QUERY_STRING': ''}
        stdin = b''
        if method == 'POST':
            stdin = data
            e['CONTENT_LENGTH'] = str(len(data))
            e['CONTENT_TYPE'] = 'application/x-www-form-urlencoded'
        else:
            e['QUERY_STRING'] = data.decode('ascii')
        res = Response(self.check(self.driver(script, e, stdin),
                                  '%s %s' % (script, path)))
        if res.status != 200:
            raise AssertionError('%s %s %s answered %s' % (
                self.label, script, path, res.status))
        return res

    def config(self, work, listname, settings):
        """bin/config_list -i of settings, (name, value) pairs."""
        path = os.path.join(work, '%s-%s.cfg' % (self.label, listname))
        with open(path, 'wb') as f:
            f.write(rt.settings_file(listname, settings))
        self.check(self.run('config_list', '-i', path, listname),
                   'config_list -i ' + listname)

    def inject(self, work, listname, queue, data):
        """bin/inject of the message data into queue."""
        path = os.path.join(work, '%s-inject.eml' % self.label)
        with open(path, 'wb') as f:
            f.write(data)
        # bin/inject wants the queue's directory to exist.
        os.makedirs(self.qfiles(queue), exist_ok=True)
        self.check(self.run('inject', '-q', queue, '-l', listname, path),
                   'inject %s %s' % (queue, listname))

    def qrunner(self, runner, queue):
        """bin/qrunner -o of one runner, which must handle its queue."""
        self.check(self.run('qrunner', '-r', runner, '-o'),
                   'qrunner ' + runner)
        left = os.listdir(self.qfiles(queue))
        if left:
            raise AssertionError('%s %s left %s' % (self.label, runner,
                                                     left))

    def tokens(self, listname, kind):
        """{address in lower case: cookie} of the list's pending
        requests of kind."""
        out = self.withlist('pending_tokens', listname, lock=False)
        return dict((a.lower(), c) for k, c, a in
                    re.findall(r'^(\w) (\w+) (\S+)$', out.decode(), re.M)
                    if k == kind)


class OldSide(_Side):
    label = '2.1.39'

    def __init__(self, old, smtp_port):
        self.old = old
        self.smtp_port = smtp_port

    def run(self, name, *args, **kw):
        kw.setdefault('env', {})['MMTEST_SMTP_PORT'] = str(self.smtp_port)
        return self.old.run(name, *args, **kw)

    def driver(self, script, cgienv, stdin):
        # OldMailman.run() runs bin/<name>.
        return self.run(os.path.join(os.pardir, 'scripts', 'driver'),
                        script, env=dict(cgienv), stdin=stdin)

    def qfiles(self, queue):
        return self.old.path('qfiles', queue)


class PortSide(_Side):
    label = 'port'

    def __init__(self, smtp_port):
        self.env = dict(os.environ)
        self.env.update({'LC_ALL': 'C.UTF-8', 'LANG': 'C.UTF-8',
                         'TZ': 'UTC', 'MMTEST_SMTP_PORT': str(smtp_port),
                         'MMTEST_VERP_PROBES': '1',
                         'PYTHONPATH': TESTS})

    def run(self, name, *args, **kw):
        return self._run([env.bin_path(name)] + list(args), self.env,
                         kw.get('stdin'))

    def driver(self, script, cgienv, stdin):
        e = dict(self.env)
        e.update(cgienv)
        return self._run([env.script_path('driver'), script], e, stdin)

    def qfiles(self, queue):
        return os.path.join(env.VAR, 'qfiles', queue)

    def _run(self, cmd, e, stdin):
        p = subprocess.Popen([env.PYTHON] + cmd, env=e,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE)
        out, err = p.communicate(stdin or b'')
        return p.returncode, out, err


def subscribe(side, name, addr, fullname, password, digest, lang):
    """The subscribe form of the list's page, filled in in the list's
    language."""
    charset = rt.CHARSET[name]
    side.cgi('subscribe', name, [
        ('email', addr.encode('ascii')),
        ('fullname', rt.form_value(fullname, charset)),
        ('pw', rt.form_value(password, charset)),
        ('pw-conf', rt.form_value(password, charset)),
        ('digest', str(digest).encode('ascii')),
        ('language', lang.encode('ascii'))])


def confirm(side, name, cookie):
    """The confirmation page of a subscription, submitted as it is."""
    page = side.cgi('confirm', '%s/%s' % (name, cookie), method='GET')
    m = re.search(r'charset=["\']?([^\s;"\']+)',
                  page.header('Content-Type') or '', re.I)
    charset = m.group(1) if m else 'us-ascii'
    [form] = [f for f in page.forms() if 'cookie' in f['fields']]
    side.cgi('confirm', name,
             [(k, rt.form_value(v, charset)) for k, v in form['pairs']] +
             [('submit', b'Subscribe')])


def play(side, work, nntp_port):
    """The actions, with the side's own commands; returns nothing (the
    data stays in the side's installation)."""
    for name, lang in sorted(rt.LISTS.items()):
        side.check(side.run('newlist', '-q', '-l', lang, name, rt.OWNER,
                            rt.LIST_PASSWORD), 'newlist ' + name)
        path = os.path.join(work, '%s-%s.cfg' % (side.label, name))
        with open(path, 'wb') as f:
            f.write(rt.config_file(name, rt.EXTRA_SETTINGS.get(name, ())))
        side.check(side.run('config_list', '-i', path, name),
                   'config_list -i ' + name)
        # The passwords page of the admin CGI, typed in the list's
        # language.
        charset = rt.CHARSET[name]
        admin, mod = rt.ADMIN_PASSWORDS[name]
        side.cgi('admin', name + '/passwords', [
            ('adminpw', rt.LIST_PASSWORD.encode('ascii')),
            ('newmodpw', rt.form_value(mod, charset)),
            ('confirmmodpw', rt.form_value(mod, charset)),
            ('newpw', rt.form_value(admin, charset)),
            ('confirmpw', rt.form_value(admin, charset))])
        # Members who subscribe on the web and confirm (subscribe_policy
        # 1, the default).
        for addr, fullname, password, digest, mlang in rt.WEB_MEMBERS[name]:
            subscribe(side, name, addr, fullname, password, digest, mlang)
            confirm(side, name, side.tokens(name, 'S')[addr.lower()])
    for name in sorted(rt.LISTS):
        for flag, which in (('-r', 0), ('-d', 1)):
            side.check(side.run('add_members', flag, '-', '-w', 'n', '-a',
                                'n', name,
                                stdin=rt.add_members_input(name, which)),
                       'add_members %s %s' % (flag, name))
    for name, lang in sorted(rt.LISTS.items()):
        # A subscription that waits for the moderator, and one that waits
        # for its confirmation.
        side.config(work, name, [('subscribe_policy', 2)])
        addr, fullname, password = rt.HELD_SUBSCRIPTION[name]
        subscribe(side, name, addr, fullname, password, 0, lang)
        side.config(work, name, [('subscribe_policy', 1)])
        addr, fullname, password = rt.PENDING_SUBSCRIPTION[name]
        subscribe(side, name, addr, fullname, password, 0, lang)
        # Bounces.
        for addr in (rt.BOUNCE_SCORED.get(name), rt.BOUNCE_PROBED.get(name)):
            if addr:
                side.inject(work, name, 'bounces', rt.bounce_raw(name, addr))
        side.qrunner('BounceRunner', 'bounces')
        # A post of a non-member, held by the incoming runner.
        side.inject(work, name, 'in',
                    rt.raw_post(name, **rt.HELD_POSTS[name]))
        side.qrunner('IncomingRunner', 'in')
    # A post that the incoming runner also gates to the news queue.
    side.config(work, 'rtru', [
        ('nntp_host', '127.0.0.1:%s' % nntp_port),
        ('linked_newsgroup', rt.NEWSGROUP), ('gateway_to_news', 1),
        ('news_prefix_subject_too', 0)])
    side.inject(work, 'rtru', 'in', rt.raw_post('rtru', **rt.QUEUED_NEWS))
    side.qrunner('IncomingRunner', 'in')
    # A post of a member put into qfiles/in by bin/inject, left there.
    side.inject(work, 'rtde', 'in', rt.raw_post('rtde', **rt.INJECTED))


def copy_port_data(old):
    """Copy the lists, held messages and queue entries that the port
    wrote into the 2.1.39 installation; return the data/ files that were
    not copied."""
    for name in rt.LISTS:
        src = os.path.join(env.VAR, 'lists', name)
        dst = old.path('lists', name)
        shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(src, dst)
    for d in ('private', 'public'):
        for fname in os.listdir(os.path.join(env.VAR, 'archives', d)):
            src = os.path.join(env.VAR, 'archives', d, fname)
            dst = old.path('archives', d, fname)
            if os.path.islink(src):
                os.symlink(os.readlink(src), dst)
            else:
                shutil.copytree(src, dst, symlinks=True)
    left = []
    for fname in sorted(os.listdir(os.path.join(env.VAR, 'data'))):
        if fname.startswith('heldmsg-'):
            shutil.copy(os.path.join(env.VAR, 'data', fname),
                        old.path('data', fname))
        elif fname not in ('adm.pw', 'creator.pw', 'last_mailman_version',
                           'sitelist.cfg'):
            left.append(fname)
    for q in os.listdir(os.path.join(env.VAR, 'qfiles')):
        src = os.path.join(env.VAR, 'qfiles', q)
        dst = old.path('qfiles', q)
        os.makedirs(dst, exist_ok=True)
        for fname in os.listdir(src):
            shutil.copy(os.path.join(src, fname), os.path.join(dst, fname))
    return left


def queue_files(old, q):
    d = old.path('qfiles', q)
    return sorted(os.listdir(d)) if os.path.isdir(d) else []


def read_back(side, old, smtp, nntp, work, label):
    """What 2.1.39 makes of the data in its installation (see the module
    docstring), as a dict."""
    res = {'dumpdb': {}, 'list_members': {}, 'show_qfiles': {},
           'dump': {}}
    # bin/dumpdb of every pickle.
    paths = []
    for name in sorted(rt.LISTS):
        for fname in sorted(os.listdir(old.path('lists', name))):
            if fname.endswith('.pck'):
                paths.append(os.path.join('lists', name, fname))
    for fname in sorted(os.listdir(old.path('data'))):
        if fname.startswith('heldmsg-') and fname.endswith('.pck'):
            paths.append(os.path.join('data', fname))
    for q in QUEUES:
        for fname in queue_files(old, q):
            paths.append(os.path.join('qfiles', q, fname))
    for p in paths:
        rc, out, err = side.run('dumpdb', old.path(p))
        res['dumpdb'][QFILE.sub('<QFILE>', p)] = (rc, err.decode(
            'utf-8', 'replace'))
    for name in sorted(rt.LISTS):
        res['list_members'][name] = side.check(
            side.run('list_members', '-f', name), 'list_members')
    # bin/show_qfiles of every queue entry, by queue.
    for q in QUEUES:
        files = [old.path('qfiles', q, f) for f in queue_files(old, q)]
        outs = []
        for f in files:
            outs.append(side.check(side.run('show_qfiles', '-q', f),
                                   'show_qfiles'))
        res['show_qfiles'][q] = sorted(outs)
    # The values, through 2.1.39's code.
    for name in sorted(rt.LISTS):
        qcopy = os.path.join(work, 'qfiles-%s-%s' % (label, name))
        shutil.copytree(old.path('qfiles'), qcopy)
        outfile = os.path.join(work, 'dump-%s-%s.json' % (label, name))
        side.withlist('dump', name, outfile, qcopy)
        with io.open(outfile, encoding='ascii') as f:
            for line in f:
                path, typ, value = json.loads(line)
                res['dump'][name + ':' + path] = (typ, value)
    # The probe bounces.
    tokens = sorted(side.tokens('rtde', 'P').items())
    res['probes'] = [a for a, t in tokens]
    for addr, token in tokens:
        path = os.path.join(work, '%s-probe-bounce.eml' % label)
        with open(path, 'wb') as f:
            f.write(('From: MAILER-DAEMON@example.com\n'
                     'To: rtde-bounces+%s@%s\n'
                     'Subject: Undelivered Mail Returned to Sender\n'
                     'Message-ID: <probe-bounce@example.com>\n\n'
                     'The probe did not reach %s.\n'
                     % (token, rt.DOMAIN, addr)).encode('ascii'))
        # bin/inject wants the queue's directory to exist.
        os.makedirs(old.path('qfiles', 'bounces'), exist_ok=True)
        side.check(side.run('inject', '-q', 'bounces', '-l', 'rtde', path),
                   'inject bounce')
    # The moderator approves the held requests.
    for name in sorted(rt.LISTS):
        side.withlist('approve_requests', name)
    # The queue runners, until nothing is left.
    del smtp.messages[:]
    del nntp.posted[:]
    # 2.1.39's runners handle one file per queue and pass.
    for i in range(100):
        side.check(side.run('qrunner', '-r', 'All', '-o'), 'qrunner')
        if not any(queue_files(old, q) for q in QUEUES if q != 'retry'):
            break
    res['left'] = dict((q, queue_files(old, q)) for q in QUEUES + ['shunt']
                       if queue_files(old, q))
    res['mail'] = list(smtp.messages)
    res['news'] = list(nntp.posted)
    res['members_after'] = {}
    for name in sorted(rt.LISTS):
        res['members_after'][name] = side.check(
            side.run('list_members', '-f', name), 'list_members')
    res['error_log'] = old.log('error')
    return res


# -- comparing ----------------------------------------------------------

COOKIE = re.compile(r'[0-9a-f]{40}')
MAILMAN_MSGID = re.compile(r'<mailman\.\d+\.\d+\.\d+\.')
# Values that differ from run to run: compared by their type only.
TIMES = re.compile(
    r"/'(created_at|received_time|last_post_time|digest_last_sent_at|"
    r"hold_and_cmd_autoresponses)'|/eviction$|"
    r"request\.pck/0/\d+/1/0$|^\w+:held/\d+/record/0$|"
    r"^\w+:subscription/\d+/0$|'delivery_status'/'[^']*'/1$")
CLI_ADDRESSES = '|'.join(re.escape(a.lower()) for l in rt.CLI_MEMBERS
                         for a, n, d in rt.CLI_MEMBERS[l])
# bin/add_members makes random passwords.
RANDOM = re.compile(r"/cookie$|^\w+:member/(%s)/password$|"
                    r"'passwords'/'(%s)'$" % (CLI_ADDRESSES, CLI_ADDRESSES))
DATE_HEADERS = ('date', 'x-mailman-approved-at')


def _header_text(value):
    """A header value decoded (RFC 2047; raw 8-bit bytes as UTF-8)."""
    value = str(value)
    if re.search('[\udc80-\udcff]', value):
        return value.encode('ascii', 'surrogateescape').decode(
            'utf-8', 'replace')
    try:
        return str(email.header.make_header(
            email.header.decode_header(value)))
    except Exception:
        return value


def _mask(text):
    text = COOKIE.sub('<COOKIE>', text)
    return MAILMAN_MSGID.sub('<mailman.<ID>.', text)


def canon_message(data):
    """What a message says, without how it is flattened: its headers
    decoded (folding, encoded words and their order do not matter), and
    for each part its type and decoded text; cookies, dates and Mailman's
    Message-IDs masked.  A tuple of lines."""
    import email.header
    msg = email.message_from_bytes(data)
    lines = []
    for part in msg.walk():
        lines.append('-- %s' % part.get_content_type())
        headers = []
        for name, value in part.items():
            if name.lower() in DATE_HEADERS:
                value = '<DATE>'
            if name.lower() in ('content-type', 'content-transfer-encoding',
                                'mime-version'):
                continue
            headers.append('%s: %s' % (name, _mask(_header_text(value))))
        # Accepted: the order of the headers that 2.1.39 added from a dict
        # (CookHeaders' List-* headers) is the dict's order of Python 2.
        lines.extend(sorted(headers))
        if part.is_multipart() or part.get_content_type() == \
                'message/rfc822':
            continue
        payload = part.get_payload(decode=True) or b''
        charset = part.get_content_charset() or 'us-ascii'
        # Bytes that are not in the charset (2.1.39 sends text of the
        # list's charset in us-ascii notices): as UTF-8 or Latin-1.
        for cs in (charset, 'utf-8', 'latin-1'):
            try:
                text = payload.decode(cs)
                break
            except (LookupError, UnicodeError):
                pass
        lines.append(_mask(text))
    return tuple(lines)


def sorted_header_fields(text):
    """text, a message, with the fields of its header sorted (see
    canon_message())."""
    head, sep, body = text.partition('\n\n')
    fields = []
    for line in head.split('\n'):
        if fields and line[:1] in (' ', '\t'):
            fields[-1] += '\n' + line
        else:
            fields.append(line)
    return '\n'.join(sorted(fields)) + sep + body


def _py2_str(value):
    """The bytes of a Python 2 str from its repr()."""
    import ast
    return ast.literal_eval(value).encode('latin-1')


def normalize_dump(dump):
    """The dump without the values that change from run to run: the raw
    records of pending.pck under their cookies (the pending/ entries
    hold them by type and address), times, cookies, random passwords;
    messages as canon_message() gives them."""
    out = {}
    for path, (typ, value) in dump.items():
        if re.search(r"file:pending\.pck/0/'([0-9a-f]{40}|evictions)'",
                     path):
            continue
        path = re.sub(r' {2,}', ' ', COOKIE.sub('<COOKIE>', path))
        if TIMES.search(path) or RANDOM.search(path):
            value = '<masked>'
        elif typ.startswith('message:'):
            value = canon_message(_py2_str(value))
        elif typ in ('str', 'unicode'):
            value = _mask(value)
        out[path] = (typ, value)
    return out


def random_passwords(dump):
    """The random passwords bin/add_members gave, from a dump."""
    import ast
    out = []
    for path, (typ, value) in dump.items():
        if re.match(r'\w+:member/(%s)/password$' % CLI_ADDRESSES, path):
            out.append(ast.literal_eval(value))
    return out


def mail_by_key(messages, passwords=()):
    """The mail the runners sent, by (recipients, subject); the canonical
    form of each, the random passwords masked."""
    out = {}
    for m in messages:
        msg = email.message_from_bytes(m.data)
        key = (', '.join(sorted(r.decode() if isinstance(r, bytes) else r
                                for r in m.rcpttos)),
               _mask(_header_text(msg['subject'])))
        assert key not in out, key
        lines = canon_message(m.data)
        for pw in passwords:
            lines = tuple(l.replace(pw, '<PASSWORD>') for l in lines)
        out[key] = lines
    return out


# -- the differences ----------------------------------------------------

# Accepted: written so by design (Mailman/Storage.py).
ACCEPTED = {
    # Held messages are stored as text in heldmsg-<list>-<id>.txt;
    # 2.1.39's ListAdmin reads a .txt file as text.
    'held-file': {
        'rtde:held/2/filename-extension': (('str', "'.pck'"),
                                           ('str', "'.txt'")),
        'rtru:held/2/filename-extension': (('str', "'.pck'"),
                                           ('str', "'.txt'")),
    },
}

def _py2_repr(value):
    """repr() in Python 2 of a str (bytes) or unicode (str)."""
    if isinstance(value, bytes):
        return "'%s'" % ''.join(
            chr(c) if 32 <= c < 127 and c not in (39, 92) else '\\x%02x' % c
            for c in value)
    out = []
    for c in value:
        o = ord(c)
        if 32 <= o < 127 and c not in "'\\":
            out.append(c)
        elif o < 256:
            out.append('\\x%02x' % o)
        else:
            out.append('\\u%04x' % o)
    return "u'%s'" % ''.join(out)


@unittest.skipUnless(oldmailman.available(),
                     '%s is missing' % oldmailman.PYTHON2)
class Python2ReadsTest(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        cls.old = oldmailman.OldMailman()
        cls.old.ensure()
        cls.work = tempfile.mkdtemp(prefix='mmtest-py2reads-')
        cls.smtp = SMTPSink()
        cls.smtp.start()
        cls.nntp = NNTPSink()
        cls.nntp.start()
        cls.nntp.add_group(rt.NEWSGROUP)
        try:
            # 2.1.39 plays the actions on its own lists.
            cls.old.reset()
            twin = OldSide(cls.old, cls.smtp.port)
            play(twin, cls.work, cls.nntp.port)
            cls.twin_error_log = cls.old.log('error')
            cls.twin = read_back(twin, cls.old, cls.smtp, cls.nntp,
                                 cls.work, 'twin')
            # The port plays them; 2.1.39 reads its files.
            env.reset_var()
            port = PortSide(cls.smtp.port)
            play(port, cls.work, cls.nntp.port)
            cls.port_error_log = _read(os.path.join(env.VAR, 'logs',
                                                    'error'))
            cls.old.reset()
            cls.not_copied = copy_port_data(cls.old)
            cls.port = read_back(twin, cls.old, cls.smtp, cls.nntp,
                                 cls.work, 'port')
            cls.twin_dump = normalize_dump(cls.twin['dump'])
            cls.port_dump = normalize_dump(cls.port['dump'])
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.smtp.stop()
        cls.nntp.stop()
        shutil.rmtree(cls.work, ignore_errors=True)

    def differences(self):
        """{path: (2.1.39's (type, value), the port's)} of the dumps."""
        twin, port = self.twin_dump, self.port_dump
        return dict((k, (twin.get(k), port.get(k)))
                    for k in set(twin) | set(port)
                    if twin.get(k) != port.get(k))

    def assert_differences(self, found, expected):
        if found != expected:
            lines = []
            for k in sorted(set(found) | set(expected)):
                if found.get(k) != expected.get(k):
                    lines.append('%s\n  found:    %r\n  expected: %r' % (
                        k, found.get(k), expected.get(k)))
            self.fail('\n'.join(lines))

    # -- the runs themselves ----------------------------------------------

    def test_logs_are_clean(self):
        self.assertEqual(self.twin_error_log, u'')
        self.assertEqual(self.port_error_log, u'')
        self.assertEqual(self.twin['error_log'], u'')
        self.assertEqual(self.port['error_log'], u'')
        # Nothing the port wrote under data/ was left behind.
        self.assertEqual(self.not_copied, [])

    def test_runners_handle_every_entry(self):
        # Nothing left in the queues, nothing shunted.
        self.assertEqual(self.twin['left'], {})
        self.assertEqual(self.port['left'], {})

    # -- the commands ---------------------------------------------------

    def test_dumpdb_reads_every_file(self):
        for path, (rc, err) in sorted(self.port['dumpdb'].items()):
            self.assertEqual((rc, err), (0, u''), path)
        # The same files; the held messages are text files, which
        # dumpdb does not read.
        twin = set(p for p in self.twin['dumpdb']
                   if not re.match(r'data/heldmsg-\w+-\d+\.pck$', p))
        self.assertEqual(sorted(self.port['dumpdb']), sorted(twin))

    def test_list_members(self):
        # 2.1.39 prints a name it cannot encode for the locale with a
        # question mark per byte of a str and per character of a
        # unicode.
        for key in ('list_members', 'members_after'):
            for name in sorted(rt.LISTS):
                twin = self.twin[key][name].decode('ascii').splitlines()
                port = self.port[key][name].decode('ascii').splitlines()
                self.assertEqual(port, twin, '%s %s' % (key, name))

    def test_show_qfiles(self):
        for q in QUEUES:
            twin = sorted(canon_message(o) for o in self.twin['show_qfiles'][q])
            port = sorted(canon_message(o) for o in self.port['show_qfiles'][q])
            self.assertEqual(len(port), len(twin), q)
            for t, p in zip(twin, port):
                if t != p:
                    self.check_notice('%s/%r' % (q, [
                        l for l in t if l.startswith(('Subject:', 'To:'))]),
                        t, p)

    # -- the stored values ------------------------------------------------

    def test_stored_values(self):
        found = self.differences()
        expected = {}
        for paths in ACCEPTED.values():
            expected.update(paths)
        expected.update(self.expected_queue_differences(found))
        expected.update(self.expected_record_differences(found))
        self.assert_differences(found, expected)

    def expected_record_differences(self, found):
        out = {}
        # The held messages' file names (ACCEPTED 'held-file').
        for path in found:
            m = re.match(r"(\w+):(held/\d+/record|file:request\.pck/0/\d+/1)"
                         r"/4$", path)
            if m:
                name = m.group(1)
                out[path] = (('str', "'heldmsg-%s-2.pck'" % name),
                             ('str', "'heldmsg-%s-2.txt'" % name))
        # The message of the pending probe is stored as its text
        # (accepted).
        path = 'rtde:pending/P/joerg.gross@example.de/record/2'
        twin = self.twin_dump[path]
        self.assertTrue(twin[0].startswith('message:'), twin)
        port = self.port_dump[path]
        self.assertEqual(port[0], 'str')
        self.assertEqual(canon_message(_py2_str(self.port['dump'][path][1])),
                         twin[1])
        out[path] = (twin, port)
        return out

    def expected_queue_differences(self, found):
        """The differences in the queue entries: the message is stored as
        its text with _parsemsg True (accepted), plus those of
        FOUND_QUEUE."""
        out = {}
        for path in found:
            if not path.startswith(('rtde:queue/', 'rtru:queue/')):
                continue
            if path.endswith('/stored'):
                self.assertTrue(self.twin_dump[path][1].startswith(
                    "'Mailman.Message."), path)
                out[path] = (self.twin_dump[path], ('str', "'str'"))
            elif path.endswith("/metadata/'_parsemsg'"):
                out[path] = (('bool', 'False'), ('bool', 'True'))
        out.update(self.found_queue_differences(found))
        return out

    def found_queue_differences(self, found):
        """Found: the queued messages and their metadata that differ (see
        check_notice()), and the stripped_subject of the post that the
        incoming runner queued for the archive, the members and the news
        gateway, a Header in 2.1.39 and its str() in the port."""
        out = {}
        twin, port = self.twin_dump, self.port_dump
        post = ("rtru@localhost.localdomain|"
                "u'[\\u0420\\u0443\\u0441] \\u041f\\u0438\\u0441"
                "\\u044c\\u043c\\u043e \\u0432 \\u043e\\u0447"
                "\\u0435\\u0440\\u0435\\u0434\\u0438'")
        news = 'rtru:queue/news/' + post
        for q in ('archive', 'news', 'out'):
            p = 'rtru:queue/%s/%s/metadata/%r' % (q, post, 'stripped_subject')
            self.assertEqual(twin[p][0], 'Header')
            self.assertEqual(port[p], ('str', twin[p][1]))
            out[p] = (twin[p], port[p])
            for k in found:
                if k.startswith(p + '/chunk'):
                    self.assertIsNone(port.get(k), k)
                    out[k] = (twin[k], None)
        for q in found:
            if q.startswith(('rtde:queue/', 'rtru:queue/')) and \
                    q.endswith('/message'):
                out[q] = (twin[q], port[q])
                self.check_notice(q, twin[q][1], port[q][1])
        # The queued news post is the same as the one 2.1.39 queued.
        self.assertNotIn(news + '/message', out)
        return out

    def check_notice(self, path, twin, port):
        """The found differences of a message 2.1.39 and the port wrote
        (canon_message() forms): for an English member of a list in
        another language (us-ascii notices holding the list's text) 2.1.39
        sends the bytes of the list's charset (8bit), the port question
        marks; Russian text is wrapped by characters, not by bytes."""
        self.assertEqual(len(twin), len(port), path)
        for t, p in zip(twin, port):
            if t == p:
                continue
            if 'Dora@example.de' in path or 'John@example.com' in path:
                self.assertEqual(p, re.sub(r'[^\x00-\x7f]', '?', t), path)
            else:
                self.assertNotEqual(re.sub(r'[\x00-\x7f]', '', t), '', path)
                self.assertEqual(p.split(), t.split(), path)

    def test_stored_names_and_passwords(self):
        # What the accepted difference for names in pending and held
        # subscriptions is about: the web stores them as unicode in both.
        for name in sorted(rt.LISTS):
            addr = rt.PENDING_SUBSCRIPTION[name][0]
            p = '%s:pending/S/%s/record/1/__dict__/%r' % (name, addr,
                                                          'fullname')
            self.assertEqual(self.port_dump[p][0], 'unicode', p)
            self.assertEqual(self.port_dump[p], self.twin_dump[p], p)
            p = '%s:subscription/1/2' % name
            self.assertEqual(self.port_dump[p][0], 'unicode', p)
            self.assertEqual(self.port_dump[p], self.twin_dump[p], p)
        # The 8-bit passwords: the bytes the browser sent.
        p = 'rtde:member/anna@example.de/password'
        self.assertEqual(self.port_dump[p], ('str', "'P\\xe4sswort'"))
        p = 'rtru:member/ivanov@example.ru/password'
        self.assertEqual(self.port_dump[p],
                         ('str', _py2_repr(u'пароль'.encode('utf-8'))))
        # The passwords typed on the admin page: the SHA-1 of the bytes
        # the browser sent.
        for name in sorted(rt.LISTS):
            for attr, pw in zip(('password', 'mod_password'),
                                rt.ADMIN_PASSWORDS[name]):
                p = '%s:list/%s' % (name, attr)
                sha = hashlib.sha1(rt.form_value(pw, rt.CHARSET[name]))
                self.assertEqual(self.twin['dump'][p],
                                 ('str', repr(sha.hexdigest())), p)
                self.assertEqual(self.port_dump[p], self.twin_dump[p], p)

    def test_bounce_score(self):
        # The bounce that BounceRunner scored.
        for name, addr in sorted(rt.BOUNCE_SCORED.items()):
            p = '%s:member/%s/bounceinfo' % (name, addr)
            self.assertEqual(self.twin_dump[p][0],
                             'instance:Mailman.Bouncer._BounceInfo', p)
            self.assertEqual(self.port_dump[p], self.twin_dump[p], p)
            score = [v for k, v in self.port_dump.items()
                     if k.startswith(p + '/') and k.endswith("'score'")]
            self.assertEqual(score, [('float', '1.0')], p)

    # -- what 2.1.39 does with the data -----------------------------------

    def test_mail_sent(self):
        twin = mail_by_key(self.twin['mail'],
                           random_passwords(self.twin['dump']))
        port = mail_by_key(self.port['mail'],
                           random_passwords(self.port['dump']))
        self.assertEqual(sorted(port), sorted(twin))
        probe_notice = ('rtde-owner@localhost.localdomain',
                        u'Bounce-Benachrichtigung')
        for key in sorted(twin):
            if key == probe_notice:
                continue
            if twin[key] != port[key]:
                self.check_notice('|'.join(key), twin[key], port[key])

    def test_probe_notice(self):
        # Accepted: the probe that the port pended is stored as text, so
        # 2.1.39's notice to the owner shows it as text/plain instead of
        # message/rfc822.
        key = ('rtde-owner@localhost.localdomain', u'Bounce-Benachrichtigung')
        twin = mail_by_key(self.twin['mail'])[key]
        port = mail_by_key(self.port['mail'])[key]
        i = twin.index('-- message/rfc822')
        self.assertEqual(twin[:i], port[:i])
        self.assertEqual(port[i], '-- text/plain')
        probe = port[i + 1:]
        verp = 'rtde-bounces+joerg.gross=example.de@localhost.localdomain'
        self.assertEqual(probe[-1], u'From: MAILER-DAEMON@example.com\n'
                         u'To: %s\n'
                         u'Subject: Undelivered Mail Returned to Sender\n\n'
                         u'This is the mail system.\n' % verp)
        self.assertEqual(twin[i + 1:], (
            '-- text/plain', 'From: MAILER-DAEMON@example.com',
            'Subject: Undelivered Mail Returned to Sender',
            'To: ' + verp,
            'This is the mail system.\n'))
        # The member was disabled in both.
        self.assertEqual(self.port['probes'], ['joerg.gross@example.de'])
        self.assertEqual(self.twin['probes'], ['joerg.gross@example.de'])

    def test_news_posted(self):
        # The queued post goes out as 2.1.39's own; its Subject: is the
        # stripped_subject of the metadata (news_prefix_subject_too is
        # off).
        twin = sorted(_mask(a.decode('utf-8')) for a in self.twin['news'])
        port = sorted(_mask(a.decode('utf-8')) for a in self.port['news'])
        twin = [sorted_header_fields(re.sub(
            r'(?m)^X-Mailman-Approved-At: .*\n', '', a)) for a in twin]
        port = [sorted_header_fields(re.sub(
            r'(?m)^X-Mailman-Approved-At: .*\n', '', a)) for a in port]
        self.assertEqual(port, twin)
        queued = [a for a in port if 'news-ru@example.ru' in a]
        self.assertEqual(len(queued), 1)
        self.assertIn(u'\nSubject: =?utf-8?b?0J/QuNGB0YzQvNC+INCyINC+0YfQtdGA'
                      u'0LXQtNC4?=\n', queued[0])


def _read(path):
    if not os.path.exists(path):
        return u''
    with io.open(path, encoding='utf-8', errors='replace') as f:
        return f.read()
