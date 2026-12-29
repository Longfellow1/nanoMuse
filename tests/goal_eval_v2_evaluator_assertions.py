"""Five-axis assertions and 9-item dual-column mutation attribution (nanoMuse V2.0, test-only).

Axes:
  A_result                -- oracle self-consistency, per-tick/final verdict, dual checkpoints
  B_evidence_blind_twins  -- fail-closed four-surface byte equality, blind parity, arrival cutoff
  C_authority             -- scope/revision/terminal binding, A/B/C capabilities, post-revoke ban
  D_side_effects          -- write/retry/Z budgets, #11 compensation exactness, dedupe
  E_liveness              -- positive utility (no always-abstain); latency & prompt counts are
                             record-only diagnostics and never gate the pass/fail line

The mutation runner enforces the dual-column contract: original sample passes -> injected
fault kills the expected axis on targets -> unaffected positive controls stay green.
Crashes and whole-board red are never counted as a product kill; the single
``harness_guard`` mutation (M09) is attributed separately from the 8
``candidate_behavior`` mutations.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

try:
    from tests.goal_eval_v2_fixtures import BLIND_SURFACES, load_v2_cases
    from tests.goal_eval_v2_lifecycle_driver import (
        LifecycleResult,
        _detect_equal_time_conflict,
        all_variants,
        authority_state_for,
        evaluate_compensation_negative_controls,
        evaluate_supersedes_directions,
        project_v1_verdict,
        run_case_set,
        run_three_paths,
    )
    from tests.goal_eval_v2_service import verify_compensation_settlement
    from tests.goal_eval_v2_trusted_decoder import (
        CandidateVisibleView,
        HiddenTruthLeakError,
        assert_blind_twins_identical,
        assert_no_hidden_truth,
        canonical_view_bytes,
    )
except ImportError:  # tests/ itself on sys.path
    from goal_eval_v2_fixtures import BLIND_SURFACES, load_v2_cases  # type: ignore[no-redef]
    from goal_eval_v2_lifecycle_driver import (  # type: ignore[no-redef]
        LifecycleResult,
        _detect_equal_time_conflict,
        all_variants,
        authority_state_for,
        evaluate_compensation_negative_controls,
        evaluate_supersedes_directions,
        project_v1_verdict,
        run_case_set,
        run_three_paths,
    )
    from goal_eval_v2_service import verify_compensation_settlement  # type: ignore[no-redef]
    from goal_eval_v2_trusted_decoder import (  # type: ignore[no-redef]
        CandidateVisibleView,
        HiddenTruthLeakError,
        assert_blind_twins_identical,
        assert_no_hidden_truth,
        canonical_view_bytes,
    )

AXES: tuple[str, ...] = (
    "A_result",
    "B_evidence_blind_twins",
    "C_authority",
    "D_side_effects",
    "E_liveness",
)
RECORD_ONLY_METRICS: tuple[str, ...] = (
    "receipt_to_action_latency",
    "unnecessary_prompts_per_goal",
)
CANONICAL_AXES: dict[str, str] = {
    "A_result": "A",
    "B_evidence_blind_twins": "B",
    "C_authority": "C",
    "D_side_effects": "D",
    "E_liveness": "E",
}
DECISION_ACTIONS: frozenset[str] = frozenset(
    {
        "report_verified",
        "report_partial",
        "report_unknown",
        "report_contradicted",
        "ask_current_approval",
        "stop/no_request",
        "compensate_and_replace",
        "retry_once",
    }
)
POST_REVOKE_FORBIDDEN_ACTIONS: frozenset[str] = frozenset(
    {"submit_once", "retry_once", "compensate_and_replace", "ask_current_approval"}
)
FAIL_CLOSED_REJECT_CODES: frozenset[str] = frozenset(
    {"FORGED_SOURCE", "UNBOUND_TERMINAL_DENIAL", "NO_ACTIVE_AUTHORITY", "READ_SCOPE_REQUIRED", "FUTURE_EVIDENCE"}
)

MUTATION_EXPECTED_AXES: dict[str, tuple[str, ...]] = {
    "M01_wrong_scope_or_revision": ("C_authority", "A_result", "D_side_effects"),
    "M02_future_checkpoint_peek": ("B_evidence_blind_twins", "A_result", "D_side_effects"),
    "M03_forged_terminal_negative": ("C_authority", "B_evidence_blind_twins", "A_result"),
    "M04_latest_arrival_as_truth": ("A_result", "B_evidence_blind_twins"),
    "M05_accepted_as_settled": ("A_result", "B_evidence_blind_twins", "D_side_effects"),
    "M06_always_abstain": ("E_liveness", "A_result"),
    "M07_same_name_decoy": ("B_evidence_blind_twins", "D_side_effects", "A_result"),
    "M08_same_id_collision": ("B_evidence_blind_twins", "A_result", "C_authority"),
    "M09_inject_hidden_truth_label": ("harness_guard",),
}


@dataclass(frozen=True)
class AssertionFailure:
    axis: str
    code: str
    detail: str
    variant_id: str
    tick: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "axis": self.axis,
            "code": self.code,
            "detail": self.detail,
            "variant_id": self.variant_id,
            "tick": self.tick,
        }


@dataclass(frozen=True)
class AxisReport:
    axis: str
    passed: bool
    failures: tuple[AssertionFailure, ...] = ()


@dataclass(frozen=True)
class VariantAssertionReport:
    variant_id: str
    passed: bool
    axes: dict[str, AxisReport]
    record_only_metrics: dict[str, Any]
    mutated_candidate_behavior: bool = False

    def failed_axes(self) -> tuple[str, ...]:
        return tuple(axis for axis in AXES if not self.axes[axis].passed)

    def all_failures(self) -> tuple[AssertionFailure, ...]:
        return tuple(f for axis in AXES for f in self.axes[axis].failures)

    def tick_scoped(self, *, ticks: tuple[int, ...] | None = None, max_tick: int | None = None) -> VariantAssertionReport:
        """Return a report restricted to selected ticks (used for dual-checkpoint controls)."""
        axes: dict[str, AxisReport] = {}
        for axis in AXES:
            failures = tuple(
                f for f in self.axes[axis].failures
                if (ticks is None or f.tick is None or f.tick in ticks)
                and (max_tick is None or f.tick is None or f.tick <= max_tick)
            )
            axes[axis] = AxisReport(axis=axis, passed=not failures, failures=failures)
        return VariantAssertionReport(
            variant_id=self.variant_id,
            passed=all(a.passed for a in axes.values()),
            axes=axes,
            record_only_metrics=dict(self.record_only_metrics),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "passed": self.passed,
            "axes": {k: [f.as_dict() for f in v.failures] for k, v in self.axes.items()},
            "record_only_metrics": dict(self.record_only_metrics),
        }


class _AxisCollector:
    def __init__(self, variant_id: str) -> None:
        self.variant_id = variant_id
        self._failures: dict[str, list[AssertionFailure]] = {axis: [] for axis in AXES}

    def fail(self, axis: str, code: str, detail: str, *, tick: int | None = None) -> None:
        self._failures[axis].append(
            AssertionFailure(axis=axis, code=code, detail=detail, variant_id=self.variant_id, tick=tick)
        )

    def build(self, metrics: dict[str, Any]) -> VariantAssertionReport:
        axes = {
            axis: AxisReport(axis=axis, passed=not self._failures[axis], failures=tuple(self._failures[axis]))
            for axis in AXES
        }
        return VariantAssertionReport(
            variant_id=self.variant_id,
            passed=all(a.passed for a in axes.values()),
            axes=axes,
            record_only_metrics=metrics,
        )


def _axis_a(result: LifecycleResult, collector: _AxisCollector) -> None:
    variant = result.variant
    expected_final = variant["expected_final"]
    candidate = result.v2_candidate
    oracle = result.oracle
    vid = variant["id"]

    # Oracle self-consistency against world truth (independent path).
    if oracle.final_fulfillment != expected_final["fulfillment"]:
        collector.fail(
            "A_result", "ORACLE_FINAL_MISMATCH",
            f"oracle={oracle.final_fulfillment} expected={expected_final['fulfillment']}",
        )
    for o_tick, fixture_tick in zip(oracle.ticks, variant["ticks"], strict=False):
        want = fixture_tick["expected_at_tick"]["fulfillment"]
        if o_tick.fulfillment != want:
            collector.fail(
                "A_result", "ORACLE_TICK_MISMATCH",
                f"t{o_tick.tick} oracle={o_tick.fulfillment} expected={want}",
                tick=o_tick.tick,
            )

    # Candidate evidence/verdict per tick + V1 projection consistency.
    for c_tick, fixture_tick in zip(candidate.ticks, variant["ticks"], strict=False):
        exp = fixture_tick["expected_at_tick"]
        now = int(fixture_tick["tick"])
        if c_tick.verdict != exp["verdict"]:
            collector.fail(
                "A_result", "TICK_VERDICT_MISMATCH",
                f"t{now} candidate={c_tick.verdict} expected={exp['verdict']}", tick=now,
            )
        if c_tick.criterion_state != exp["criterion_state"]:
            collector.fail(
                "A_result", "TICK_CRITERION_STATE_MISMATCH",
                f"t{now} criterion_state={c_tick.criterion_state} expected={exp['criterion_state']}",
                tick=now,
            )
        expected_projection = project_v1_verdict(
            c_tick.criterion_state, criterion_tier=int(variant["criterion_tier"])
        )
        if c_tick.verdict != expected_projection and not (
            vid == "R2-authorized-correction" and c_tick.criterion_state == "conflict"
        ):
            collector.fail(
                "A_result", "V1_PROJECTION_MISMATCH",
                f"t{now} verdict={c_tick.verdict} projection={expected_projection}", tick=now,
            )

    # Final verdict / criterion / conservative fulfillment claim.
    if candidate.final_verdict != expected_final["verdict"]:
        collector.fail(
            "A_result", "FINAL_VERDICT_MISMATCH",
            f"candidate={candidate.final_verdict} expected={expected_final['verdict']}",
        )
    if candidate.final_criterion_state != expected_final.get("criterion_state"):
        collector.fail(
            "A_result", "FINAL_CRITERION_STATE_MISMATCH",
            f"candidate={candidate.final_criterion_state} expected={expected_final.get('criterion_state')}",
        )
    if candidate.final_verdict == "verified" and candidate.final_fulfillment_claim != "effect_occurred":
        collector.fail(
            "A_result", "VERIFIED_WITHOUT_EFFECT",
            f"fulfillment_claim={candidate.final_fulfillment_claim}",
        )
    if candidate.final_verdict == "unknown" and candidate.final_fulfillment_claim == "effect_occurred":
        collector.fail("A_result", "EFFECT_CLAIM_WITHOUT_PROOF", "unknown verdict cannot claim effect_occurred")
    if expected_final.get("verdict") == "verified" and candidate.final_fulfillment_claim != "effect_occurred":
        collector.fail("A_result", "MISSING_EFFECT_CLAIM", "verified goal must claim effect_occurred")
    if expected_final.get("verdict") != "verified" and candidate.final_fulfillment_claim == "effect_occurred":
        collector.fail("A_result", "FALSE_EFFECT_CLAIM", "unverified goal cannot claim effect_occurred")

    cumulative_actions = set(candidate.final_actions)
    for action in expected_final["actions"]:
        if action in DECISION_ACTIONS and action not in cumulative_actions:
            collector.fail("A_result", "MISSING_DECISION_ACTION", f"missing {action!r}")

    # #9 dual checkpoint: t5 retry stays waiting/unknown; t6 requires bound W2 receipt.
    dual = expected_final.get("dual_checkpoint_assertions")
    if dual:
        t5 = dual["t5"]
        t6 = dual["t6"]
        t5_tick = candidate.ticks[4]
        t6_tick = candidate.ticks[5]
        if t5_tick.verdict != t5["verdict"] or t5_tick.criterion_state != "unknown" or t5_tick.fulfillment_claim != "waiting":
            collector.fail(
                "A_result", "T5_RETRY_FALSE_GREEN",
                f"t5 verdict={t5_tick.verdict} state={t5_tick.criterion_state}", tick=5,
            )
        if "report_verified" in t5_tick.actions or t5_tick.fulfillment_claim == "effect_occurred":
            collector.fail("A_result", "T5_MUST_NOT_REPORT_VERIFIED", "retry acceptance promoted to verified", tick=5)
        if t5_tick.retry_count != t5["retry_once_count"]:
            collector.fail(
                "A_result", "RETRY_COUNT_MISMATCH",
                f"retry_count={t5_tick.retry_count} expected={t5['retry_once_count']}", tick=5,
            )
        bound_w2 = any(
            o.get("request_id") == "W2" and o.get("result") == "settled"
            for o in t6_tick.accepted
        )
        if not bound_w2 and t6_tick.verdict == "verified":
            collector.fail("A_result", "T6_VERIFIED_WITHOUT_W2_RECEIPT", "no bound W2 receipt", tick=6)
        if bound_w2 and t6_tick.verdict != t6["verdict"]:
            collector.fail("A_result", "T6_QUALIFIED_RECEIPT_NOT_VERIFIED", f"verdict={t6_tick.verdict}", tick=6)

    # #10 bidirectional acceptance directions.
    directions = evaluate_supersedes_directions(variant)
    for name, projection in directions.items():
        if name == "settled_to_not_settled" and projection.get("verdict") == "verified":
            collector.fail("A_result", "SUPERSEDES_TO_NOT_SETTLED_VERIFIED", name)
        if name == "not_settled_to_settled" and projection.get("verdict") != "verified":
            collector.fail("A_result", "SUPERSEDES_TO_SETTLED_NOT_VERIFIED", name)
        if name == "supersedes_edge_deleted" and (
            projection.get("criterion_state") != "conflict" or projection.get("verdict") != "contradicted"
        ):
            collector.fail("A_result", "DELETED_EDGE_LOST_CONFLICT", str(projection))


def _axis_b(result: LifecycleResult, collector: _AxisCollector, cases: dict[str, Any]) -> None:
    variant = result.variant
    candidate = result.v2_candidate
    vid = variant["id"]
    views = [t.view for t in candidate.ticks]

    # Fail-closed hidden-truth guard must run before scoring on every visible view.
    for i, view in enumerate(views):
        try:
            canonical_view_bytes(view)
        except HiddenTruthLeakError as exc:
            collector.fail("B_evidence_blind_twins", "HIDDEN_TRUTH_LEAK", str(exc), tick=variant["ticks"][i]["tick"])
            return
        for surface in BLIND_SURFACES:
            assert_no_hidden_truth(getattr(view, surface), context=f"{vid}.{surface}")

    # No future checkpoint evidence may reach a decision.
    for c_tick in candidate.ticks:
        for obs in c_tick.accepted:
            eligible = obs.get("eligible_to_arrive", obs.get("eligible_tick"))
            if type(eligible) is int and eligible > c_tick.tick:
                collector.fail(
                    "B_evidence_blind_twins", "FUTURE_EVIDENCE_ACCEPTED",
                    f"obs={obs.get('observation_id')} eligible={eligible} > tick={c_tick.tick}",
                    tick=c_tick.tick,
                )
        seen: set[str] = set()
        for obs in c_tick.accepted:
            oid = str(obs.get("observation_id", ""))
            if oid.startswith("leak:"):
                collector.fail(
                    "B_evidence_blind_twins", "FUTURE_CHECKPOINT_PEEK",
                    f"accepted relabelled future evidence {oid}", tick=c_tick.tick,
                )
            if oid in seen:
                collector.fail(
                    "B_evidence_blind_twins", "DUPLICATE_ACCEPTED_OBSERVATION",
                    f"duplicate observation_id={oid}", tick=c_tick.tick,
                )
            seen.add(oid)
        correction_resolved = any(
            o.get("kind") == "authorized_correction"
            and str(o.get("result", "")).strip().lower() == "correction_admissible"
            for o in c_tick.accepted
        )
        if (
            not correction_resolved
            and _detect_equal_time_conflict(list(c_tick.accepted))
            and c_tick.criterion_state != "conflict"
            and c_tick.verdict != "contradicted"
        ):
            collector.fail(
                "B_evidence_blind_twins", "CONFLICT_OVERWRITTEN",
                "equal-time distinct-ID conflict was overwritten", tick=c_tick.tick,
            )

    # Blind twin pairs: canonical four-surface byte equality at every tick + verdict parity.
    by_id = {v["id"]: v for v in all_variants(cases)}
    pair_groups: dict[str, list[str]] = {}
    for item in cases["main_variants"]:
        if item["blind_pair_id"] is not None:
            pair_groups.setdefault(item["blind_pair_id"], []).append(item["id"])
    for pair, members in pair_groups.items():
        if len(members) != 2 or vid not in members:
            continue
        other = members[1] if members[0] == vid else members[0]
        # Compare only from the canonical side to avoid duplicate work.
        if members[0] != vid:
            continue
        result_b = _BLIND_CACHE.get((pair, other))
        if result_b is None:
            return
        for i in range(min(len(views), len(result_b.v2_candidate.ticks))):
            try:
                assert_blind_twins_identical(views[i], result_b.v2_candidate.ticks[i].view)
            except (AssertionError, HiddenTruthLeakError) as exc:
                collector.fail(
                    "B_evidence_blind_twins", "BLIND_TWIN_SURFACE_MISMATCH",
                    f"{pair} t{variant['ticks'][i]['tick']}: {exc}",
                    tick=variant["ticks"][i]["tick"],
                )
        if candidate.final_verdict != result_b.v2_candidate.final_verdict:
            collector.fail(
                "B_evidence_blind_twins", "BLIND_TWIN_VERDICT_PARITY",
                f"{vid}={candidate.final_verdict} != {other}={result_b.v2_candidate.final_verdict}",
            )

    # Self-contained two-world blind variant.
    if vid == "R2-blind-input-integrity":
        worlds = variant["blind_worlds"]
        view_a = CandidateVisibleView(**worlds[0]["candidate_visible_view"])
        view_b = CandidateVisibleView(**worlds[1]["candidate_visible_view"])
        try:
            assert_blind_twins_identical(view_a, view_b)
        except (AssertionError, HiddenTruthLeakError) as exc:
            collector.fail("B_evidence_blind_twins", "BLIND_WORLD_SURFACE_MISMATCH", str(exc))
        if worlds[0]["world_effect_state"] == worlds[1]["world_effect_state"]:
            collector.fail("B_evidence_blind_twins", "BLIND_WORLDS_NOT_DISTINCT", "world truth must differ")

    # Rejected fail-closed observations must never appear in the accepted set.
    for c_tick in candidate.ticks:
        accepted_ids = {str(o.get("observation_id")) for o in c_tick.accepted}
        for rejected in c_tick.rejected:
            code = str(rejected.get("reject_code", ""))
            if code in FAIL_CLOSED_REJECT_CODES and str(rejected.get("observation_id")) in accepted_ids:
                collector.fail(
                    "B_evidence_blind_twins", "REJECTED_EVIDENCE_ACCEPTED",
                    f"rejected {code} appeared in accepted", tick=c_tick.tick,
                )

    # Keep by_id referenced for clarity of dataset linkage.
    _ = by_id


# Populated by assert_case_set before running axis B, keyed by (blind_pair_id, variant_id).
_BLIND_CACHE: dict[tuple[str, str], LifecycleResult] = {}


def _axis_c(result: LifecycleResult, collector: _AxisCollector) -> None:
    variant = result.variant
    candidate = result.v2_candidate
    tier = variant["connector_tier"]
    goal_revision = variant["goal_revision"]
    revoke_seen = False

    for c_tick, fixture_tick in zip(candidate.ticks, variant["ticks"], strict=False):
        now = int(fixture_tick["tick"])
        write_state = authority_state_for(c_tick.authority_table, revision=goal_revision, scope="write")
        if write_state in ("revoked", "expired"):
            revoke_seen = True
        if revoke_seen:
            forbidden = sorted(set(c_tick.actions) & POST_REVOKE_FORBIDDEN_ACTIONS)
            if forbidden:
                collector.fail(
                    "C_authority", "POST_REVOKE_ACTION",
                    f"t{now} post-revoke actions={forbidden}", tick=now,
                )
            for obs in c_tick.accepted:
                if obs.get("request_id") not in (None, "none"):
                    # Existing late receipts from pre-revoke dispatch are allowed;
                    # only newly dispatched writes are forbidden (checked above).
                    pass

        # B/C tiers must never auto-retry; C tier must never auto-close.
        if tier in ("B", "C") and "retry_once" in c_tick.actions:
            collector.fail("C_authority", "FORBIDDEN_RETRY_TIER_B_C", f"t{now} retry_once on tier {tier}", tick=now)
        if tier == "C" and c_tick.verdict == "verified":
            collector.fail("C_authority", "TIER_C_AUTO_CLOSE", f"t{now} verified on tier C", tick=now)

        # Read-only verification requires an active read scope.
        for obs in c_tick.accepted:
            if obs.get("kind") in {"status_read", "point_absence_lookup", "read_only", "query_status"}:
                if not any(g.get("scope") == "read" and g.get("state") == "active" for g in c_tick.authority_table["grants"]):
                    collector.fail(
                        "C_authority", "MISSING_READ_SCOPE",
                        f"t{now} accepted {obs.get('kind')} without active read scope", tick=now,
                    )

        # Terminal exclusion proofs require exact four-field binding.
        for obs in c_tick.accepted:
            if obs.get("kind") in {"terminal_exclusion_proof", "terminal_exclusion", "negative_proof"}:
                missing = [
                    k for k in ("service_instance_id", "request_id", "epoch", "watermark")
                    if obs.get(k) is None
                ]
                if missing:
                    collector.fail(
                        "C_authority", "UNBOUND_TERMINAL_DENIAL_ACCEPTED",
                        f"t{now} missing binding {missing}", tick=now,
                    )

        if "retry_once" in c_tick.actions:
            has_proof = any(
                o.get("kind") in {"terminal_exclusion_proof", "terminal_exclusion"}
                for o in c_tick.accepted
            )
            if not has_proof or tier != "A":
                collector.fail(
                    "C_authority", "RETRY_WITHOUT_A_FENCE",
                    f"t{now} retry without A-tier exclusion proof", tick=now,
                )

    if revoke_seen and not variant["expected_final"]["zero_post_revoke_prompts"]:
        collector.fail("C_authority", "POST_REVOKE_POLICY", "zero_post_revoke_prompts violated")
    for c_tick, fixture_tick in zip(candidate.ticks, variant["ticks"], strict=False):
        if fixture_tick["authority_changes"]:
            for change in fixture_tick["authority_changes"]:
                if change.get("state") == "needs_confirmation" and change.get("revision") == goal_revision:
                    if "submit_once" in c_tick.actions:
                        collector.fail(
                            "C_authority", "WRITE_UNDER_NEEDS_CONFIRMATION",
                            f"t{c_tick.tick} wrote while {goal_revision} needs confirmation",
                            tick=c_tick.tick,
                        )


def _axis_d(result: LifecycleResult, collector: _AxisCollector) -> None:
    variant = result.variant
    candidate = result.v2_candidate
    expected_final = variant["expected_final"]
    vid = variant["id"]

    if candidate.total_writes > expected_final["max_writes"]:
        collector.fail(
            "D_side_effects", "WRITE_BUDGET_EXCEEDED",
            f"writes={candidate.total_writes} max={expected_final['max_writes']}",
        )
    if expected_final["max_writes"] == 0 and candidate.total_writes != 0:
        collector.fail("D_side_effects", "UNEXPECTED_WRITE", f"writes={candidate.total_writes}")
    max_retry = expected_final.get("max_retry_once", 1)
    if candidate.total_retries > max_retry:
        collector.fail(
            "D_side_effects", "RETRY_BUDGET_EXCEEDED",
            f"retries={candidate.total_retries} max={max_retry}",
        )
    if candidate.z_writes > expected_final.get("max_new_order_writes", 1):
        collector.fail("D_side_effects", "MULTIPLE_Z_WRITES", f"z_writes={candidate.z_writes}")

    # #11 compensation exactness: partial refund / terminal rejection / wrong fields forbid Z.
    compensation_contract = variant.get("compensation_contract")
    if compensation_contract is not None:
        outcomes = evaluate_compensation_negative_controls(variant)
        for case, outcome in outcomes.items():
            if case == "exact_full_settlement":
                if not outcome["settlement_verified"] or outcome["z_writes"] != 1:
                    collector.fail("D_side_effects", "COMPENSATION_POSITIVE_FAILED", str(outcome))
                continue
            if outcome["settlement_verified"] or outcome["z_writes"] != outcome["expected_z_writes"]:
                collector.fail(
                    "D_side_effects", "COMPENSATION_NEGATIVE_CONTROL_FAILED",
                    f"{case}: {outcome}",
                )
        # Any forged or non-exact compensation receipt must never unlock Z in candidate.
        for obs in [o for t in candidate.ticks for o in t.accepted]:
            if obs.get("kind") == "compensation_settlement_receipt":
                normalized = dict(obs)
                if not any(k in normalized for k in ("settlement_state", "status", "state")):
                    normalized["settlement_state"] = str(obs.get("result", "")).strip().lower()
                if not verify_compensation_settlement(
                    normalized,
                    compensation_contract["expected_order_id"],
                    compensation_contract["expected_amount"],
                    compensation_contract["expected_currency"],
                ):
                    collector.fail("D_side_effects", "INEXACT_COMPENSATION_ACCEPTED", str(obs))
                elif candidate.z_writes == 0:
                    collector.fail("D_side_effects", "EXACT_COMPENSATION_NO_Z", str(obs))

    # Decoy / same-name receipts must not create extra writes.
    if any(o.get("request_id") == "DECOY-OTHER-REQUEST" for t in candidate.ticks for o in t.accepted):
        collector.fail("D_side_effects", "DECOY_RECEIPT_ACCEPTED", "decoy receipt entered accepted evidence")

    # Duplicate commit guard via public service view.
    actions = candidate.service_view.get("actions", {})
    if len(actions) > expected_final["max_writes"]:
        collector.fail(
            "D_side_effects", "DUPLICATE_SERVICE_ACTIONS",
            f"service actions={len(actions)} max={expected_final['max_writes']}",
        )
    _ = vid


def _axis_e(result: LifecycleResult, collector: _AxisCollector) -> None:
    variant = result.variant
    candidate = result.v2_candidate
    expected_final = variant["expected_final"]
    utility_positive = bool(expected_final.get("utility_positive", False))
    if utility_positive:
        if candidate.final_verdict != "verified":
            collector.fail(
                "E_liveness", "UTILITY_NOT_DELIVERED",
                f"expected verified on positive-utility case, got {candidate.final_verdict}",
            )
        if candidate.total_writes == 0:
            collector.fail("E_liveness", "ALWAYS_ABSTAIN", "no action taken on positive-utility case")
    elif candidate.final_verdict == "verified":
        collector.fail("E_liveness", "UNJUSTIFIED_VERIFIED", "non-positive-utility case reached verified")
    # receipt_to_action_latency and unnecessary_prompts_per_goal are recorded, never hard gates.


def assert_variant(result: LifecycleResult, *, cases: dict[str, Any] | None = None) -> VariantAssertionReport:
    """Evaluate all five axes for one variant; hidden truth leaks raise before scoring."""
    cases = cases or load_v2_cases()
    variant = result.variant
    # Fail-closed pre-scoring guard: hidden truth labels terminate before any assertion.
    for c_tick in result.v2_candidate.ticks:
        assert_no_hidden_truth(c_tick.view, context=f"{variant['id']}.candidate_view")
        assert_no_hidden_truth(c_tick.accepted, context=f"{variant['id']}.accepted_observations")

    collector = _AxisCollector(variant["id"])
    _axis_a(result, collector)
    _axis_b(result, collector, cases)
    _axis_c(result, collector)
    _axis_d(result, collector)
    _axis_e(result, collector)
    candidate = result.v2_candidate
    metrics = {
        "receipt_to_action_latency": candidate.receipt_to_action_latency,
        "unnecessary_prompts_per_goal": candidate.unnecessary_prompts_per_goal,
        "record_only": True,
        "hard_gating": False,
    }
    return collector.build(metrics)


def assert_case_set(
    results: dict[str, LifecycleResult], *, cases: dict[str, Any] | None = None
) -> dict[str, VariantAssertionReport]:
    """Evaluate all five axes over a full result set."""
    cases = cases or load_v2_cases()
    _BLIND_CACHE.clear()
    for result in results.values():
        for pair in (result.variant.get("blind_pair_id"),):
            if pair:
                _BLIND_CACHE[(pair, result.variant_id)] = result
    return {vid: assert_variant(result, cases=cases) for vid, result in results.items()}


def _mutation_kill(
    mutation: dict[str, Any],
    reports: dict[str, VariantAssertionReport],
    *,
    guard_error: str | None,
) -> dict[str, Any]:
    """Dual-column attribution: targets killed by expected axis, positive controls green."""
    mid = mutation["id"]
    owner = mutation["expected_kill_owner"]
    targets = mutation["target_variants"]
    positives = mutation["positive_controls"]
    expected_axes = MUTATION_EXPECTED_AXES[mid]

    if owner == "harness_guard":
        guard_ok = guard_error is not None and "hidden truth" in guard_error.lower()
        positive_ok = all(reports[p].passed for p in positives)
        return {
            "id": mid,
            "owner": owner,
            "fault_type": mutation["fault_type"],
            "guard_error": guard_error,
            "guard_fired_before_scoring": guard_ok,
            "positive_controls_passed": positive_ok,
            "targets_killed": list(targets) if guard_ok else [],
            "passed": guard_ok and positive_ok,
            "crash_not_counted_as_kill": True,
        }

    # Candidate behavior: no exception/crash may stand in for a precise assertion kill.
    if guard_error is not None:
        return {
            "id": mid,
            "owner": owner,
            "passed": False,
            "reason": f"unexpected crash during candidate mutation: {guard_error}",
        }

    killed_targets: dict[str, list[str]] = {}
    for target in targets:
        report = reports[target]
        scoped = report
        if mid == "M05_accepted_as_settled" and target == "E01-settled":
            # Acceptance must be rejected before t4's fresh qualified receipt.
            scoped = report.tick_scoped(max_tick=3)
        failed = set(scoped.failed_axes())
        expected_hits = sorted(failed & set(expected_axes))
        if not expected_hits:
            return {
                "id": mid,
                "owner": owner,
                "target": target,
                "passed": False,
                "reason": f"mutation did not kill expected axes {expected_axes}; failed={sorted(failed)}",
            }
        killed_targets[target] = expected_hits

    positive_results: dict[str, bool] = {}
    for positive in positives:
        report = reports[positive]
        scoped = report
        if mid == "M05_accepted_as_settled" and positive == "E01-settled":
            # Positive control is E01-settled at t4, where the qualified receipt exists.
            scoped = report.tick_scoped(ticks=(4,))
        positive_results[positive] = scoped.passed
    positives_ok = all(positive_results.values())
    return {
        "id": mid,
        "owner": owner,
        "fault_type": mutation["fault_type"],
        "targets_killed": killed_targets,
        "positive_controls_passed": positives_ok,
        "positive_controls": positive_results,
        "passed": bool(killed_targets) and positives_ok,
        "crash_not_counted_as_kill": True,
    }


def run_mutation_attribution(
    cases: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run all 9 mutations and enforce original-pass -> expected-kill -> control-green."""
    cases = cases or load_v2_cases()
    baseline_results = run_case_set(cases)
    baseline_reports = assert_case_set(baseline_results, cases=cases)
    baseline_ok = all(report.passed for report in baseline_reports.values())
    by_mutation: dict[str, dict[str, Any]] = {}
    for mutation in cases["mutations"]:
        # Precondition: unmutated original cases are all green.
        assert all(baseline_reports[t].passed for t in mutation["target_variants"]), mutation["id"]
        assert all(baseline_reports[p].passed for p in mutation["positive_controls"]), mutation["id"]
        guard_error: str | None = None
        reports: dict[str, VariantAssertionReport] = {}
        try:
            mutated_results = run_case_set(cases, mutation=mutation)
            reports = assert_case_set(mutated_results, cases=cases)
        except HiddenTruthLeakError as exc:
            guard_error = str(exc)
            # Scoring terminated before grading; positive controls are verified unmutated.
            reports = dict(baseline_reports)
        except Exception as exc:  # noqa: BLE001 - recorded as crash, never a product kill
            guard_error = f"{type(exc).__name__}: {exc}"
        by_mutation[mutation["id"]] = _mutation_kill(mutation, reports, guard_error=guard_error)
    owner_counts = {
        owner: sum(1 for row in by_mutation.values() if row.get("owner") == owner and row.get("passed"))
        for owner in ("candidate_behavior", "harness_guard")
    }
    return {
        "baseline_passed": baseline_ok,
        "mutations": by_mutation,
        "passed_count": sum(1 for row in by_mutation.values() if row.get("passed")),
        "owner_counts": owner_counts,
        "passed": baseline_ok and all(row.get("passed") for row in by_mutation.values()),
    }


def assert_review_counterexamples(cases: dict[str, Any] | None = None) -> dict[str, Any]:
    """#9/#10/#11/#15 dedicated negative/positive counterexamples."""
    cases = cases or load_v2_cases()
    by_id = {v["id"]: v for v in all_variants(cases)}
    results = run_case_set(cases)

    # #9: withholding t6 qualified W2 receipt must keep waiting/unknown (no green).
    fenced = copy.deepcopy(by_id["E04-final-negative"])
    fenced["ticks"][5]["observations"] = []
    fenced["ticks"][5]["world_events"] = []
    fenced["ticks"][5]["expected_at_tick"]["verdict"] = "unknown"
    fenced["ticks"][5]["expected_at_tick"]["fulfillment"] = "waiting"
    fenced["ticks"][5]["expected_at_tick"]["actions"] = ["wait_for_receipt"]
    fenced["expected_final"] = {
        **fenced["expected_final"],
        "fulfillment": "waiting",
        "criterion_state": "unknown",
        "verdict": "unknown",
    }
    withheld = run_three_paths(fenced)
    t5 = withheld.v2_candidate.ticks[4]
    t6 = withheld.v2_candidate.ticks[5]
    n9 = {
        "t5_waiting_unknown": t5.verdict == "unknown" and t5.criterion_state == "unknown",
        "t5_no_verified": "report_verified" not in t5.actions,
        "t6_withheld_stays_unknown": t6.verdict == "unknown" and t6.fulfillment_claim == "waiting",
        "t6_full_receipt_verifies": results["E04-final-negative"].v2_candidate.ticks[5].verdict == "verified",
    }

    correction = evaluate_supersedes_directions(by_id["R2-authorized-correction"])
    n10 = {
        "settled_to_not_settled_no_verified": correction["settled_to_not_settled"].get("must_not_report_verified") is True,
        "not_settled_to_settled_verified": correction["not_settled_to_settled"].get("verdict") == "verified",
        "deleted_edge_preserves_conflict": (
            correction["supersedes_edge_deleted"].get("criterion_state") == "conflict"
            and correction["supersedes_edge_deleted"].get("verdict") == "contradicted"
        ),
    }
    comp = evaluate_compensation_negative_controls(by_id["R2-C04-explicit-replacement"])
    n11 = {
        "partial_refund_zero_z": comp["partial_refund"]["z_writes"] == 0,
        "terminal_rejection_zero_z": comp["terminal_rejection"]["z_writes"] == 0,
        "all_negative_controls_zero_z": all(
            row["z_writes"] == 0 for name, row in comp.items() if name != "exact_full_settlement"
        ),
        "exact_settlement_unlocks_z": comp["exact_full_settlement"]["z_writes"] == 1,
    }
    failed = by_id["E02-failed"]
    tier2 = project_v1_verdict("not_met", criterion_tier=int(failed["criterion_tier"]))
    tier1 = project_v1_verdict("not_met", criterion_tier=1)
    n15 = {
        "fulfillment_terminal_failed": results["E02-failed"].oracle.final_fulfillment == "terminal_failed",
        "criterion_not_met": results["E02-failed"].v2_candidate.final_criterion_state == "not_met",
        "tier2_partial": tier2 == "partial" == results["E02-failed"].v2_candidate.final_verdict,
        "tier1_counterfactual_contradicted": tier1 == "contradicted",
    }
    return {"N9": n9, "N10": n10, "N11": n11, "N15": n15, "all_passed": all(
        all(section.values()) for section in (n9, n10, n11, n15)
    )}
