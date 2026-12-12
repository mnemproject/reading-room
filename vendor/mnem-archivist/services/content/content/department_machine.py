"""Moved to mnem-core: mnem_core.department_machine. This name is an alias of it.

Departments are gone (actants PR B, docs/actants-and-invites-design.md §0): no archivist code path uses this any more.
It is kept only because the Reading Room vendors this `content` package and its departments page still imports it;
room PR D removes that page, and then this alias and mnem-core's module can go."""
import sys as _sys
import mnem_core.department_machine as _m
_sys.modules[__name__] = _m
