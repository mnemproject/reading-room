"""Moved to mnem-core: mnem_core.kilai_window (B11 wave c). This name is an alias of it (tests patch it). The archivist's
stack builder, index factories and window committer are registered with mnem-core when the `bootstrap` package is
imported (bootstrap/__init__.py, bootstrap.core_wiring)."""
import sys as _sys
import mnem_core.kilai_window as _m
_sys.modules[__name__] = _m
