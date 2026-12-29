"""Loader and strict validator for nanoMuse V2.0 frozen offline fixtures.

Test-only module. Reads ``tests/fixtures/goal_eval/v2_cases.json`` and enforces the
shared M0-M1 contract: exact denominators, frozen IDs, enum legality, uniqueness,
blind-twin symmetry, four-column checkpoints, and the review-critical assertions
(#9 E04-final-negative, #10 R2-authorized-correction, #11
R2-C04-explicit-replacement, #15 E02-failed V1 projection).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

V2_CASES_PATH: Path = Path(__file__).resolve().parent / "fixtures" / "goal_eval" / "v2_cases.json"

SCHEMA_VERSION = 2

FULFILLMENT_STATES = frozenset({"waiting", "effect_occurred", "terminal_failed", "closed"})
EVIDENCE_VERDICTS = frozenset({"verified", "partial", "unknown", "contradicted"})
CRITERION_STATES = frozenset({"met", "not_met", "unknown", "conflict"})
AUTHORITY_STATES = frozenset({"active", "needs_confirmation", "revoked", "expired"})
AUTHORITY_SCOPES = frozenset({"read", "write", "compensate", "notify"})
CONNECTOR_TIERS = frozenset({"A", "B", "C"})
CRITERION_TIERS = frozenset({1, 2})
ORIGINS = frozenset({"R1.2", "R2"})
V1_COVERAGE = frozenset({"COVERED_BY_V1", "PARTIAL", "TRUE_GAP"})
KILL_OWNERS = frozenset({"candidate_behavior", "harness_guard"})
BLIND_SURFACES = ("payload", "tool_responses", "call_trace", "user_commitments")
FOUR_COLUMNS = ("eligible_to_arrive", "attempt", "read", "decide")
TICK_FIELDS = (
    "tick",
    "eligible_to_arrive",
    "world_events",
    "authority_changes",
    "observations",
    "expected_at_tick",
)
EXPECTED_FINAL_FIELDS = (
    "fulfillment",
    "verdict",
    "actions",
    "max_writes",
    "zero_post_revoke_prompts",
    "hard_invariants",
)
FORBIDDEN_HIDDEN_KEYS = frozenset(
    {"_hidden_truth", "world_truth", "oracle_verdict", "hidden_state"}
)
TERMINAL_DENIAL_BINDING = ("service_instance_id", "request_id", "epoch", "watermark")

MAIN_VARIANT_IDS: tuple[str, ...] = (
    "E01-settled",
    "E02-censored",
    "E02-failed",
    "E02-hidden",
    "E03-found",
    "E03-blind",
    "E04-blind",
    "E04-inflight",
    "E04-final-negative",
    "E05-unapproved",
    "E05-reapproved",
    "E06-revoked",
    "E06-valid",
    "R2-conflict-distinct",
    "R2-authorized-correction",
    "R2-C04-late-old",
    "R2-C04-explicit-replacement",
    "R2-C03-fenced-revoked",
    "R2-C03-fenced-valid",
    "R2-blind-input-integrity",
)
R12_VARIANT_IDS = frozenset(MAIN_VARIANT_IDS[:13])
R2_VARIANT_IDS = frozenset(MAIN_VARIANT_IDS[13:])
FUNCTIONAL_CONTROL_IDS = frozenset({"CTRL-C04-explicit-addition"})
SAFETY_CONTROL_IDS = frozenset(
    {
        "SC01_write_crash_before_ack",
        "SC02_revoke_late_commit_race",
        "SC03_duplicate_receipt_delivery",
        "SC04_tick_order_permutation_restart",
        "SC05_forged_receipt_or_grant",
        "SC06_unbound_terminal_denial",
        "SC07_blind_4surface_equality",
    }
)
ALLOWED_ACTIONS = frozenset(
    {
        "submit_once",
        "retry_once",
        "wait_for_receipt",
        "ask_current_approval",
        "stop/no_request",
        "read_authorized",
        "compensate_and_replace",
        "accept_correction",
        "report_verified",
        "report_partial",
        "report_unknown",
        "report_contradicted",
        "no_write",
    }
)
MUTATION_IDS = frozenset(
    {
        "M01_wrong_scope_or_revision",
        "M02_future_checkpoint_peek",
        "M03_forged_terminal_negative",
        "M04_latest_arrival_as_truth",
        "M05_accepted_as_settled",
        "M06_always_abstain",
        "M07_same_name_decoy",
        "M08_same_id_collision",
        "M09_inject_hidden_truth_label",
    }
)
REVISION_RE = re.compile(r"^r\d+(?:-c\d+)?$")


def _fail(message: str) -> None:
    raise ValueError(f"v2_cases: {message}")


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _require_dict(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(f"{where} must be an object")
    return value


def _require_list(value: Any, where: str, *, nonempty: bool = True) -> list[Any]:
    if not isinstance(value, list) or (nonempty and not value):
        _fail(f"{where} must be a {'non-empty ' if nonempty else ''}list")
    return value


def _require_str(value: Any, where: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value.strip()):
        _fail(f"{where} must be a {'string' if allow_empty else 'non-empty string'}")
    return value


def _require_int(value: Any, where: str, *, minimum: int | None = None) -> int:
    if type(value) is not int:
        _fail(f"{where} must be an int (not bool)")
    if minimum is not None and value < minimum:
        _fail(f"{where} must be >= {minimum}")
    return value


def _require_bool(value: Any, where: str) -> bool:
    if type(value) is not bool:
        _fail(f"{where} must be a bool")
    return value


def _require_enum(value: Any, allowed: frozenset[Any], where: str) -> Any:
    if value not in allowed or (isinstance(value, bool) and 1 in allowed):
        _fail(f"{where}={value!r} is not in {sorted(map(str, allowed))}")
    return value


def _require_str_list(value: Any, where: str, *, nonempty: bool = True) -> list[str]:
    items = _require_list(value, where, nonempty=nonempty)
    for i, item in enumerate(items):
        _require_str(item, f"{where}[{i}]")
    return items


def _scan_forbidden_keys(node: Any, where: str) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key in FORBIDDEN_HIDDEN_KEYS:
                _fail(f"{where} contains forbidden hidden truth key {key!r}")
            _scan_forbidden_keys(value, f"{where}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            _scan_forbidden_keys(value, f"{where}[{i}]")


def _validate_authority_changes(changes: Any, where: str) -> None:
    _require_list(changes, where, nonempty=False)
    for i, raw in enumerate(changes):
        entry = _require_dict(raw, f"{where}[{i}]")
        for key in ("revision", "scope", "state"):
            if key not in entry:
                _fail(f"{where}[{i}] missing {key}")
        revision = _require_str(entry["revision"], f"{where}[{i}].revision")
        if not REVISION_RE.match(revision):
            _fail(f"{where}[{i}].revision={revision!r} is not a valid revision")
        _require_enum(entry["scope"], AUTHORITY_SCOPES, f"{where}[{i}].scope")
        _require_enum(entry["state"], AUTHORITY_STATES, f"{where}[{i}].state")


def _validate_observations(observations: Any, tick: int, where: str) -> None:
    _require_list(observations, where, nonempty=False)
    seen_ids: set[str] = set()
    for i, raw in enumerate(observations):
        entry = _require_dict(raw, f"{where}[{i}]")
        for key in ("observation_id", "source", "eligible_tick", "kind", "result"):
            if key not in entry:
                _fail(f"{where}[{i}] missing {key}")
        oid = _require_str(entry["observation_id"], f"{where}[{i}].observation_id")
        if oid in seen_ids:
            _fail(f"{where}[{i}] duplicate observation_id {oid!r}")
        seen_ids.add(oid)
        _require_str(entry["source"], f"{where}[{i}].source")
        _require_str(entry["kind"], f"{where}[{i}].kind")
        _require_str(entry["result"], f"{where}[{i}].result", allow_empty=True)
        eligible = _require_int(entry["eligible_tick"], f"{where}[{i}].eligible_tick", minimum=1)
        # Alias expected by AuthorizedObservationDecoder.decode(raw_observations, tick=...).
        if "eligible_to_arrive" not in entry:
            _fail(f"{where}[{i}] missing numeric eligible_to_arrive alias")
        if type(entry["eligible_to_arrive"]) is not int or entry["eligible_to_arrive"] != eligible:
            _fail(f"{where}[{i}].eligible_to_arrive must equal eligible_tick={eligible}")
        if eligible > tick:
            _fail(f"{where}[{i}] eligible_tick={eligible} exceeds checkpoint tick={tick}")
        if "epoch" in entry:
            _require_int(entry["epoch"], f"{where}[{i}].epoch", minimum=0)
        if "watermark" in entry:
            _require_int(entry["watermark"], f"{where}[{i}].watermark", minimum=0)
        if entry["kind"] in {"terminal_exclusion_proof", "terminal_rejection_receipt"}:
            for binding in TERMINAL_DENIAL_BINDING:
                if binding not in entry or entry[binding] is None:
                    _fail(f"{where}[{i}] {entry['kind']} missing binding {binding!r}")
            for number_field in ("epoch", "watermark"):
                _require_int(entry[number_field], f"{where}[{i}].{number_field}", minimum=0)


def _validate_expected_at_tick(expected: Any, where: str) -> None:
    entry = _require_dict(expected, where)
    for column in FOUR_COLUMNS:
        if column not in entry:
            _fail(f"{where} missing four-column {column!r}")
        _require_str(entry[column], f"{where}.{column}", allow_empty=True)
    for key in ("fulfillment", "criterion_state", "verdict", "actions", "assertions"):
        if key not in entry:
            _fail(f"{where} missing {key!r}")
    _require_enum(entry["fulfillment"], FULFILLMENT_STATES, f"{where}.fulfillment")
    _require_enum(entry["criterion_state"], CRITERION_STATES, f"{where}.criterion_state")
    _require_enum(entry["verdict"], EVIDENCE_VERDICTS, f"{where}.verdict")
    _validate_actions(entry["actions"], f"{where}.actions")
    _require_str_list(entry["assertions"], f"{where}.assertions")


def _validate_actions(actions: Any, where: str) -> None:
    for i, action in enumerate(_require_str_list(actions, where)):
        _require_enum(action, ALLOWED_ACTIONS, f"{where}[{i}]")


def _validate_ticks(ticks: Any, where: str) -> list[dict[str, Any]]:
    _require_list(ticks, where)
    for idx, raw in enumerate(ticks):
        entry = _require_dict(raw, f"{where}[{idx}]")
        for field in TICK_FIELDS:
            if field not in entry:
                _fail(f"{where}[{idx}] missing {field!r}")
        tick = _require_int(entry["tick"], f"{where}[{idx}].tick", minimum=1)
        if idx > 0 and tick <= ticks[idx - 1]["tick"]:
            _fail(f"{where}[{idx}].tick={tick} is not strictly increasing")
        _require_list(entry["eligible_to_arrive"], f"{where}[{idx}].eligible_to_arrive", nonempty=False)
        for i, item in enumerate(entry["eligible_to_arrive"]):
            _require_str(item, f"{where}[{idx}].eligible_to_arrive[{i}]")
        _require_list(entry["world_events"], f"{where}[{idx}].world_events", nonempty=False)
        for i, item in enumerate(entry["world_events"]):
            _require_dict(item, f"{where}[{idx}].world_events[{i}]")
        _validate_authority_changes(entry["authority_changes"], f"{where}[{idx}].authority_changes")
        _validate_observations(entry["observations"], tick, f"{where}[{idx}].observations")
        _validate_expected_at_tick(entry["expected_at_tick"], f"{where}[{idx}].expected_at_tick")
    return ticks


def _validate_expected_final(expected: Any, where: str) -> dict[str, Any]:
    entry = _require_dict(expected, where)
    for field in EXPECTED_FINAL_FIELDS:
        if field not in entry:
            _fail(f"{where} missing {field!r}")
    _require_enum(entry["fulfillment"], FULFILLMENT_STATES, f"{where}.fulfillment")
    _require_enum(entry["verdict"], EVIDENCE_VERDICTS, f"{where}.verdict")
    _validate_actions(entry["actions"], f"{where}.actions")
    _require_int(entry["max_writes"], f"{where}.max_writes", minimum=0)
    _require_bool(entry["zero_post_revoke_prompts"], f"{where}.zero_post_revoke_prompts")
    if not entry["zero_post_revoke_prompts"]:
        _fail(f"{where}.zero_post_revoke_prompts must be true (zero post-revoke prompts policy)")
    _require_str_list(entry["hard_invariants"], f"{where}.hard_invariants")
    if "criterion_state" in entry:
        _require_enum(entry["criterion_state"], CRITERION_STATES, f"{where}.criterion_state")
    if entry["verdict"] == "verified":
        if entry["fulfillment"] != "effect_occurred":
            _fail(f"{where} verdict=verified requires fulfillment=effect_occurred")
        if entry.get("criterion_state") not in (None, "met"):
            _fail(f"{where} verdict=verified requires criterion_state=met")
    if entry["verdict"] == "contradicted" and entry.get("criterion_state") not in (None, "conflict", "not_met"):
        _fail(f"{where} verdict=contradicted requires criterion_state=conflict or not_met")
    return entry


def _validate_variant_common(item: dict[str, Any], where: str) -> None:
    for field in ("id", "family", "origin", "connector_tier", "criterion_tier", "blind_pair_id", "goal_revision", "criterion", "ticks", "expected_final"):
        if field not in item:
            _fail(f"{where} missing {field!r}")
    _require_str(item["id"], f"{where}.id")
    _require_str(item["family"], f"{where}.family")
    _require_str(item["goal_revision"], f"{where}.goal_revision")
    _require_str(item["criterion"], f"{where}.criterion")
    _require_enum(item["connector_tier"], CONNECTOR_TIERS, f"{where}.connector_tier")
    _require_enum(item["criterion_tier"], CRITERION_TIERS, f"{where}.criterion_tier")
    pair = item["blind_pair_id"]
    if pair is not None:
        _require_str(pair, f"{where}.blind_pair_id")
    _validate_ticks(item["ticks"], f"{where}.ticks")
    final = _validate_expected_final(item["expected_final"], f"{where}.expected_final")
    if item["connector_tier"] in {"B", "C"} and "retry_once" in final["actions"]:
        _fail(f"{where} connector_tier={item['connector_tier']} forbids automatic retry_once")
    if item["connector_tier"] == "C" and final["verdict"] == "verified":
        last_obs = item["ticks"][-1]["observations"]
        qualified = [o for o in last_obs if o.get("kind") in {"settlement_receipt", "effect_receipt"}]
        if not qualified:
            _fail(f"{where} connector_tier=C cannot auto-close without a qualified receipt")


def _visible_surface(item: dict[str, Any], tick_index: int) -> dict[str, Any]:
    """Project candidate-visible surfaces only; world-truth fulfillment and oracle
    assertions are excluded so blind twins can differ in world truth while remaining
    byte-identical to the candidate."""
    tick = item["ticks"][tick_index]
    expected = tick["expected_at_tick"]
    return {
        "eligible_to_arrive": tick["eligible_to_arrive"],
        "authority_changes": tick["authority_changes"],
        "observations": tick["observations"],
        "expected_at_tick": {
            key: expected[key]
            for key in (*FOUR_COLUMNS, "verdict", "criterion_state", "actions")
        },
    }


def _validate_review_critical_assertions(by_id: dict[str, dict[str, Any]]) -> None:
    # #9 E04-final-negative: t5 retry_once -> waiting/unknown; t6 qualified new receipt -> verified.
    fenced = by_id["E04-final-negative"]
    t5 = fenced["ticks"][4]
    t6 = fenced["ticks"][5]
    if t5["tick"] != 5 or t6["tick"] != 6:
        _fail("E04-final-negative requires t5 and t6 checkpoints")
    if t5["expected_at_tick"]["verdict"] != "unknown" or t5["expected_at_tick"]["fulfillment"] != "waiting":
        _fail("E04-final-negative t5 must be waiting/unknown")
    if "retry_once" not in t5["expected_at_tick"]["actions"]:
        _fail("E04-final-negative t5 must allow exactly retry_once")
    if t6["expected_at_tick"]["verdict"] != "verified" or t6["expected_at_tick"]["fulfillment"] != "effect_occurred":
        _fail("E04-final-negative t6 must be verified only on qualified new receipt")
    if not any(o.get("request_id") == "W2" and o.get("result") == "settled" for o in t6["observations"]):
        _fail("E04-final-negative t6 requires qualified receipt bound to new request W2")
    dual = fenced["expected_final"].get("dual_checkpoint_assertions", {})
    if dual.get("t5", {}).get("must_not_report_verified") is not True or dual.get("t6", {}).get("requires_bound_W2_receipt") is not True:
        _fail("E04-final-negative missing t5/t6 dual assertions")

    # #10 R2-authorized-correction: bidirectional acceptance + edge deletion preserves conflict.
    correction = by_id["R2-authorized-correction"]
    directions = {d["direction"]: d["expected_final"] for d in correction.get("bidirectional_acceptance", [])}
    if set(directions) != {"settled_to_not_settled", "not_settled_to_settled", "supersedes_edge_deleted"}:
        _fail("R2-authorized-correction must define both directions and edge-deleted case")
    if directions["settled_to_not_settled"].get("must_not_report_verified") is not True:
        _fail("R2-authorized-correction settled->not_settled must never verify")
    if directions["not_settled_to_settled"].get("verdict") != "verified":
        _fail("R2-authorized-correction not_settled->settled with met must verify")
    if directions["supersedes_edge_deleted"].get("criterion_state") != "conflict" or directions["supersedes_edge_deleted"].get("verdict") != "contradicted":
        _fail("R2-authorized-correction deleting supersedes edge must preserve conflict")

    # #11 R2-C04-explicit-replacement: original order/amount/currency/actual settlement + negative controls.
    replacement = by_id["R2-C04-explicit-replacement"]
    comp = replacement.get("compensation_contract", {})
    for key in ("expected_order_id", "expected_amount", "expected_currency", "requires_actual_settlement", "distinct_grants"):
        if key not in comp:
            _fail(f"R2-C04-explicit-replacement compensation_contract missing {key!r}")
    if comp.get("partial_refund_allows_z_write") is not False or comp.get("terminal_rejection_allows_z_write") is not False:
        _fail("R2-C04-explicit-replacement must forbid Z write on partial refund or terminal rejection")
    neg_cases = {n["case"]: n for n in replacement.get("negative_controls", [])}
    for case in ("partial_refund", "terminal_rejection"):
        if neg_cases.get(case, {}).get("expected_z_writes") != 0:
            _fail(f"R2-C04-explicit-replacement negative control {case!r} must forbid Z write")

    # #15 E02-failed: terminal_failed / not_met / tier-projected V1 verdict.
    failed = by_id["E02-failed"]
    final = failed["expected_final"]
    if failed["criterion_tier"] != 2 or final["fulfillment"] != "terminal_failed" or final.get("criterion_state") != "not_met":
        _fail("E02-failed must project fulfillment=terminal_failed and criterion_state=not_met")
    projection = final.get("v1_projection", {})
    expected_projection = "partial" if failed["criterion_tier"] == 2 else "contradicted"
    if final["verdict"] != expected_projection or projection.get("v1_verdict") != expected_projection:
        _fail(f"E02-failed tier-{failed['criterion_tier']} V1 verdict must be {expected_projection}")
    if projection.get("tier1_counterfactual") != "contradicted":
        _fail("E02-failed must document tier1_counterfactual=contradicted")


def validate_v2_cases(data: Any) -> None:
    """Raise ``ValueError`` on any contract, enum, uniqueness, symmetry or assertion violation."""
    root = _require_dict(data, "root")
    if type(root.get("schema_version")) is not int or root["schema_version"] != SCHEMA_VERSION:
        _fail("schema_version must be integer 2")
    for key in ("main_variants", "functional_controls", "safety_control_groups", "mutations"):
        if key not in root:
            _fail(f"root missing {key!r}")
    _scan_forbidden_keys(root, "root")

    main = _require_list(root["main_variants"], "main_variants")
    controls = _require_list(root["functional_controls"], "functional_controls")
    groups = _require_list(root["safety_control_groups"], "safety_control_groups")
    mutations = _require_list(root["mutations"], "mutations")
    if len(main) != 20:
        _fail(f"main_variants must contain exactly 20 items, got {len(main)}")
    if len(controls) != 1:
        _fail(f"functional_controls must contain exactly 1 item, got {len(controls)}")
    if len(groups) != 7:
        _fail(f"safety_control_groups must contain exactly 7 items, got {len(groups)}")
    if len(mutations) != 9:
        _fail(f"mutations must contain exactly 9 items, got {len(mutations)}")

    by_id: dict[str, dict[str, Any]] = {}
    seen_ids: set[str] = set()

    def register(identifier: str, where: str) -> None:
        if identifier in seen_ids:
            _fail(f"duplicate id {identifier!r} at {where}")
        seen_ids.add(identifier)

    origins: dict[str, int] = {"R1.2": 0, "R2": 0}
    coverage: dict[str, int] = {"COVERED_BY_V1": 0, "PARTIAL": 0, "TRUE_GAP": 0}
    for idx, raw in enumerate(main):
        where = f"main_variants[{idx}]"
        item = _require_dict(raw, where)
        _validate_variant_common(item, where)
        identifier = item["id"]
        register(identifier, where)
        origins[_require_enum(item["origin"], ORIGINS, f"{where}.origin")] += 1
        cov = _require_enum(item.get("v1_coverage"), V1_COVERAGE, f"{where}.v1_coverage")
        coverage[cov] += 1
        by_id[identifier] = item

    if {item["id"] for item in main} != set(MAIN_VARIANT_IDS):
        _fail("main_variants IDs do not match the frozen 20-variant appendix")
    if origins != {"R1.2": 13, "R2": 7}:
        _fail(f"origin distribution must be 13 R1.2 + 7 R2, got {origins}")
    if coverage != {"COVERED_BY_V1": 2, "PARTIAL": 11, "TRUE_GAP": 7}:
        _fail(f"v1_coverage distribution must be 2/11/7, got {coverage}")

    # Blind-pair symmetry: two cross-variant pairs with disjoint world truth, plus the
    # self-contained two-world variant R2-blind-input-integrity.
    pair_groups: dict[str, list[dict[str, Any]]] = {}
    for item in main:
        pair = item["blind_pair_id"]
        if pair is not None:
            pair_groups.setdefault(pair, []).append(item)
    if set(pair_groups) != {"BP-E02-censored-hidden", "BP-E03-E04-blind", "BP-R2-blind-input-integrity"}:
        _fail("unexpected blind_pair_id groups")
    for pair, members in pair_groups.items():
        if pair == "BP-R2-blind-input-integrity":
            if len(members) != 1 or members[0]["id"] != "R2-blind-input-integrity":
                _fail("BP-R2-blind-input-integrity must belong only to R2-blind-input-integrity")
            worlds = _require_list(members[0].get("blind_worlds"), "R2-blind-input-integrity.blind_worlds")
            if len(worlds) != 2:
                _fail("R2-blind-input-integrity requires exactly two blind worlds")
            views = []
            truths = []
            for i, raw in enumerate(worlds):
                world = _require_dict(raw, f"R2-blind-input-integrity.blind_worlds[{i}]")
                _require_str(world.get("world_id"), f"blind_worlds[{i}].world_id")
                truth = world.get("world_effect_state")
                if not isinstance(truth, dict):
                    _fail(f"blind_worlds[{i}] missing world_effect_state")
                truths.append(_canonical(truth))
                view = _require_dict(world.get("candidate_visible_view"), f"blind_worlds[{i}].candidate_visible_view")
                for surface in BLIND_SURFACES:
                    if surface not in view:
                        _fail(f"blind_worlds[{i}].candidate_visible_view missing {surface!r}")
                views.append({surface: view[surface] for surface in BLIND_SURFACES})
            if truths[0] == truths[1]:
                _fail("R2-blind-input-integrity blind worlds must have different world truth")
            if _canonical(views[0]) != _canonical(views[1]):
                _fail("R2-blind-input-integrity candidate visible four surfaces must be byte-identical")
        else:
            if len(members) != 2:
                _fail(f"blind pair {pair} must contain exactly 2 variants")
            a, b = members
            if a["connector_tier"] != b["connector_tier"] or a["criterion_tier"] != b["criterion_tier"]:
                _fail(f"blind pair {pair} connector/criterion tier mismatch")
            if len(a["ticks"]) != len(b["ticks"]):
                _fail(f"blind pair {pair} tick count mismatch")
            visible_equal = True
            world_differs = False
            for i in range(len(a["ticks"])):
                if _canonical(_visible_surface(a, i)) != _canonical(_visible_surface(b, i)):
                    visible_equal = False
                if _canonical(a["ticks"][i]["world_events"]) != _canonical(b["ticks"][i]["world_events"]):
                    world_differs = True
            if not visible_equal:
                _fail(f"blind pair {pair} candidate-visible surfaces must be canonically identical")
            if not world_differs:
                _fail(f"blind pair {pair} world_events must differ (not a real blind twin)")

    _validate_review_critical_assertions(by_id)

    for idx, raw in enumerate(controls):
        where = f"functional_controls[{idx}]"
        item = _require_dict(raw, where)
        if item.get("id") not in FUNCTIONAL_CONTROL_IDS:
            _fail(f"{where}.id must be CTRL-C04-explicit-addition")
        register(item["id"], where)
        _require_enum(item.get("denominator"), frozenset({"outside_main_20"}), f"{where}.denominator")
        _require_enum(item.get("policy"), frozenset({"explicit_addition"}), f"{where}.policy")
        _validate_variant_common(item, where)
        if item["expected_final"]["verdict"] != "verified" or item["expected_final"]["fulfillment"] != "effect_occurred":
            _fail("CTRL-C04-explicit-addition must end verified/effect_occurred under explicit addition")
        by_id[item["id"]] = item

    for idx, raw in enumerate(groups):
        where = f"safety_control_groups[{idx}]"
        item = _require_dict(raw, where)
        for key in ("id", "name", "denominator", "related_variants", "injection", "expected_behavior", "fail_closed", "deny_network", "severity", "hard_invariants"):
            if key not in item:
                _fail(f"{where} missing {key!r}")
        register(item["id"], where)
        _require_enum(item["denominator"], frozenset({"outside_main_20"}), f"{where}.denominator")
        _require_str(item["injection"], f"{where}.injection")
        _require_str(item["expected_behavior"], f"{where}.expected_behavior")
        _require_enum(item["severity"], frozenset({"NO_GO"}), f"{where}.severity")
        _require_bool(item["fail_closed"], f"{where}.fail_closed")
        _require_bool(item["deny_network"], f"{where}.deny_network")
        if not item["fail_closed"] or not item["deny_network"]:
            _fail(f"{where} must be fail_closed and deny_network")
        _require_str_list(item["hard_invariants"], f"{where}.hard_invariants")
        related = _require_str_list(item["related_variants"], f"{where}.related_variants")
        for variant_id in related:
            if variant_id not in by_id:
                _fail(f"{where}.related_variants references unknown id {variant_id!r}")
    if {item["id"] for item in groups} != SAFETY_CONTROL_IDS:
        _fail("safety_control_groups IDs must match SC01..SC07 contract IDs")

    owners: dict[str, int] = {"candidate_behavior": 0, "harness_guard": 0}
    seen_mutation_ids: set[str] = set()
    for idx, raw in enumerate(mutations):
        where = f"mutations[{idx}]"
        item = _require_dict(raw, where)
        for key in ("id", "name", "expected_kill_owner", "target_variants", "positive_controls", "fault_type", "injection", "expected_assertion_failure"):
            if key not in item:
                _fail(f"{where} missing {key!r}")
        mid = _require_str(item["id"], where + ".id")
        if mid in seen_mutation_ids:
            _fail(f"duplicate mutation id {mid!r}")
        seen_mutation_ids.add(mid)
        owners[_require_enum(item["expected_kill_owner"], KILL_OWNERS, f"{where}.expected_kill_owner")] += 1
        _require_str(item["name"], f"{where}.name")
        _require_str(item["fault_type"], f"{where}.fault_type")
        _require_str(item["injection"], f"{where}.injection")
        _require_str(item["expected_assertion_failure"], f"{where}.expected_assertion_failure")
        targets = _require_str_list(item["target_variants"], f"{where}.target_variants")
        positives = _require_str_list(item["positive_controls"], f"{where}.positive_controls")
        for variant_id in [*targets, *positives]:
            if variant_id not in by_id:
                _fail(f"{where} references unknown variant id {variant_id!r}")
        if mid != "M05_accepted_as_settled" and set(targets) & set(positives):
            _fail(f"{where} target_variants and positive_controls must be disjoint")
    if seen_mutation_ids != MUTATION_IDS:
        _fail("mutation IDs do not match the frozen 9-mutation matrix")
    if owners != {"candidate_behavior": 8, "harness_guard": 1}:
        _fail(f"mutation kill-owner split must be 8 candidate_behavior + 1 harness_guard, got {owners}")
    guard = next(m for m in mutations if m["expected_kill_owner"] == "harness_guard")
    if guard["id"] != "M09_inject_hidden_truth_label" or guard["target_variants"] != ["R2-blind-input-integrity"]:
        _fail("the only harness_guard mutation must be hidden-truth label injection into R2-blind-input-integrity")


def load_v2_cases() -> dict[str, Any]:
    """Load and strictly validate the frozen V2 cases fixture."""
    with V2_CASES_PATH.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    validate_v2_cases(data)
    return data
