"""Moved to mnem-core: mnem_core.serving. This name is an alias of it."""
import sys as _sys
import mnem_core.serving as _m
_sys.modules[__name__] = _m
