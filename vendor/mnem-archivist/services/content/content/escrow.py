"""Moved to mnem-core: mnem_core.escrow. This name is an alias of it."""
import sys as _sys
import mnem_core.escrow as _m
_sys.modules[__name__] = _m
