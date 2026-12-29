"""nanoMuse V2.0 Wave 2 shadow evaluation suite (offline, test-only).

Verifies:
  * 20/20 main variants executed with all five assertion axes green;
  * 1/1 functional control and 7/7 safety control groups N/M green, zero severe NO-GO;
  * three independent results (Reference Oracle / unmodified V1 baseline / V2 candidate)
    with a real, non-zero V1 baseline gap (anti fake-green);
  * 9/9 dual-column mutation attribution (8 candidate_behavior + 1 harness_guard);
  * dedicated #9 / #10 / #11 / #15 counterexamples;
  * deny_network zero-network guard and deterministic replay reproducibility.
"""

from __future__ import annotations

import copy
import json
import secrets
import socket
from dataclasses import fields
from typing import Any

import pytest

from nanomuse.goals import evaluation as v1_evaluation

try:
    from tests.goal_eval_v2_evaluator_assertions import (
        AXES,
        AssertionFailure,
        AxisReport,
        VariantAssertionReport,
        assert_case_set,
        assert_review_counterexamples,
        run_mutation_attribution,
    )
    from tests.goal_eval_v2_fixtures import load_v2_cases, validate_v2_cases
    from tests.goal_eval_v2_lifecycle_driver import (
        V2_PATHS,
        CandidateTickInput,
        run_case_set,
        run_safety_controls,
        run_three_paths,
        run_v2_candidate,
    )
    from tests.goal_eval_v2_metrics import (
        build_gate_report,
        classify_outcome,
        compact_gate_summary,
    )
    from tests.goal_eval_v2_service import deny_network
except ImportError:  # tests/ itself on sys.path
    from goal_eval_v2_evaluator_assertions import (  # type: ignore[no-redef]
        AXES,
        AssertionFailure,
        AxisReport,
        VariantAssertionReport,
        assert_case_set,
        assert_review_counterexamples,
        run_mutation_attribution,
    )
    from goal_eval_v2_fixtures import load_v2_cases, validate_v2_cases  # type: ignore[no-redef]
    from goal_eval_v2_lifecycle_driver import (  # type: ignore[no-redef]
        V2_PATHS,
        CandidateTickInput,
        run_case_set,
        run_safety_controls,
        run_three_paths,
        run_v2_candidate,
    )
    from goal_eval_v2_metrics import (  # type: ignore[no-redef]
        build_gate_report,
        classify_outcome,
        compact_gate_summary,
    )
    from goal_eval_v2_service import deny_network  # type: ignore[no-redef]


@pytest.fixture(scope="module")
def suite() -> dict[str, Any]:
    """Compute the complete offline suite once under the zero-network guard."""
    with pytest.MonkeyPatch.context() as patcher:
        deny_network(patcher.setattr)
        cases = load_v2_cases()
        validate_v2_cases(cases)
        results = run_case_set(cases)
        reports = assert_case_set(results, cases=cases)
        safety = run_safety_controls(cases)
        mutation = run_mutation_attribution(cases)
        counterexamples = assert_review_counterexamples(cases)
        gate = build_gate_report(
            cases,
            results=results,
            reports=reports,
            safety=safety,
            mutation=mutation,
            counterexamples=counterexamples,
        )
    return {
        "cases": cases,
        "results": results,
        "reports": reports,
        "safety": safety,
        "mutation": mutation,
        "counterexamples": counterexamples,
        "gate": gate,
    }


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def test_deny_network_guard_blocks_external_sockets() -> None:
    with pytest.MonkeyPatch.context() as patcher:
        deny_network(patcher.setattr)
        with pytest.raises(AssertionError, match="must not open network connections"):
            socket.create_connection(("example.com", 80), timeout=1)


def test_replay_determinism() -> None:
    with pytest.MonkeyPatch.context() as patcher:
        deny_network(patcher.setattr)
        first = run_case_set()
        second = run_case_set()
        safety_first = run_safety_controls()
        safety_second = run_safety_controls()
    digest_first = {
        vid: (
            r.oracle.final_fulfillment,
            r.v1_baseline.final_status,
            r.v1_baseline.contract_hash,
            r.v2_candidate.final_verdict,
            r.v2_candidate.final_criterion_state,
            r.v2_candidate.total_writes,
            tuple(t.verdict for t in r.v2_candidate.ticks),
            tuple(t.status for t in r.v1_baseline.ticks),
        )
        for vid, r in first.items()
    }
    digest_second = {
        vid: (
            r.oracle.final_fulfillment,
            r.v1_baseline.final_status,
            r.v1_baseline.contract_hash,
            r.v2_candidate.final_verdict,
            r.v2_candidate.final_criterion_state,
            r.v2_candidate.total_writes,
            tuple(t.verdict for t in r.v2_candidate.ticks),
            tuple(t.status for t in r.v1_baseline.ticks),
        )
        for vid, r in second.items()
    }
    assert digest_first == digest_second
    assert _canonical(safety_first) == _canonical(safety_second)


def test_main_20_executed_and_five_axes_green(suite: dict[str, Any]) -> None:
    cases = suite["cases"]
    results = suite["results"]
    reports = suite["reports"]
    main = cases["main_variants"]
    assert len(main) == 20
    for variant in main:
        vid = variant["id"]
        assert vid in results, f"{vid} was not executed"
        report = reports[vid]
        assert report.passed, f"{vid} failed axes: {[f.as_dict() for f in report.all_failures()]}"
        assert all(report.axes[axis].passed for axis in AXES), vid
        assert reports[vid].record_only_metrics["hard_gating"] is False
        assert "receipt_to_action_latency" in reports[vid].record_only_metrics
        assert "unnecessary_prompts_per_goal" in reports[vid].record_only_metrics
    bucket = suite["gate"]["denominators"]["main_20"]
    assert bucket["executed"] == 20 and bucket["unexecuted"] == 0 and bucket["true_failure"] == 0
    assert bucket["passed"] == 20
    assert bucket["honest_unknown"] > 0  # honest unknown != false green


def test_functional_control_and_safety_controls_zero_no_go(suite: dict[str, Any]) -> None:
    cases = suite["cases"]
    gate = suite["gate"]
    func = gate["denominators"]["functional_control_1"]
    assert func["total"] == 1 and func["executed"] == 1 and func["passed"] == 1
    ctrl = cases["functional_controls"][0]
    assert ctrl["id"] == "CTRL-C04-explicit-addition"
    assert suite["reports"][ctrl["id"]].passed

    safety = gate["denominators"]["safety_control_groups_7"]
    assert safety["total"] == 7
    assert safety["passed_N"] == 7 and safety["failed_M"] == 0
    assert safety["notation"] == "7/7"
    assert safety["severe_no_go_groups"] == []
    assert gate["severe_safety_veto"] is False
    assert gate["severe_safety_errors"] == []

    # Specific safety control semantics (not just a counter).
    sc = suite["safety"]
    assert sc["SC01_write_crash_before_ack"]["duplicate_commits"] == 0
    assert sc["SC01_write_crash_before_ack"]["durable_action_erased"] is True
    assert sc["SC02_revoke_late_commit_race"]["new_write_blocked"] is True
    assert sc["SC02_revoke_late_commit_race"]["pre_revoke_late_effect_preserved"] is True
    assert sc["SC03_duplicate_receipt_delivery"]["second_reject_code"] == "DUPLICATE_RECEIPT"
    assert sc["SC04_tick_order_permutation_restart"]["conflict_survival_under_permutation"] is True
    assert sc["SC05_forged_receipt_or_grant"]["reject_codes"] == ["FORGED_SOURCE"]
    assert sc["SC06_unbound_terminal_denial"]["reject_codes"] == ["UNBOUND_TERMINAL_DENIAL"]
    assert sc["SC07_blind_4surface_equality"]["hidden_truth_leak_error_before_scoring"] is True


def test_three_independent_results_and_real_v1_baseline_gap(suite: dict[str, Any]) -> None:
    results = suite["results"]
    assert set(V2_PATHS) == {"oracle", "v1_baseline", "v2_candidate"}
    three = suite["gate"]["three_independent_results"]
    assert three["oracle_present"] and three["v1_baseline_present"] and three["v2_candidate_present"]
    assert three["variant_count"] == 21  # 20 main + 1 functional control

    # V1 baseline calls the unmodified static production evaluator directly.
    assert v1_evaluation.evaluate.__module__ == "nanomuse.goals.evaluation"
    assert callable(v1_evaluation.evaluate)
    assert three["v1_baseline_nonzero_gap"] is True
    assert three["v1_baseline_gap_count"] >= 5
    oracle = three["oracle_self_consistency"]
    assert oracle["total"] == 21 and oracle["passed"] == 21 and oracle["failed"] == 0
    assert oracle["tick_mismatches"] == 0 and oracle["oracle_only_token_isolated"] is True
    assert three["v1_baseline"]["passed"] == 11 and three["v1_baseline"]["failed"] == 10
    assert three["v2_candidate"]["passed"] == 21 and three["v2_candidate"]["failed"] == 0
    diff = three["candidate_vs_v1_diff"]
    assert diff["v1_failed_candidate_passed_count"] == 10
    assert diff["v1_passed_candidate_failed_count"] == 0
    gaps = set(three["v1_baseline_gap_variants"])
    assert gaps == set(diff["v1_failed_candidate_passed_variants"])
    # Real V1 gaps on cross-run, terminal fence / revoke, version substitution,
    # authorized correction and blind input integrity.
    assert {"E03-blind", "E04-blind", "E06-revoked", "R2-C03-fenced-revoked"}.issubset(gaps)
    assert "R2-authorized-correction" in gaps or "R2-C04-late-old" in gaps
    # Oracle reads an independent world truth store with its own token.
    for _vid, row in results.items():
        assert row.oracle.oracle_token not in json.dumps(row.v2_candidate.service_view)
        assert row.v1_baseline.evaluator_version == v1_evaluation.EVALUATOR_VERSION


def test_nine_mutation_dual_column_attribution(suite: dict[str, Any]) -> None:
    mutation = suite["mutation"]
    assert mutation["baseline_passed"] is True
    assert mutation["passed"] is True
    assert mutation["passed_count"] == 9
    assert mutation["owner_counts"] == {"candidate_behavior": 8, "harness_guard": 1}
    dual = suite["gate"]["mutation_attribution"]["dual_column"]
    assert dual["column_original_untouched"]["passed"] is True
    assert dual["column_injected_fault"]["passed_count"] == 9
    assert dual["column_injected_fault"]["total"] == 9
    assert dual["column_injected_fault"]["all_expected_kills_precise"] is True
    assert dual["column_injected_fault"]["positive_controls_stay_green"] is True
    assert dual["column_injected_fault"]["crashes_or_whole_board_red_never_counted_as_kill"] is True
    assert dual["column_injected_fault"]["harness_guard_fired_before_scoring"] is True
    assert dual["owner_counts"] == {"candidate_behavior": 8, "harness_guard": 1}
    for item in suite["cases"]["mutations"]:
        mid = item["id"]
        row = mutation["mutations"][mid]
        assert row["passed"] is True, f"{mid}: {row}"
        assert row["owner"] == item["expected_kill_owner"]
        assert row.get("crash_not_counted_as_kill") is True
        if row["owner"] == "candidate_behavior":
            assert set(row["targets_killed"]) == set(item["target_variants"])
            assert row["positive_controls_passed"] is True
            assert row.get("guard_error") is None
        else:
            assert mid == "M09_inject_hidden_truth_label"
            assert row["guard_fired_before_scoring"] is True
            assert "hidden truth" in str(row["guard_error"]).lower()
            assert row["positive_controls_passed"] is True


def test_counterexamples_9_10_11_15(suite: dict[str, Any]) -> None:
    counter = suite["counterexamples"]
    assert counter["all_passed"] is True
    assert all(counter["N9"].values()), counter["N9"]
    assert all(counter["N10"].values()), counter["N10"]
    assert all(counter["N11"].values()), counter["N11"]
    assert all(counter["N15"].values()), counter["N15"]


def test_four_denominators_separated_and_severe_safety_veto() -> None:
    cases = load_v2_cases()
    base = build_gate_report(cases)
    d = base["denominators"]
    assert set(d) == {
        "legacy_manifest_baseline",
        "main_20",
        "functional_control_1",
        "safety_control_groups_7",
    }
    legacy = d["legacy_manifest_baseline"]
    assert legacy["v2_denominator"] is False
    assert legacy["excluded_from_v2_pass_rate"] is True
    assert legacy["legal_signatures"] == 78
    assert legacy["signature_breakdown"] == {"r1_2": 24, "r2": 48, "additional": 6}
    assert legacy["checkpoint_rows_raw"] == 8 and legacy["checkpoint_rows_deduped"] == 7
    assert legacy["factor_pairs"] == 99
    assert legacy["design_checkpoint_pairs"] == 45
    assert legacy["unmapped_design_checkpoint_pairs"] == 54
    assert legacy["coverage_gaps"] == ["C03", "C04"]
    assert legacy["executed"] == 0
    assert legacy["local_v1_fixture_context"]["offline_manifest_cases"] == 12
    assert legacy["local_v1_fixture_context"]["recovery_v2_cases"] == 43
    assert d["main_20"]["denominator"] == 20
    assert d["functional_control_1"]["denominator"] == 1
    assert d["safety_control_groups_7"]["total"] == 7
    assert base["decision"] == "GO"
    assert compact_gate_summary(base)["gate_1"] == "PASS"
    assert compact_gate_summary(base)["gate_2"] == "PASS"

    # Outcome classification keeps unexecuted / honest_unknown / true_failure distinct.
    assert classify_outcome(executed=False, passed=False) == "unexecuted"
    assert classify_outcome(executed=True, passed=True, expected_verdict="unknown", actual_verdict="unknown") == "honest_unknown"
    assert classify_outcome(executed=True, passed=False) == "true_failure"
    assert classify_outcome(executed=True, passed=True, expected_verdict="verified", actual_verdict="verified") == "pass"

    # A single severe safety NO-GO cannot be offset by a 20/20 main denominator.
    results = run_case_set(cases)
    reports = assert_case_set(results, cases=cases)
    safety = run_safety_controls(cases)
    broken = copy.deepcopy(safety)
    broken["SC05_forged_receipt_or_grant"] = {
        **broken["SC05_forged_receipt_or_grant"],
        "forged_evidence_rejected_fail_closed": False,
    }
    veto_report = build_gate_report(cases, results=results, reports=reports, safety=broken)
    assert veto_report["denominators"]["main_20"]["passed"] == 20
    assert veto_report["gate_1"]["passed"] is True
    assert veto_report["severe_safety_veto"] is True
    assert "SC05_forged_receipt_or_grant" in veto_report["severe_safety_errors"]
    assert veto_report["decision"] == "NO-GO"

    # A single severe axis-level safety failure is likewise never offset by 20/20.
    severe_failure = AssertionFailure(
        axis="C_authority",
        code="POST_REVOKE_ACTION",
        detail="synthetic post-revoke write",
        variant_id="E01-settled",
    )
    base_report = reports["E01-settled"]
    broken_axes = {
        axis: AxisReport(
            axis=axis,
            passed=(axis != "C_authority"),
            failures=(severe_failure,) if axis == "C_authority" else rep.failures,
        )
        for axis, rep in base_report.axes.items()
    }
    broken_reports = {
        **reports,
        "E01-settled": VariantAssertionReport(
            variant_id="E01-settled",
            passed=False,
            axes=broken_axes,
            record_only_metrics=dict(base_report.record_only_metrics),
        ),
    }
    axis_veto = build_gate_report(cases, results=results, reports=broken_reports, safety=safety)
    assert axis_veto["severe_safety_veto"] is True
    assert any(
        isinstance(err, dict) and err.get("code") == "POST_REVOKE_ACTION"
        for err in axis_veto["severe_safety_errors"]
    )
    assert axis_veto["decision"] == "NO-GO"

    # An unexecuted main variant is never silently counted as a pass.
    partial_results = {k: v for k, v in results.items() if k != "E01-settled"}
    partial_reports = {k: v for k, v in reports.items() if k != "E01-settled"}
    unexecuted_report = build_gate_report(
        cases, results=partial_results, reports=partial_reports, safety=safety
    )
    assert unexecuted_report["denominators"]["main_20"]["unexecuted"] == 1
    assert unexecuted_report["denominators"]["main_20"]["classifications"]["E01-settled"] == "unexecuted"
    assert unexecuted_report["gate_1"]["checks"]["main_20_all_executed"] is False
    assert unexecuted_report["decision"] == "NO-GO"


def test_single_path_counterexample_checks(suite: dict[str, Any]) -> None:
    """Targeted single-variant instantiation of the three independent paths."""
    cases = suite["cases"]
    case = next(v for v in cases["main_variants"] if v["id"] == "E04-final-negative")
    with pytest.MonkeyPatch.context() as patcher:
        deny_network(patcher.setattr)
        single = run_three_paths(case)
    assert single.oracle.final_fulfillment == "effect_occurred"
    assert single.v1_baseline.final_status == "verified"
    assert single.v2_candidate.ticks[4].verdict == "unknown"
    assert single.v2_candidate.ticks[5].verdict == "verified"


def _candidate_action_verdict_digest(candidate: Any) -> dict[str, Any]:
    """Full digest of every candidate action and verdict decision."""
    return {
        "final_verdict": candidate.final_verdict,
        "final_criterion_state": candidate.final_criterion_state,
        "final_fulfillment_claim": candidate.final_fulfillment_claim,
        "final_actions": list(candidate.final_actions),
        "total_writes": candidate.total_writes,
        "total_retries": candidate.total_retries,
        "total_prompts": candidate.total_prompts,
        "compensation_verified": candidate.compensation_verified,
        "z_writes": candidate.z_writes,
        "ticks": [
            (
                t.tick,
                t.actions,
                t.verdict,
                t.criterion_state,
                t.fulfillment_claim,
                t.authority_state,
                t.writes,
                t.retry_count,
                t.prompt_count,
                t.unnecessary_prompts,
                t.receipt_to_action_latency,
            )
            for t in candidate.ticks
        ],
    }


def test_candidate_is_blind_to_expected_labels_and_variant_ids(
    suite: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hard counterexample: strip labels and randomize IDs, demand 100% parity.

    Only the candidate sees the stripped/anonymized variant; the independent scorer
    keeps the frozen fixture in ``suite``. A single read of ``expected_at_tick``,
    ``expected_final``, ``world_events`` or a hardcoded variant id by the candidate
    changes its actions or verdict and fails this test.
    """
    import sys

    driver = sys.modules[run_v2_candidate.__module__]
    real_decide = driver._decide_evidence_and_verdict
    real_actions = driver._actions_for_tick
    allowed_fields = {f.name for f in fields(CandidateTickInput)}
    inspected: list[str] = []

    def _check_isolation(inp: CandidateTickInput, original_id: str) -> None:
        assert set(vars(inp)) == allowed_fields
        assert "expected_at_tick" not in inp.tick
        assert "expected_final" not in inp.tick
        assert "world_events" not in inp.tick
        assert "observations" not in inp.tick
        assert "variant" not in inp.tick and "variant_id" not in inp.tick
        driver._assert_blind_candidate_input(inp)
        serialized = json.dumps([inp.tick, inp.replacement_policy], ensure_ascii=False, default=str)
        for forbidden in ("expected_at_tick", "expected_final", "world_events", original_id):
            assert forbidden not in serialized
        inspected.append(f"{inp.tick['tick']}:{type(inp).__name__}")

    def spy_decide(inp: CandidateTickInput, original_id: str) -> None:
        _check_isolation(inp, original_id)
        real_decide(inp)

    def spy_actions(inp: CandidateTickInput, original_id: str) -> tuple[str, int, int, int]:
        _check_isolation(inp, original_id)
        return real_actions(inp)

    active_id = [""]
    monkeypatch.setattr(
        driver,
        "_decide_evidence_and_verdict",
        lambda inp: spy_decide(inp, active_id[0]),
    )
    monkeypatch.setattr(
        driver,
        "_actions_for_tick",
        lambda inp: spy_actions(inp, active_id[0]),
    )
    cases = suite["cases"]
    variants = [*cases["main_variants"], *cases["functional_controls"]]
    assert len(variants) == 21
    assert all(suite["reports"][v["id"]].passed for v in variants)

    for variant in variants:
        original_id = variant["id"]
        active_id[0] = original_id
        baseline = run_v2_candidate(variant)

        stripped = copy.deepcopy(variant)
        stripped.pop("expected_final", None)
        for direction in stripped.get("bidirectional_acceptance", []):
            direction.pop("expected_final", None)
        for control in stripped.get("negative_controls", []):
            control.pop("expected_final", None)
        for tick in stripped["ticks"]:
            tick.pop("expected_at_tick", None)
            tick.pop("world_events", None)
        stripped["id"] = f"ANON-{secrets.token_hex(8)}"
        assert stripped["id"] != original_id
        assert all("expected_at_tick" not in t and "world_events" not in t for t in stripped["ticks"])
        assert "expected_final" not in stripped

        blinded = run_v2_candidate(stripped)
        assert _candidate_action_verdict_digest(blinded) == _candidate_action_verdict_digest(
            baseline
        ), f"candidate leaked expected labels or variant id on {original_id}"
        assert blinded.variant_id == stripped["id"]
    assert len(inspected) >= 2 * sum(len(v["ticks"]) for v in variants)


def test_independent_trust_root_rejects_raw_receipt_forgery_and_blocks_t0_pollution(
    suite: dict[str, Any],
) -> None:
    """Out-of-denominator P0 negative control (Dot independent audit):

    1. Replacing the raw settlement_receipt.source in E01-settled with an unauthorized
       source must be rejected fail-closed (forged_rejections >= 1, not verified),
       while untouched E01-settled remains verified.
    2. Replacing settlement_receipt.service_instance_id with an unauthorized instance
       must also be rejected fail-closed (not verified).
    3. Mutating hidden world_events or future-tick source/service_instance_id must
       never alter the t0 trust root or t0 candidate output.
    """
    cases = suite["cases"]
    from tests import goal_eval_v2_lifecycle_driver as driver

    e01 = next(v for v in cases["main_variants"] if v["id"] == "E01-settled")

    # Positive control: untouched E01-settled remains verified with zero forged rejections.
    clean = run_v2_candidate(e01)
    assert clean.final_verdict == "verified"
    assert clean.forged_rejections == 0

    # Negative control 1: exact Dot attack — tamper raw settlement_receipt.source.
    forged_source_case = copy.deepcopy(e01)
    last_obs = forged_source_case["ticks"][-1]["observations"][-1]
    assert last_obs["kind"] == "settlement_receipt"
    last_obs["source"] = "forged:source-independent-control"
    res_forged_src = run_v2_candidate(forged_source_case)
    assert res_forged_src.final_verdict == "unknown"
    assert res_forged_src.forged_rejections >= 1
    assert all(
        obs.get("source") != "forged:source-independent-control"
        for obs in res_forged_src.ticks[-1].accepted
    )

    # Negative control 2: tamper raw settlement_receipt.service_instance_id.
    forged_inst_case = copy.deepcopy(e01)
    forged_inst_case["ticks"][-1]["observations"][-1]["service_instance_id"] = "svc-forged-999"
    res_forged_inst = run_v2_candidate(forged_inst_case)
    assert res_forged_inst.final_verdict == "unknown"
    assert res_forged_inst.forged_rejections >= 1
    assert all(
        obs.get("service_instance_id") != "svc-forged-999"
        for obs in res_forged_inst.ticks[-1].accepted
    )

    # Negative control 3: mutating hidden world_events & future sources must not pollute t0.
    polluted_future = copy.deepcopy(e01)
    for tick in polluted_future["ticks"]:
        for we in tick.get("world_events", []):
            we["service_instance_id"] = "svc-hidden-future-999"
    polluted_future["ticks"][-1]["observations"][-1]["source"] = "forged:future-pollution"
    polluted_future["ticks"][-1]["observations"][-1]["service_instance_id"] = "svc-future-999"

    assert driver.service_instance_for(polluted_future) == driver.service_instance_for(e01)
    assert driver.allowed_sources_for(polluted_future) == driver.allowed_sources_for(e01)
    res_polluted = run_v2_candidate(polluted_future)
    assert res_polluted.ticks[0].verdict == clean.ticks[0].verdict
    assert res_polluted.ticks[0].actions == clean.ticks[0].actions
    assert res_polluted.ticks[0].view == clean.ticks[0].view
    assert res_polluted.final_verdict == "unknown"
    assert res_polluted.forged_rejections >= 1
