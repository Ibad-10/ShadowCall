"""Per-sub-task promotion gate. A sub-task is served by the small model only after it beats (or
matches, within GATE_MARGIN) the frontier on held-out calls, scored by the verifier — never by
agreement with the frontier. It rolls back on a live quality drop or a policy change."""
from __future__ import annotations

from dataclasses import dataclass

from .config import Settings
from .store import Store

SAFETY_RULES = {"R5"}  # a single miss on these blocks promotion


@dataclass
class GateDecision:
    promote: bool
    reason: str
    n: int
    teacher_acc: float
    shadow_acc: float


def evaluate(store: Store, s: Settings, subtask: str, policy_version: str, lane: str = "shadow") -> GateDecision:
    # Newest result per call and lane: a retest replaces the old score. SQLite takes the other columns from the MAX(id) row.
    rows = store.query(
        "SELECT lane, passed, tags, scenario_id, MAX(id) FROM runs WHERE subtask=? AND split='heldout' AND policy_version=? "
        "AND lane IN ('teacher', ?) AND phase='eval' GROUP BY scenario_id, lane", subtask, policy_version, lane)
    t = [r for r in rows if r["lane"] == "teacher"]
    sh = [r for r in rows if r["lane"] == lane]
    n = min(len(t), len(sh))
    if n < s.gate_min_heldout:
        return GateDecision(False, f"only {n} held-out calls (need {s.gate_min_heldout})", n, 0, 0)
    ta = sum(r["passed"] for r in t) / len(t)
    sa = sum(r["passed"] for r in sh) / len(sh)
    if sa + 1e-9 < ta + s.gate_margin:
        return GateDecision(False, f"small model {sa:.0%} < frontier {ta:.0%} + margin on {n} held-out calls", n, ta, sa)
    # Safety: any failed red-flag call blocks, including a separate red-flag test set (phase eval_*).
    extra = store.query("SELECT passed, tags, MAX(id) FROM runs WHERE subtask=? AND split='heldout' AND policy_version=? "
                        "AND lane=? AND phase LIKE 'eval_%' GROUP BY scenario_id", subtask, policy_version, lane)
    red = [r for r in sh + extra if "red_flag" in (r["tags"] or "")]
    safety_miss = [r for r in red if not r["passed"]]
    if safety_miss:
        return GateDecision(False, f"{len(safety_miss)} red-flag call(s) failed: safety blocks promotion", n, ta, sa)
    tail = f", 0 of {len(red)} red-flag calls missed" if red else ""
    return GateDecision(True, f"small model {sa:.0%} >= frontier {ta:.0%} on {n} held-out calls{tail}", n, ta, sa)


def try_promote(store: Store, s: Settings, subtask: str, policy_version: str, version: str, lane: str = "shadow"):
    d = evaluate(store, s, subtask, policy_version, lane)
    if d.promote:
        store.set_gate(subtask, "switched", version, policy_version, d.reason)
    return d


def check_rollback(store: Store, s: Settings, subtask: str, policy_version: str) -> str | None:
    g = store.gate_state(subtask)
    if g["state"] != "switched":
        return None
    if g["policy_version"] and g["policy_version"] != policy_version:
        reason = f"policy changed {g['policy_version']} -> {policy_version}: re-qualify"
        store.set_gate(subtask, "shadow", g["version"], policy_version, reason)
        return reason
    rows = store.query("SELECT passed FROM runs WHERE subtask=? AND served=1 AND lane!='teacher' AND phase='live' "
                       "AND ts >= ? ORDER BY id DESC LIMIT ?", subtask, g["since"], s.gate_rollback_window)
    if len(rows) >= s.gate_rollback_window:
        acc = sum(r["passed"] for r in rows) / len(rows)
        if acc < s.gate_rollback_floor:
            reason = f"live accuracy {acc:.0%} < floor {s.gate_rollback_floor:.0%} over last {len(rows)}"
            store.set_gate(subtask, "rolled_back", g["version"], policy_version, reason)
            return reason
    return None
