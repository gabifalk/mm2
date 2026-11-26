"""OldMailman: an installation of Mailman 2.1.39 for Python 2.7, to run
its own commands on data that the Mailman under test wrote.

It is built with tests/tools/mkoldinst.py's build() from the release's
commit (RELEASE_COMMIT) into $BUILD/py2-<release> (next to the installs
of the test runs), once: later runs reuse it while its commit and the
build shims are the same.  Building needs Python 2.7 (PYTHON2), gcc,
autoconf and make; available() says whether PYTHON2 exists.

The installation keeps its data under its prefix (lists/, data/,
qfiles/, ...).  reset() puts back the data directories as they were
after the build; the commands get the environment of run() (C.UTF-8,
UTC, the SMTP port of the test's sink in MMTEST_SMTP_PORT, and the
tests directory on PYTHONPATH for bin/withlist -r mmtest.<module>).
"""
from __future__ import print_function

import fcntl
import io
import os
import shutil
import subprocess
import sys

from mmtest import env

PYTHON2 = '/usr/bin/python2'
RELEASE = '2.1.39'
RELEASE_COMMIT = '76a05766'
TESTS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOLS = os.path.join(TESTS, 'tools')
DATA_DIRS = ['archives', 'data', 'lists', 'locks', 'logs', 'qfiles', 'spam']

MM_CFG = '''
# Added by tests/mmtest/oldmailman.py
import os
SMTPHOST = '127.0.0.1'
SMTPPORT = int(os.environ.get('MMTEST_SMTP_PORT', '9'))
MTA = None
DMARC_ORGANIZATIONAL_DOMAIN_DATA_URL = None
VERP_PROBES = Yes
'''


def available():
    return os.path.exists(PYTHON2)


def _mkoldinst():
    if TOOLS not in sys.path:
        sys.path.insert(0, TOOLS)
    import mkoldinst
    return mkoldinst


class OldMailman(object):
    def __init__(self, base=None):
        if base is None:
            base = os.path.join(os.path.dirname(env.PREFIX),
                                'py2-' + RELEASE)
        self.base = base
        self.prefix = os.path.join(base, 'inst')
        self.pristine = os.path.join(base, 'pristine')
        self.env = dict(os.environ)
        self.env.update({'LC_ALL': 'C.UTF-8', 'LANG': 'C.UTF-8',
                         'TZ': 'UTC', 'PYTHONDONTWRITEBYTECODE': '1',
                         'PYTHONPATH': TESTS})
        for key in ('PYTHONHOME', 'PYTHONSTARTUP', 'MMTEST_PREFIX'):
            self.env.pop(key, None)

    # -- building -----------------------------------------------------------

    def _stamp(self):
        mk = _mkoldinst()
        with io.open(mk.__file__, 'rb') as f:
            import hashlib
            digest = hashlib.sha1(f.read() + MM_CFG.encode()).hexdigest()
        return '%s %s\n' % (RELEASE_COMMIT, digest)

    def ensure(self):
        """Build the installation unless it exists for this commit and
        these shims; raise RuntimeError with the end of the log if the
        build fails."""
        os.makedirs(self.base, exist_ok=True)
        stamp_path = os.path.join(self.base, 'built')
        stamp = self._stamp()
        with open(os.path.join(self.base, '.lock'), 'w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if os.path.exists(stamp_path):
                with io.open(stamp_path) as f:
                    if f.read() == stamp:
                        return
                os.remove(stamp_path)
            self._build()
            with io.open(stamp_path, 'w') as f:
                f.write(stamp)

    def _build(self):
        mk = _mkoldinst()
        src = os.path.join(self.base, 'src')
        for d in (src, self.prefix, self.pristine):
            shutil.rmtree(d, ignore_errors=True)
        os.makedirs(src)
        logpath = os.path.join(self.base, 'build.log')
        try:
            with io.open(logpath, 'w', encoding='utf-8') as log:
                mk.export(RELEASE_COMMIT, src)
                mk.build(src, self.prefix, log, PYTHON2)
        except mk.BuildError as e:
            raise RuntimeError('building Mailman %s failed: %s (log: %s)'
                               % (RELEASE, e, logpath))
        with open(os.path.join(self.prefix, 'Mailman', 'mm_cfg.py'),
                  'a') as f:
            f.write(MM_CFG)
        os.makedirs(self.pristine)
        for d in DATA_DIRS:
            top = os.path.join(self.prefix, d)
            if os.path.isdir(top):
                shutil.copytree(top, os.path.join(self.pristine, d),
                                symlinks=True)

    # -- using --------------------------------------------------------------

    def reset(self):
        """The data directories as they were after the build."""
        for d in DATA_DIRS:
            top = os.path.join(self.prefix, d)
            shutil.rmtree(top, ignore_errors=True)
            saved = os.path.join(self.pristine, d)
            if os.path.isdir(saved):
                shutil.copytree(saved, top, symlinks=True)

    def path(self, *parts):
        return os.path.join(self.prefix, *parts)

    def run(self, name, *args, **kw):
        """Run bin/<name> with Python 2.7; return (rc, stdout bytes,
        stderr bytes)."""
        stdin = kw.pop('stdin', None)
        extra = kw.pop('env', None) or {}
        assert not kw, kw
        e = dict(self.env)
        e.update(extra)
        p = subprocess.Popen([PYTHON2, self.path('bin', name)] + list(args),
                             cwd=self.prefix, env=e,
                             stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        out, err = p.communicate(stdin or b'')
        return p.returncode, out, err

    def log(self, name):
        path = self.path('logs', name)
        if not os.path.exists(path):
            return u''
        with io.open(path, encoding='utf-8', errors='replace') as f:
            return f.read()
