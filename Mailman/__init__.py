# Copyright (C) 1998-2018 by the Free Software Foundation, Inc.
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

from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import sys
from collections.abc import Sequence
from types import ModuleType


class _AliasLoader(importlib.abc.Loader):
    """Hand out an already imported module under another name.

    The module is imported by create_module(), not by the finder: code
    that runs during that import may import the bare name itself, and
    that nested import must find nothing in sys.modules yet and must be
    resolved by the import system again, after the finder returned.
    """

    def create_module(
            self, spec: importlib.machinery.ModuleSpec) -> ModuleType:
        try:
            module = importlib.import_module('Mailman.' + spec.name)
        except BaseException:
            # A nested import of the bare name has put the half
            # initialised module into sys.modules; the import system
            # does not remove it, as create_module() failed.
            sys.modules.pop(spec.name, None)
            raise
        self.spec = module.__spec__
        return module

    def exec_module(self, module: ModuleType) -> None:
        # The import system has just set __spec__ to the alias's; put the
        # real one back, for importlib.reload() and pickling by reference.
        module.__spec__ = self.spec


class _SiteFileFinder(importlib.abc.MetaPathFinder):
    """Resolve the bare names Defaults and mm_cfg to Mailman's modules.

    A site's mm_cfg.py begins with "from Defaults import *" and a list's
    extend.py may "import mm_cfg", which Python 2 resolved implicitly
    inside the package.
    """

    names = ('Defaults', 'mm_cfg')

    def find_spec(self, fullname: str, path: Sequence[str] | None = None,
                  target: ModuleType | None = None
                  ) -> importlib.machinery.ModuleSpec | None:
        if path is not None or fullname not in self.names:
            return None
        return importlib.machinery.ModuleSpec(fullname, _AliasLoader())


# Not isinstance(): reloading this module makes a new class.
if not any(type(f).__name__ == '_SiteFileFinder' for f in sys.meta_path):
    sys.meta_path.insert(0, _SiteFileFinder())
