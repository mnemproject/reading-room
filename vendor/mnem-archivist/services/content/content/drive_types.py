"""Moved to mnem-core: mnem_core.drive_types. Re-export kept for one release (plan B1)."""
from mnem_core.drive_types import *  # noqa: F401,F403
import mnem_core.drive_types as _m
__all__ = list(getattr(_m, '__all__', [n for n in dir(_m) if not n.startswith('_')]))
globals().update({_n: _v for _n, _v in vars(_m).items() if not _n.startswith('_') and _n not in globals() and getattr(_v, '__module__', None) == _m.__name__})
from mnem_core.drive_types import _APPLE_PLIST_DOCTYPE, _MXF_KEY, _OLE_MAGIC, _READ_BLOCK  # noqa: F401  (private names other archivist code imports)
del _m
