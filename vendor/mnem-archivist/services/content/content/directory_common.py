"""Moved to mnem-core: mnem_core.directory_common. Re-export kept for one release (plan B1)."""
from mnem_core.directory_common import *  # noqa: F401,F403
import mnem_core.directory_common as _m
__all__ = list(getattr(_m, '__all__', [n for n in dir(_m) if not n.startswith('_')]))
globals().update({_n: _v for _n, _v in vars(_m).items() if not _n.startswith('_') and _n not in globals() and getattr(_v, '__module__', None) == _m.__name__})
from mnem_core.directory_common import _NS_SEGMENT_RE, _envelope, _s, _shard_ss58  # noqa: F401  (private names other archivist code imports)
del _m
