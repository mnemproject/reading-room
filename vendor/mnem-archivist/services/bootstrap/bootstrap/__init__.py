"""Clean-slate bootstrap: stand the archiving stack up from the repo."""

# B11 wave c: `plan`, `kilai_window` and `kilai` live in mnem-core, which reaches `build_stack`, the index and the
# window committer only through what is registered with it. Registering here (cheap: nothing heavy is imported)
# means any import of a `bootstrap` module, the aliases included, gives core the archivist's real ones.
from . import core_wiring as _core_wiring

_core_wiring.install()
del _core_wiring
