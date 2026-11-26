# mm_cfg.py does "from Defaults import *", resolved at run time by the
# import hook in Mailman/__init__.py; this tells mypy the same.
from Mailman.Defaults import *
