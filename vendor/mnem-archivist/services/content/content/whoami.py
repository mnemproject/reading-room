"""Moved to mnem-core: mnem_core.whoami. This name is an alias of it."""
import sys as _sys
import mnem_core.whoami as _m
_sys.modules[__name__] = _m
