"""Moved to mnem-core: mnem_core.record_vocab. Re-export kept for one release (plan B1)."""
from mnem_core.record_vocab import *  # noqa: F401,F403
import mnem_core.record_vocab as _m
__all__ = list(getattr(_m, '__all__', [n for n in dir(_m) if not n.startswith('_')]))
globals().update({_n: _v for _n, _v in vars(_m).items() if not _n.startswith('_') and _n not in globals() and getattr(_v, '__module__', None) == _m.__name__})
del _m
