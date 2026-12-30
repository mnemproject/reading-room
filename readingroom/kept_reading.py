"""A reading of the chain that a page shows again without asking (the front page plan: "the timer goes").

The bar at the top (/api/chain) and the watch on a low balance (/top-up) show what was last read, with when. A reading stands
until something here may have cost MAI on that archive, and for a day at most. What a person asks for is always read now.
"""
from __future__ import annotations

DAY = 86400.0
#: a balance read this soon after an act was let in may still be the one from before it
SETTLES = 60.0


def stands(at: float, acted: float, now: float, most: float = DAY) -> bool:
    """Whether a reading taken `at` may be shown again; `acted`: when the room last did something on that chain (0: never).
    A time still to come is a clock that was set back, and says nothing."""
    return 0 <= now - at < most and not (acted and at < acted + SETTLES)
