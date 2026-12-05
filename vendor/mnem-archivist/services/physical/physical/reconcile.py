"""Two-gate reconciliation: chain INTENT vs firewall CAPABILITY.

The two gates must agree, and a monitor owns the drift between them:
  - Gate 2 (chain): an address in the scribe/custodian set => *authorized* ("granted").
  - Gate 1 (firewall): the address's source can actually reach the node => *reachable*.

Drift this catches:
  - **Mode A** — granted but NOT reachable: silent denial (chain says yes, firewall says no).
  - **over-exposed** — reachable but NOT granted: capability without authorization.
  - **Mode C** — a multi-key principal that *appears* granted (some key is in the set) yet has NO
    key that is both granted AND reachable: invisible zero access (the granted key isn't reachable,
    the reachable key isn't granted).

Pure set logic; the `granted` set comes from the chain (ScribeSetMap), `reachable` from the firewall
(network_policy + node IPs). Wiring those live data sources is a separate, operator-reviewed step.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping


@dataclass(frozen=True)
class ReconcileReport:
    ok: list[str]            # granted AND reachable — effective access
    mode_a: list[str]        # granted, NOT reachable — silent denial
    over_exposed: list[str]  # reachable, NOT granted — capability without authorization

    @property
    def clean(self) -> bool:
        return not self.mode_a and not self.over_exposed


def reconcile(granted: Iterable[str], reachable: Iterable[str]) -> ReconcileReport:
    g, r = set(granted), set(reachable)
    return ReconcileReport(
        ok=sorted(g & r),
        mode_a=sorted(g - r),
        over_exposed=sorted(r - g),
    )


@dataclass(frozen=True)
class PrincipalDrift:
    principal_id: str
    reason: str


def reconcile_principals(
    principal_addrs: Mapping[str, Iterable[str]],
    granted: Iterable[str],
    reachable: Iterable[str],
) -> list[PrincipalDrift]:
    """Mode C: flag principals that appear granted (>=1 address in the set) but have NO address that
    is both granted AND reachable — i.e. invisible zero effective access."""
    g, r = set(granted), set(reachable)
    drifts: list[PrincipalDrift] = []
    for pid, addrs in principal_addrs.items():
        addrs = set(addrs)
        appears_granted = bool(addrs & g)
        has_effective = bool(addrs & g & r)
        if appears_granted and not has_effective:
            drifts.append(PrincipalDrift(
                pid, "appears granted but no granted key is reachable (Mode C: invisible zero access)"))
    return sorted(drifts, key=lambda d: d.principal_id)
