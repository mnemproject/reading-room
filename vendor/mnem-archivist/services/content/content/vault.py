"""Moved to mnem-core: mnem_core.vault. This name is an alias of it: the moved ops flows (mnem_core.ops, B11 wave d)
call mnem_core.vault, and a test that patches content.vault must reach them."""
import sys as _sys
import mnem_core.vault as _m
_sys.modules[__name__] = _m
