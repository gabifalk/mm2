"""The bare-name imports of site files: "from Defaults import *" in
Mailman/mm_cfg.py (and "import mm_cfg" in a list's extend.py).

Python 3 has no implicit relative import, so importing the package
Mailman installs a finder that serves the top-level names Defaults and
mm_cfg with the modules Mailman.Defaults and Mailman.mm_cfg.  Every test
runs its code in a subprocess, because the modules are cached, with the
install's bin/ on the path and "import paths" first, as the real
scripts do.  A test that needs another mm_cfg.py builds a temporary
Mailman package of symlinks to the installed files plus its own
mm_cfg.py; the installed one is never touched.
"""
from __future__ import print_function

import os
import subprocess
import tempfile
import textwrap
import shutil
import unittest

from mmtest import env

PRELUDE = '''
import sys
sys.path.insert(0, %r)
import paths
''' % env.bin_path('')

# The text of mm_cfg.py.dist.in without its comments: the docstring, then
# the import, which is the layout of the mm_cfg.py of 2.1.5.
OLD_LAYOUT = '''\
"""This module contains your site-specific settings."""

###############################################
# Here's where we get the distributed defaults.

from Defaults import *

##################################################
# Put YOUR site-specific settings below this line.
'''

# Appended to a test's mm_cfg.py: count the runs of its body.
COUNT_RUNS = '''
import builtins
builtins.MM_CFG_RUNS = getattr(builtins, 'MM_CFG_RUNS', 0) + 1
'''


def run_python(code, prefix_dir=None):
    """Run code in a fresh interpreter and return its stdout, stripped.

    With prefix_dir, that directory goes first on sys.path after
    "import paths", so that its Mailman package is the one imported.
    """
    head = PRELUDE
    if prefix_dir:
        head += 'sys.path.insert(0, %r)\n' % prefix_dir
    proc = subprocess.run([env.PYTHON, '-c', head + textwrap.dedent(code)],
                          capture_output=True, text=True,
                          env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
    if proc.returncode != 0:
        raise AssertionError('rc=%d\n%s' % (proc.returncode, proc.stderr))
    return proc.stdout.strip()


class SiteFilesTest(unittest.TestCase):

    def site_with_mm_cfg(self, text):
        """Return a directory holding a Mailman package that is the
        installed one except for its mm_cfg.py, which has text."""
        top = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, top)
        pkg = os.path.join(top, 'Mailman')
        os.mkdir(pkg)
        real = os.path.join(env.PREFIX, 'Mailman')
        for name in os.listdir(real):
            if name in ('mm_cfg.py', '__pycache__') or name.endswith('.pyc'):
                continue
            os.symlink(os.path.join(real, name), os.path.join(pkg, name))
        with open(os.path.join(pkg, 'mm_cfg.py'), 'w') as fp:
            fp.write(text)
        return top

    def test_installed_mm_cfg_imports_unchanged(self):
        out = run_python('''
            from Mailman import mm_cfg, Defaults
            print(mm_cfg.SMTPHOST, mm_cfg.DEFAULT_EMAIL_HOST ==
                  Defaults.DEFAULT_EMAIL_HOST, mm_cfg.__name__)
            ''')
        self.assertEqual(out, '127.0.0.1 True Mailman.mm_cfg')

    def test_defaults_has_one_module_object_under_both_names(self):
        out = run_python('''
            import Mailman
            import Defaults, Mailman.Defaults
            print(Defaults is Mailman.Defaults)
            print(sys.modules['Defaults'] is sys.modules['Mailman.Defaults'])
            print(Defaults.__name__, Defaults.__spec__.name)
            print(Defaults.__file__ == Mailman.Defaults.__file__)
            ''')
        self.assertEqual(out.splitlines(), [
            'True', 'True', 'Mailman.Defaults Mailman.Defaults', 'True'])

    def test_the_other_order_gives_the_same_object(self):
        out = run_python('''
            import Mailman.Defaults, Defaults
            print(Defaults is Mailman.Defaults)
            ''')
        self.assertEqual(out, 'True')

    def test_mm_cfg_value_set_on_the_package_module_is_read_back(self):
        out = run_python('''
            import Mailman
            import mm_cfg
            from Mailman import mm_cfg as pkg
            print(mm_cfg is pkg, mm_cfg.__name__)
            pkg.A_NEW_SETTING = 42
            print(mm_cfg.A_NEW_SETTING)
            mm_cfg.SMTPHOST = 'elsewhere'
            print(pkg.SMTPHOST)
            ''')
        self.assertEqual(out.splitlines(),
                         ['True Mailman.mm_cfg', '42', 'elsewhere'])

    def test_a_module_body_runs_once_whatever_the_names_used(self):
        top = self.site_with_mm_cfg(OLD_LAYOUT + COUNT_RUNS)
        out = run_python('''
            import builtins
            import Mailman
            import mm_cfg, Mailman.mm_cfg, Defaults, Mailman.Defaults
            from Mailman import mm_cfg as again
            import mm_cfg as third
            print(builtins.MM_CFG_RUNS)
            ''', prefix_dir=top)
        self.assertEqual(out, '1')

    def nested_site(self, tail=''):
        """A site whose mm_cfg.py imports a helper that imports mm_cfg.

        Return (site, helper dir); the body of mm_cfg.py counts its runs
        in builtins.MM_CFG_RUNS."""
        top = self.site_with_mm_cfg(OLD_LAYOUT + COUNT_RUNS +
                                    'import helper\n' + tail)
        helpers = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, helpers)
        with open(os.path.join(helpers, 'helper.py'), 'w') as fp:
            fp.write('import mm_cfg\n')
        return top, helpers

    def test_a_module_importing_itself_by_bare_name_is_one_object(self):
        for first in ('mm_cfg', 'Mailman.mm_cfg'):
            top, helpers = self.nested_site()
            out = run_python('''
                import builtins
                sys.path.insert(0, %r)
                import Mailman
                import %s
                import mm_cfg as bare
                import Mailman.mm_cfg as pkg
                print(bare is pkg, builtins.MM_CFG_RUNS)
                print(sys.modules['Mailman.mm_cfg'] is pkg,
                      sys.modules['mm_cfg'] is pkg)
                ''' % (helpers, first), prefix_dir=top)
            self.assertEqual(out.splitlines(), ['True 1', 'True True'],
                             first)

    def test_a_failed_import_leaves_no_module_under_either_name(self):
        # Only the bare name first: a nested bare import under a failing
        # Mailman.mm_cfg import is Python's own circular import and is
        # not undone by the finder, which is not involved in the outer one.
        top, helpers = self.nested_site('raise RuntimeError("boom")\n')
        out = run_python('''
            import builtins
            sys.path.insert(0, %r)
            import Mailman
            for attempt in (1, 2):
                try:
                    import mm_cfg
                except RuntimeError as e:
                    print('raised', e)
                else:
                    print('imported')
                print(sorted(n for n in ('mm_cfg', 'Mailman.mm_cfg',
                                         'Defaults')
                             if n in sys.modules))
            print(builtins.MM_CFG_RUNS)
            ''' % helpers, prefix_dir=top)
        self.assertEqual(out.splitlines(), [
            'raised boom', "['Defaults']", 'raised boom', "['Defaults']",
            '2'])

    def test_module_attributes_are_those_of_the_package_module(self):
        out = run_python('''
            import Mailman.mm_cfg, Mailman.Defaults
            # The import system is documented to stop setting __package__
            # in a later Python; __spec__.parent says the same.
            def package(m):
                return getattr(m, '__package__', m.__spec__.parent)
            before = [(m.__name__, m.__spec__, m.__loader__, package(m),
                       m.__file__) for m in (Mailman.mm_cfg,
                                             Mailman.Defaults)]
            import mm_cfg, Defaults
            after = [(m.__name__, m.__spec__, m.__loader__, package(m),
                      m.__file__) for m in (mm_cfg, Defaults)]
            print(before == after)
            print(mm_cfg.__spec__.name, Defaults.__spec__.name)
            ''')
        self.assertEqual(out.splitlines(),
                         ['True', 'Mailman.mm_cfg Mailman.Defaults'])

    def test_reload_and_pickling_by_reference_work(self):
        top = self.site_with_mm_cfg(OLD_LAYOUT + COUNT_RUNS +
                                    'RUN = builtins.MM_CFG_RUNS\n')
        out = run_python('''
            import importlib, pickle
            import Mailman
            import Defaults, mm_cfg
            real = Defaults.DEFAULT_EMAIL_HOST
            Defaults.DEFAULT_EMAIL_HOST = 'changed'
            importlib.reload(Defaults)    # runs Defaults.py again, in place
            print(sys.modules['Defaults'] is sys.modules['Mailman.Defaults'],
                  Defaults.DEFAULT_EMAIL_HOST == real, Defaults.__name__)
            print(mm_cfg.RUN)
            importlib.reload(mm_cfg)      # runs mm_cfg.py again, in place
            print(sys.modules['mm_cfg'] is sys.modules['Mailman.mm_cfg'],
                  mm_cfg.__name__, mm_cfg.RUN)
            # an object of the module is pickled by reference
            def f(): pass
            f.__module__, f.__qualname__ = 'Defaults', 'f'
            Defaults.f = f
            print(pickle.loads(pickle.dumps(f)) is f)
            ''', prefix_dir=top)
        self.assertEqual(out.splitlines(), [
            'True True Mailman.Defaults', '1', 'True Mailman.mm_cfg 2',
            'True'])

    def test_importing_the_package_alone_imports_neither_module(self):
        out = run_python('''
            import Mailman
            print([n for n in ('Defaults', 'mm_cfg', 'Mailman.Defaults',
                               'Mailman.mm_cfg') if n in sys.modules])
            ''')
        self.assertEqual(out, '[]')

    def test_the_finder_is_installed_once_and_first(self):
        out = run_python('''
            import importlib, Mailman
            def count():
                return [type(f).__name__ for f in sys.meta_path
                        if hasattr(f, 'find_spec')
                        and f.__class__.__module__ == 'Mailman']
            before = count()
            importlib.reload(Mailman)
            print(len(before), count() == before,
                  type(sys.meta_path[0]).__module__)
            ''')
        self.assertEqual(out, '1 True Mailman')

    def test_other_names_are_not_served(self):
        out = run_python('''
            import Mailman
            for name in ('Utils', 'Errors', 'Mailman', 'no_such_module_xyz'):
                try:
                    __import__(name)
                except ImportError:
                    print(name, 'ImportError')
                else:
                    print(name, 'imported')
            ''')
        self.assertEqual(out.splitlines(), [
            'Utils ImportError', 'Errors ImportError',
            'Mailman imported', 'no_such_module_xyz ImportError'])

    def test_a_top_level_module_on_the_path_does_not_shadow_the_finder(self):
        shadow = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, shadow)
        with open(os.path.join(shadow, 'Defaults.py'), 'w') as fp:
            fp.write('SHADOW = True\n')
        out = run_python('''
            sys.path.insert(0, %r)
            import Mailman, Defaults
            print(Defaults is Mailman.Defaults, hasattr(Defaults, 'SHADOW'))
            ''' % shadow)
        self.assertEqual(out, 'True False')

    def test_mm_cfg_of_2_1_5_layout_with_overrides_loads(self):
        top = self.site_with_mm_cfg(OLD_LAYOUT + textwrap.dedent('''
            DEFAULT_EMAIL_HOST = 'lists.example.org'
            SMTPPORT = 2525
            '''))
        out = run_python('''
            import Mailman.mm_cfg, Mailman.Defaults, mm_cfg
            print(Mailman.mm_cfg.__file__.startswith(%r))
            print(mm_cfg is Mailman.mm_cfg)
            print(mm_cfg.DEFAULT_EMAIL_HOST, mm_cfg.SMTPPORT)
            print(Mailman.Defaults.DEFAULT_EMAIL_HOST)
            print(mm_cfg.VERSION == Mailman.Defaults.VERSION)
            ''' % top, prefix_dir=top)
        lines = out.splitlines()
        self.assertEqual(lines[:2], ['True', 'True'])
        self.assertEqual(lines[2], 'lists.example.org 2525')
        self.assertNotEqual(lines[3], 'lists.example.org')
        self.assertEqual(lines[4], 'True')
        # the installed mm_cfg.py was not the one used and is unchanged
        with open(os.path.join(env.PREFIX, 'Mailman', 'mm_cfg.py')) as fp:
            self.assertNotIn('lists.example.org', fp.read())


if __name__ == '__main__':
    unittest.main()
