"""Moved to mnem-core: mnem_core.nickname (the machine nickname, the one validator for `profile.device`). This name is an alias of it."""
import sys as _sys
import mnem_core.nickname as _m
_sys.modules[__name__] = _m
