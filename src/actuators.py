"""
Mitigation actuators.

These are MOCKED — they log what would have happened. In production,
wire each one to your actual control plane:
  - rate_limit  -> Juniper firewall filter / Cisco policer / FRR
  - null_route  -> BGP RTBH via your route server
  - ecn_mark    -> switch QoS profile update (via NETCONF / gNMI)
  - bgp_drain   -> raise LOCAL_PREF to let a peer take over
  - replace_optics -> ticket into your NOC

Every action goes through `approve_and_execute`, which enforces the
human-in-the-loop gate for anything marked `requires_approval: true`.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Optional


log = logging.getLogger(__name__)


@dataclass
class ActionResult:
    action: str
    target: str
    status: str               # "executed" | "pending_approval" | "rejected" | "failed"
    detail: str
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


# ---------------------------------------------------------------------------
# Individual actuator stubs
# ---------------------------------------------------------------------------
def rate_limit(target: str, pps_cap: int = 1_000_000) -> ActionResult:
    log.info(f"[MOCK] rate_limit {target} @ {pps_cap} pps")
    return ActionResult("rate_limit", target, "executed",
                        f"Applied {pps_cap} pps ingress policer")


def null_route(target: str) -> ActionResult:
    log.info(f"[MOCK] null_route {target}")
    return ActionResult("null_route", target, "executed",
                        f"BGP RTBH announcement sent for {target}")


def ecn_mark(target: str) -> ActionResult:
    log.info(f"[MOCK] ecn_mark on {target}")
    return ActionResult("ecn_mark", target, "executed",
                        f"ECN marking enabled on {target}")


def bgp_drain(target: str) -> ActionResult:
    log.info(f"[MOCK] bgp_drain {target}")
    return ActionResult("bgp_drain", target, "executed",
                        f"LOCAL_PREF lowered; traffic shifting off {target}")


def replace_optics(target: str) -> ActionResult:
    log.info(f"[MOCK] replace_optics ticket created for {target}")
    return ActionResult("replace_optics", target, "executed",
                        f"NOC ticket opened for {target} transceiver swap")


def investigate(target: str) -> ActionResult:
    log.info(f"[MOCK] investigate {target}")
    return ActionResult("investigate", target, "executed",
                        f"Deep-dive notebook/dashboard opened on {target}")


ACTUATORS: dict[str, Callable[..., ActionResult]] = {
    "rate_limit": rate_limit,
    "null_route": null_route,
    "ecn_mark": ecn_mark,
    "bgp_drain": bgp_drain,
    "replace_optics": replace_optics,
    "investigate": investigate,
}


# ---------------------------------------------------------------------------
# Approval gate
# ---------------------------------------------------------------------------
def approve_and_execute(
    action_spec: dict,
    approver: Optional[Callable[[dict], bool]] = None,
) -> ActionResult:
    """
    action_spec schema (matches LLM output):
      {"action": "rate_limit", "target": "leaf1-spine2",
       "rationale": "...", "requires_approval": true}

    `approver` is a callable(action_spec) -> bool. Default: auto-approve
    only `investigate` (read-only). Everything else goes to pending.
    """
    name = action_spec.get("action", "")
    target = action_spec.get("target", "")
    requires = action_spec.get("requires_approval", True)

    if name not in ACTUATORS:
        return ActionResult(name, target, "failed", f"unknown action {name}")

    if requires:
        ok = approver(action_spec) if approver else False
        if not ok:
            return ActionResult(name, target, "pending_approval",
                                action_spec.get("rationale", ""))

    return ACTUATORS[name](target)


# Example approvers you can plug in
def auto_approve_readonly(spec: dict) -> bool:
    return spec.get("action") == "investigate"


def auto_approve_all(spec: dict) -> bool:
    """Only for the demo / test harness — NEVER in production."""
    return True
