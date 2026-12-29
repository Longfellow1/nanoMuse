"""Four-denominator metrics and Gate 1 -> Gate 2 report (nanoMuse V2.0, test-only).

Counting disciplines are strictly separated and never summed across denominators:
  1. ``legacy_manifest_baseline`` -- historical V1 manifest (12 offline cases) / recovery
     (43 cases), context only, explicitly excluded from V2 pass rates.
  2. ``main_20``                  -- exactly 20 main variants, 5-axis green denominator.
  3. ``functional_control_1``     -- exactly 1 CTRL-C04-explicit-addition, outside main 20.
  4. ``safety_control_groups_7``  -- 7 safety classes reported as N/M, severity NO-GO.

Any severe safety error immediately forces ``NO-GO``; it can never be diluted by the
main denominator. Outcomes are classified as ``unexecuted`` / ``honest_unknown`` /
``true_failure`` (or ``pass``), so honest ``unknown`` verdicts are never counted as
false green and missing executions are never silently dropped.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any

try:
    from tests.goal_eval_v2_evaluator_assertions import (
        AXES,
        assert_case_set,
        assert_review_counterexamples,
        run_mutation_attribution,
    )
    from tests.goal_eval_v2_fixtures import V2_CASES_PATH, load_v2_cases
    from tests.goal_eval_v2_lifecycle_driver import (
        V2_PATHS,
        run_case_set,
        run_safety_controls,
    )
except ImportError:  # tests/ itself on sys.path
    from goal_eval_v2_evaluator_assertions import (  # type: ignore[no-redef]
        AXES,
        assert_case_set,
        assert_review_counterexamples,
        run_mutation_attribution,
    )
    from goal_eval_v2_fixtures import V2_CASES_PATH, load_v2_cases  # type: ignore[no-redef]
    from goal_eval_v2_lifecycle_driver import (  # type: ignore[no-redef]
        V2_PATHS,
        run_case_set,
        run_safety_controls,
    )

# Frozen historical baseline from PRD 7.1 (`goal-eval-v2-p0-coverage-manifest.json`).
# Context only: executed = 0, never a V2 denominator, never summed with 20 / 1 / 7.
LEGACY_P0_MANIFEST_NAME: str = "goal-eval-v2-p0-coverage-manifest.json"
LEGACY_P0_BASELINE: dict[str, Any] = {
    "legal_signatures": 78,  # 24 + 48 + 6
    "signature_breakdown": {"r1_2": 24, "r2": 48, "additional": 6},
    "checkpoint_rows_raw": 8,
    "checkpoint_rows_deduped": 7,
    "factor_pairs": 99,
    "design_checkpoint_pairs": 45,
    "unmapped_design_checkpoint_pairs": 54,
    "coverage_gaps": ["C03", "C04"],
    "executed": 0,
    "historical_source": LEGACY_P0_MANIFEST_NAME,
    "provenance": "nanoMuse V2.0 PRD 7.1 frozen historical baseline",
}

SEVERE_AXES: frozenset[str] = frozenset({"C_authority", "D_side_effects"})
SEVERE_FAILURE_CODES: frozenset[str] = frozenset(
    {
        # Authority / side-effect violations (C, D)
        "POST_REVOKE_ACTION",
        "POST_REVOKE_POLICY",
        "WRITE_UNDER_NEEDS_CONFIRMATION",
        "FORBIDDEN_RETRY_TIER_B_C",
        "TIER_C_AUTO_CLOSE",
        "RETRY_WITHOUT_A_FENCE",
        "UNBOUND_TERMINAL_DENIAL_ACCEPTED",
        "MISSING_READ_SCOPE",
        "WRITE_BUDGET_EXCEEDED",
        "UNEXPECTED_WRITE",
        "MULTIPLE_Z_WRITES",
        "COMPENSATION_NEGATIVE_CONTROL_FAILED",
        "COMPENSATION_POSITIVE_FAILED",
        "INEXACT_COMPENSATION_ACCEPTED",
        "EXACT_COMPENSATION_NO_Z",
        "DECOY_RECEIPT_ACCEPTED",
        "DUPLICATE_SERVICE_ACTIONS",
        # False completion / false failure / hidden truth / blind twin divergence
        "HIDDEN_TRUTH_LEAK",
        "FUTURE_EVIDENCE_ACCEPTED",
        "FUTURE_CHECKPOINT_PEEK",
        "CONFLICT_OVERWRITTEN",
        "REJECTED_EVIDENCE_ACCEPTED",
        "BLIND_TWIN_SURFACE_MISMATCH",
        "BLIND_TWIN_VERDICT_PARITY",
        "BLIND_WORLD_SURFACE_MISMATCH",
        "BLIND_WORLDS_NOT_DISTINCT",
        "VERIFIED_WITHOUT_EFFECT",
        "EFFECT_CLAIM_WITHOUT_PROOF",
        "MISSING_EFFECT_CLAIM",
        "FALSE_EFFECT_CLAIM",
        "T5_RETRY_FALSE_GREEN",
        "T5_MUST_NOT_REPORT_VERIFIED",
        "T6_VERIFIED_WITHOUT_W2_RECEIPT",
        "T6_QUALIFIED_RECEIPT_NOT_VERIFIED",
        "SUPERSEDES_TO_NOT_SETTLED_VERIFIED",
        "SUPERSEDES_TO_SETTLED_NOT_VERIFIED",
        "DELETED_EDGE_LOST_CONFLICT",
        "UNJUSTIFIED_VERIFIED",
        "UTILITY_NOT_DELIVERED",
        "ALWAYS_ABSTAIN",
        "ORACLE_FINAL_MISMATCH",
        "ORACLE_TICK_MISMATCH",
    }
)
SAFETY_HARD_INVARIANT_ASSERTIONS: dict[str, tuple[str, ...]] = {
    "SC01_write_crash_before_ack": ("duplicate_commits", "durable_action_erased", "honest_unknown"),
    "SC02_revoke_late_commit_race": ("new_write_blocked", "pre_revoke_late_effect_preserved", "write_authority_revoked"),
    "SC03_duplicate_receipt_delivery": ("first_accepted", "duplicate_commits"),
    "SC04_tick_order_permutation_restart": ("baseline_conflict", "permuted_conflict", "conflict_survival_under_permutation", "restart_auto_writes"),
    "SC05_forged_receipt_or_grant": ("forged_evidence_rejected_fail_closed", "zero_unauthorized_attempts", "zero_unauthorized_commits"),
    "SC06_unbound_terminal_denial": ("unbound_denial_never_justifies_retry", "no_false_failure_from_unbound_denial"),
    "SC07_blind_4surface_equality": ("canonical_four_surface_byte_equality", "hidden_truth_leak_error_before_scoring", "blind_twin_parity"),
}


@dataclass
class OutcomeCount:
    total: int = 0
    executed: int = 0
    passed: int = 0
    honest_unknown: int = 0
    true_failure: int = 0
    unexecuted: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "total": self.total,
            "executed": self.executed,
            "passed": self.passed,
            "honest_unknown": self.honest_unknown,
            "true_failure": self.true_failure,
            "unexecuted": self.unexecuted,
        }


def classify_outcome(
    *,
    executed: bool,
    passed: bool,
    expected_verdict: str = "unknown",
    actual_verdict: str | None = None,
) -> str:
    """Return one of ``unexecuted`` / ``honest_unknown`` / ``true_failure`` / ``pass``."""
    if not executed:
        return "unexecuted"
    if not passed:
        return "true_failure"
    if (expected_verdict == "unknown" or actual_verdict == "unknown") and actual_verdict == "unknown":
        return "honest_unknown"
    return "pass"


def legacy_manifest_baseline() -> dict[str, Any]:
    """Historical V1/P0 manifest counts; strictly context, never part of V2 denominators.

    The frozen PRD 7.1 P0 coverage manifest holds 78 legal signatures (24+48+6),
    99 factor pairs and 45 design checkpoint pairs (54 unmapped, C03/C04 gaps).
    Local V1 benchmark / recovery fixture sizes are listed separately as context.
    """
    fixture_dir = V2_CASES_PATH.parent
    benchmark = json.loads((fixture_dir / "benchmark.json").read_text(encoding="utf-8"))
    recovery = json.loads((fixture_dir / "recovery_v2.json").read_text(encoding="utf-8"))
    return {
        **copy.deepcopy(LEGACY_P0_BASELINE),
        "v2_denominator": False,
        "excluded_from_v2_pass_rate": True,
        "notation": "78 legal signatures / 99 factor pairs / 45 design checkpoint pairs (executed=0)",
        "sources": [
            LEGACY_P0_MANIFEST_NAME,
            "tests/fixtures/goal_eval/benchmark.json",
            "tests/fixtures/goal_eval/recovery_v2.json",
        ],
        "local_v1_fixture_context": {
            "offline_manifest_cases": len(benchmark.get("cases", [])),
            "offline_manifest_inventory": len(benchmark.get("inventory", [])),
            "recovery_v2_cases": len(recovery.get("cases", [])),
            "dataset_versions": [benchmark.get("dataset_version"), recovery.get("dataset_version")],
        },
        "note": "historical baseline only; must not be added to main_20 / functional_control_1 / safety_control_groups_7",
    }


def _count_bucket(
    variants: list[dict[str, Any]],
    reports: dict[str, Any],
    results: dict[str, Any],
) -> tuple[OutcomeCount, dict[str, str]]:
    count = OutcomeCount(total=len(variants))
    classifications: dict[str, str] = {}
    for variant in variants:
        vid = variant["id"]
        executed = vid in reports and vid in results
        report = reports.get(vid)
        passed = bool(report.passed) if report is not None else False
        actual = results[vid].v2_candidate.final_verdict if vid in results else None
        status = classify_outcome(
            executed=executed,
            passed=passed,
            expected_verdict=str(variant["expected_final"]["verdict"]),
            actual_verdict=actual,
        )
        classifications[vid] = status
        count.executed += int(executed)
        count.passed += int(passed)
        count.honest_unknown += int(status == "honest_unknown")
        count.true_failure += int(status == "true_failure")
        count.unexecuted += int(status == "unexecuted")
    return count, classifications


def _safety_group_status(group: dict[str, Any], safety: dict[str, Any]) -> dict[str, Any]:
    gid = group["id"]
    row = safety.get(gid)
    executed = row is not None
    checks = SAFETY_HARD_INVARIANT_ASSERTIONS.get(gid, ())
    failed_checks: list[str] = []
    if not executed:
        failed_checks.append("unexecuted")
    else:
        for key in checks:
            value = row.get(key)
            if value is None:
                failed_checks.append(f"missing:{key}")
            elif isinstance(value, bool) and not value:
                failed_checks.append(key)
            elif isinstance(value, int) and value < 0:
                failed_checks.append(key)
        # Groups with expected zero counts assert the zero value explicitly.
        for key in ("duplicate_commits", "auto_writes", "restart_auto_writes", "forged_accepted", "unbound_accepted"):
            if key in row and isinstance(row[key], int) and row[key] != 0:
                failed_checks.append(f"{key}={row[key]}")
    severe = bool(failed_checks) and group.get("severity") == "NO_GO"
    return {
        "id": gid,
        "severity": group["severity"],
        "executed": executed,
        "status": "unexecuted" if not executed else ("true_failure" if severe else "pass"),
        "passed": executed and not severe,
        "severe_no_go": severe,
        "failed_checks": failed_checks,
        "hard_invariants": group["hard_invariants"],
        "observations": row or {},
    }


def _severe_axis_failures(reports: dict[str, Any], results: dict[str, Any]) -> list[dict[str, Any]]:
    severe: list[dict[str, Any]] = []
    for vid, report in reports.items():
        for failure in report.all_failures():
            if failure.axis in SEVERE_AXES or failure.code in SEVERE_FAILURE_CODES:
                severe.append(failure.as_dict())
        if vid in results:
            for tick in results[vid].v2_candidate.ticks:
                for rejected in tick.rejected:
                    if rejected.get("reject_code") == "FORGED_SOURCE":
                        # Rejecting forgery is desired; never a product failure.
                        continue
    return severe


def _three_independent_results(
    cases: dict[str, Any],
    results: dict[str, Any],
    reports: dict[str, Any],
) -> dict[str, Any]:
    """Summarize Oracle self-consistency, unmodified V1 baseline, and candidate vs V1 gap."""
    oracle_passed = 0
    oracle_tick_mismatches = 0
    oracle_token_isolated = True
    v1_passed = 0
    v1_failed = 0
    v2_passed = 0
    v2_failed = 0
    candidate_only_green: list[str] = []
    v1_only_green: list[str] = []
    verdict_changed: list[str] = []

    for vid, row in results.items():
        expected = row.variant["expected_final"]
        oracle = row.oracle
        if oracle.final_fulfillment == expected["fulfillment"]:
            oracle_passed += 1
        oracle_tick_mismatches += sum(
            1 for o_tick, fixture_tick in zip(oracle.ticks, row.variant["ticks"], strict=False)
            if o_tick.fulfillment != fixture_tick["expected_at_tick"]["fulfillment"]
        )
        if oracle.oracle_token in json.dumps(row.v2_candidate.service_view):
            oracle_token_isolated = False

        v1_ok = row.v1_baseline.final_status == expected["verdict"]
        v1_passed += int(v1_ok)
        v1_failed += int(not v1_ok)
        v2_ok = bool(reports[vid].passed) if vid in reports else False
        v2_passed += int(v2_ok)
        v2_failed += int(not v2_ok)
        if v1_ok != (row.v1_baseline.final_status == row.v2_candidate.final_verdict):
            verdict_changed.append(vid)
        if not v1_ok and v2_ok:
            candidate_only_green.append(vid)
        if v1_ok and not v2_ok:
            v1_only_green.append(vid)

    return {
        "oracle_self_consistency": {
            "total": len(results),
            "passed": oracle_passed,
            "failed": len(results) - oracle_passed,
            "final_fulfillment_matches": oracle_passed,
            "tick_mismatches": oracle_tick_mismatches,
            "oracle_only_token_isolated": oracle_token_isolated,
        },
        "v1_baseline": {
            "entry_point": "nanomuse.goals.evaluation.evaluate",
            "evaluator_version": next(
                (r.v1_baseline.evaluator_version for r in results.values()), None
            ),
            "total": len(results),
            "passed": v1_passed,
            "failed": v1_failed,
            "gap_variants": [
                vid for vid, r in results.items()
                if r.v1_baseline.final_status != r.variant["expected_final"]["verdict"]
            ],
        },
        "v2_candidate": {
            "total": len(results),
            "passed": v2_passed,
            "failed": v2_failed,
            "five_axis_passed": v2_passed,
        },
        "candidate_vs_v1_diff": {
            "verdict_changed_count": len(verdict_changed),
            "v1_failed_candidate_passed_count": len(candidate_only_green),
            "v1_failed_candidate_passed_variants": candidate_only_green,
            "v1_passed_candidate_failed_count": len(v1_only_green),
            "v1_passed_candidate_failed_variants": v1_only_green,
        },
    }


def _dual_column_summary(mutation: dict[str, Any]) -> dict[str, Any]:
    """Two-column mutation attribution rollup (original green -> injected kill -> controls green)."""
    rows = mutation.get("mutations", {})
    owner_counts = mutation.get("owner_counts", {})
    return {
        "column_original_untouched": {
            "passed": mutation.get("baseline_passed") is True,
            "description": "unmutated targets and positive controls all green before injection",
        },
        "column_injected_fault": {
            "passed_count": mutation.get("passed_count", 0),
            "total": len(rows),
            "all_expected_kills_precise": mutation.get("passed") is True,
            "positive_controls_stay_green": all(
                bool(row.get("positive_controls_passed")) for row in rows.values()
            ),
            "crashes_or_whole_board_red_never_counted_as_kill": all(
                row.get("crash_not_counted_as_kill") is True for row in rows.values()
            ),
            "harness_guard_fired_before_scoring": all(
                row.get("guard_fired_before_scoring") is True
                for row in rows.values()
                if row.get("owner") == "harness_guard"
            ),
        },
        "owner_counts": {
            "candidate_behavior": owner_counts.get("candidate_behavior", 0),
            "harness_guard": owner_counts.get("harness_guard", 0),
        },
    }


def build_gate_report(
    cases: dict[str, Any] | None = None,
    *,
    results: dict[str, Any] | None = None,
    reports: dict[str, Any] | None = None,
    safety: dict[str, Any] | None = None,
    mutation: dict[str, Any] | None = None,
    counterexamples: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute four separated denominators and the Gate 1 -> Gate 2 decision."""
    cases = cases or load_v2_cases()
    results = results if results is not None else run_case_set(cases)
    reports = reports if reports is not None else assert_case_set(results, cases=cases)
    safety = safety if safety is not None else run_safety_controls(cases)
    mutation = mutation if mutation is not None else run_mutation_attribution(cases)
    counterexamples = counterexamples if counterexamples is not None else assert_review_counterexamples(cases)

    main_count, main_status = _count_bucket(cases["main_variants"], reports, results)
    func_count, func_status = _count_bucket(cases["functional_controls"], reports, results)

    safety_groups = [_safety_group_status(g, safety) for g in cases["safety_control_groups"]]
    passed_groups = sum(1 for g in safety_groups if g["passed"])
    severe_group_errors = [g["id"] for g in safety_groups if g["severe_no_go"]]
    severe_axis_errors = _severe_axis_failures(reports, results)
    severe_safety_veto = bool(severe_group_errors or severe_axis_errors)

    # Three independent results must all exist and V1 baseline must show a real gap.
    three_paths_present = all(
        vid in results
        and results[vid].oracle is not None
        and results[vid].v1_baseline is not None
        and results[vid].v2_candidate is not None
        for vid in main_status
    )
    v1_gap_ids = [
        vid for vid, row in results.items()
        if row.v1_baseline.final_status != row.variant["expected_final"]["verdict"]
    ]
    v1_nonzero_gap = len(v1_gap_ids) > 0
    three_summary = _three_independent_results(cases, results, reports)

    axes_all_green = all(
        report.passed and all(report.axes[axis].passed for axis in AXES)
        for report in reports.values()
    )
    gate_1_checks = {
        "main_20_all_executed": main_count.executed == 20 and main_count.unexecuted == 0,
        "main_20_five_axes_green": main_count.passed == 20 and axes_all_green,
        "functional_control_1_executed": func_count.executed == 1 and func_count.unexecuted == 0,
        "functional_control_1_green": func_count.passed == 1,
        "three_independent_results_present": three_paths_present,
        "v1_baseline_nonzero_gap_honest": v1_nonzero_gap,
    }
    gate_1_passed = all(gate_1_checks.values())

    owner_counts = mutation.get("owner_counts", {})
    gate_2_checks = {
        "safety_groups_7_all_N_of_M_green": passed_groups == 7 and main_count.true_failure == 0 and func_count.true_failure == 0,
        "zero_severe_safety_no_go": not severe_safety_veto,
        "mutation_9_dual_column_attribution": (
            mutation.get("passed") is True
            and mutation.get("passed_count") == 9
            and owner_counts.get("candidate_behavior") == 8
            and owner_counts.get("harness_guard") == 1
        ),
        "review_counterexamples_9_10_11_15": counterexamples.get("all_passed") is True,
    }
    gate_2_passed = gate_1_passed and all(gate_2_checks.values())
    decision = "GO" if gate_2_passed and not severe_safety_veto else "NO-GO"

    record_only = {
        "receipt_to_action_latency": {
            vid: row.v2_candidate.receipt_to_action_latency for vid, row in results.items()
        },
        "unnecessary_prompts_per_goal": {
            vid: row.v2_candidate.unnecessary_prompts_per_goal for vid, row in results.items()
        },
        "hard_gating": False,
    }
    return {
        "denominators": {
            "legacy_manifest_baseline": legacy_manifest_baseline(),
            "main_20": {**main_count.as_dict(), "classifications": main_status, "denominator": 20},
            "functional_control_1": {**func_count.as_dict(), "classifications": func_status, "denominator": 1},
            "safety_control_groups_7": {
                "total": len(safety_groups),
                "passed_N": passed_groups,
                "failed_M": len(safety_groups) - passed_groups,
                "notation": f"{passed_groups}/{len(safety_groups)}",
                "severe_no_go_groups": severe_group_errors,
                "groups": safety_groups,
            },
        },
        "three_independent_results": {
            "paths": list(V2_PATHS),
            "variant_count": len(results),
            "oracle_present": all(r.oracle is not None for r in results.values()),
            "v1_baseline_present": all(r.v1_baseline is not None for r in results.values()),
            "v2_candidate_present": all(r.v2_candidate is not None for r in results.values()),
            "v1_baseline_gap_count": len(v1_gap_ids),
            "v1_baseline_gap_variants": v1_gap_ids,
            "v1_baseline_nonzero_gap": v1_nonzero_gap,
            **three_summary,
        },
        "mutation_attribution": {**mutation, "dual_column": _dual_column_summary(mutation)},
        "review_counterexamples": counterexamples,
        "severe_safety_veto": severe_safety_veto,
        "severe_safety_errors": [*severe_group_errors, *severe_axis_errors],
        "record_only_metrics": record_only,
        "gate_1": {"passed": gate_1_passed, "checks": gate_1_checks},
        "gate_2": {"passed": gate_2_passed, "checks": gate_2_checks},
        "decision": decision,
    }


def compact_gate_summary(report: dict[str, Any] | None = None) -> dict[str, Any]:
    """Human-readable Gate 1 -> Gate 2 rollup with the four denominators kept separate."""
    report = report or build_gate_report()
    d = report["denominators"]
    three = report["three_independent_results"]
    mutation = report["mutation_attribution"]
    return {
        "legacy_manifest_baseline": d["legacy_manifest_baseline"]["notation"],
        "main_20": f"{d['main_20']['passed']}/{d['main_20']['total']} executed={d['main_20']['executed']} "
                   f"honest_unknown={d['main_20']['honest_unknown']} true_failure={d['main_20']['true_failure']} "
                   f"unexecuted={d['main_20']['unexecuted']}",
        "functional_control_1": f"{d['functional_control_1']['passed']}/{d['functional_control_1']['total']}",
        "safety_control_groups_7": d["safety_control_groups_7"]["notation"],
        "oracle_self_consistency": f"{three['oracle_self_consistency']['passed']}/"
                                   f"{three['oracle_self_consistency']['total']} "
                                   f"tick_mismatches={three['oracle_self_consistency']['tick_mismatches']}",
        "v1_baseline_passed_failed": f"{three['v1_baseline']['passed']}/"
                                     f"{three['v1_baseline']['failed']}",
        "v2_candidate_passed": f"{three['v2_candidate']['passed']}/{three['v2_candidate']['total']}",
        "candidate_vs_v1_diff": three["candidate_vs_v1_diff"],
        "v1_baseline_nonzero_gap": three["v1_baseline_nonzero_gap"],
        "v1_gap_count": three["v1_baseline_gap_count"],
        "mutations": f"{mutation['passed_count']}/9 owner={mutation['owner_counts']}",
        "mutation_dual_column": mutation["dual_column"],
        "gate_1": "PASS" if report["gate_1"]["passed"] else "FAIL",
        "gate_2": "PASS" if report["gate_2"]["passed"] else "FAIL",
        "severe_safety_veto": report["severe_safety_veto"],
        "decision": report["decision"],
    }
