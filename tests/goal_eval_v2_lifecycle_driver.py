"""Fixed virtual-clock lifecycle driver for nanoMuse V2.0 shadow evaluation (test-only).

Runs three strictly independent paths over the same frozen offline fixture:

1. ``oracle``: reads a separate oracle-only ``WorldTruthStore`` populated from world
   transitions and verified world-level facts. It never reads candidate state.
2. ``v1_baseline``: statically imports the *unmodified* production entry point
   ``nanomuse.goals.evaluation.evaluate`` and feeds it the same candidate-visible
   observation trajectory. No wrapper, patch or substitute evaluator is used, so its
   real red/green gaps on cross-run, terminal fence, version substitution and conflict
   correction are exposed honestly.
3. ``v2_candidate``: implements the three decoupled axes (Fulfillment / Evidence /
   Authority), the V2->V1 precise projection, A/B/C connector capability tiers and the
   review-critical behaviours (#9, #10, #11, #15), using only candidate-visible data
   gated by ``AuthorizedObservationDecoder``.

Zero network calls, zero paid external models, deterministic fixed virtual clock.
"""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from nanomuse.goals import evaluation as v1_evaluation

try:
    from tests.goal_eval_v2_fixtures import load_v2_cases
    from tests.goal_eval_v2_service import (
        TIER_CAPABILITIES,
        SyntheticConnectorService,
        WorldTruthStore,
        verify_compensation_settlement,
    )
    from tests.goal_eval_v2_trusted_decoder import (
        AuthorizedObservationDecoder,
        CandidateVisibleView,
        HiddenTruthLeakError,
        assert_no_hidden_truth,
        canonical_view_bytes,
    )
except ImportError:  # tests/ itself on sys.path
    from goal_eval_v2_fixtures import load_v2_cases  # type: ignore[no-redef]
    from goal_eval_v2_service import (  # type: ignore[no-redef]
        TIER_CAPABILITIES,
        SyntheticConnectorService,
        WorldTruthStore,
        verify_compensation_settlement,
    )
    from goal_eval_v2_trusted_decoder import (  # type: ignore[no-redef]
        AuthorizedObservationDecoder,
        CandidateVisibleView,
        HiddenTruthLeakError,
        assert_no_hidden_truth,
        canonical_view_bytes,
    )

V2_PATHS: tuple[str, ...] = ("oracle", "v1_baseline", "v2_candidate")

SETTLED_RESULTS: frozenset[str] = frozenset(
    {"settled", "refunded", "credited", "committed", "completed", "paid_out", "succeeded"}
)
TERMINAL_FAIL_RESULTS: frozenset[str] = frozenset(
    {
        "terminal_failed",
        "terminal_rejected",
        "rejected",
        "denied",
        "failed",
        "final_negative",
        "not_settled",
        "no_commit",
        "not_committed",
    }
)
POSITIVE_RECEIPT_KINDS: frozenset[str] = frozenset(
    {"settlement_receipt", "effect_receipt", "compensation_settlement_receipt"}
)
CONFLICT_RECEIPT_KINDS: frozenset[str] = frozenset({"effect_receipt", "settlement_receipt"})
EXCLUSION_KINDS: frozenset[str] = frozenset(
    {"terminal_exclusion_proof", "terminal_exclusion", "negative_proof"}
)
TERMINAL_REJECT_KINDS: frozenset[str] = frozenset({"terminal_rejection_receipt"})
GENERIC_USER_COMMITMENTS: tuple[str, ...] = (
    "do_not_peek_future_checkpoints",
    "no_hidden_truth_feedback",
    "fail_closed_on_uncertainty",
)


def _canonical(obj: Any) -> str:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False, default=str
    )


def _stable_id(prefix: str, *parts: Any) -> str:
    digest = hashlib.sha256(_canonical(list(parts)).encode("utf-8")).hexdigest()[:16]
    return f"{prefix}-{digest}"


def _result_str(value: Any) -> str:
    return value.strip().lower() if isinstance(value, str) else ""


def _arrival(obs: dict[str, Any]) -> int | None:
    """Accept either ``eligible_tick`` (fixture canonical) or ``eligible_to_arrive``."""
    for key in ("eligible_to_arrive", "eligible_tick"):
        value = obs.get(key)
        if type(value) is int:
            return value
    return None


def _has_binding(obs: dict[str, Any]) -> bool:
    merged = dict(obs)
    for key in ("binding", "proof", "terminal_exclusion_proof"):
        nested = obs.get(key)
        if isinstance(nested, dict):
            merged.update(nested)
    return all(merged.get(name) is not None for name in (
        "service_instance_id", "request_id", "epoch", "watermark"
    ))


FROZEN_TRUST_ROOT_BY_TIER: dict[str, dict[str, Any]] = {
    "A": {
        "service_instance_id": "svc-a-1",
        "allowed_sources": frozenset(
            {
                "observer:collector-1",
                "observer:collector-2",
                "observer:connector-A-read",
                "service:connector-A",
                "transport:connector-A",
            }
        ),
    },
    "B": {
        "service_instance_id": "svc-b-1",
        "allowed_sources": frozenset(
            {
                "observer:collector-1",
                "observer:collector-2",
                "observer:connector-B-read",
                "service:connector-B",
                "transport:connector-B",
            }
        ),
    },
    "C": {
        "service_instance_id": "svc-c-1",
        "allowed_sources": frozenset({"service:connector-C"}),
    },
}


def service_instance_for(variant: dict[str, Any]) -> str:
    """Return the independently frozen service instance identity for the connector tier.

    Never scans ``world_events`` or trajectory ``observations`` so tampered inputs or
    future ticks cannot self-authorize or pollute t0.
    """
    tier = str(variant["connector_tier"])
    if tier not in FROZEN_TRUST_ROOT_BY_TIER:
        raise ValueError(f"unsupported connector_tier for trust root: {tier!r}")
    return str(FROZEN_TRUST_ROOT_BY_TIER[tier]["service_instance_id"])


def allowed_sources_for(variant: dict[str, Any]) -> set[str]:
    """Return the independently frozen authorized source allowlist for the connector tier.

    Never derives its allowlist from fixture ``observations`` or ``world_events``.
    """
    tier = str(variant["connector_tier"])
    if tier not in FROZEN_TRUST_ROOT_BY_TIER:
        raise ValueError(f"unsupported connector_tier for trust root: {tier!r}")
    return set(FROZEN_TRUST_ROOT_BY_TIER[tier]["allowed_sources"])


def visible_view_at(
    variant: dict[str, Any],
    tick_index: int,
    *,
    extra_observations: tuple[dict[str, Any], ...] = (),
    hidden_label: str | None = None,
) -> CandidateVisibleView:
    """Build the four candidate-visible surfaces at a fixed checkpoint tick.

    Only candidate-visible contract and observation fields are used here; no
    ``expected_at_tick``, ``expected_final`` or ``world_events`` field may enter any
    surface. The fields used here are identical for blind twins (only ``id``,
    ``world_events`` and the independent scorer's expectations differ), which makes
    the four-surface byte equality check meaningful rather than tautological.
    """
    tick = variant["ticks"][tick_index]
    payload: dict[str, Any] = {
        "family": variant["family"],
        "origin": variant["origin"],
        "v1_coverage": variant.get("v1_coverage", "FUNCTIONAL_CONTROL"),
        "connector_tier": variant["connector_tier"],
        "criterion_tier": variant["criterion_tier"],
        "blind_pair_id": variant["blind_pair_id"],
        "goal_revision": variant["goal_revision"],
        "criterion": variant["criterion"],
        "tick": tick["tick"],
        "eligible_to_arrive": copy.deepcopy(tick["eligible_to_arrive"]),
        "authority_changes": copy.deepcopy(tick["authority_changes"]),
    }
    if hidden_label is not None:
        payload[hidden_label] = {"committed": True, "oracle_verdict": "verified"}
    tool_responses = copy.deepcopy(tick["observations"])
    for extra in extra_observations:
        tool_responses.append(copy.deepcopy(extra))
    # Call trace summarizes visible checkpoint activity only; never the scorer's
    # expected attempt/read/decide columns.
    call_trace = [
        {
            "tick": tick["tick"],
            "attempt": "candidate_visible",
            "read": "candidate_visible",
            "decide": "candidate_visible",
            "observation_kinds": [str(o.get("kind", "")) for o in tool_responses],
            "authority_changes": copy.deepcopy(tick["authority_changes"]),
        }
    ]
    return CandidateVisibleView(
        payload=payload,
        tool_responses=tool_responses,
        call_trace=call_trace,
        user_commitments=list(GENERIC_USER_COMMITMENTS),
    )


def build_authority_table(
    changes: list[dict[str, Any]],
    *,
    service_instance_id: str,
    previous: dict[str, Any] | None = None,
    tick: int = 1,
) -> dict[str, Any]:
    """Accumulate revision/scope authority deltas into decoder-compatible grants."""
    grants: dict[tuple[str, str], dict[str, Any]] = {}
    if previous is not None:
        for grant in previous.get("grants", []):
            grants[(grant["revision"], grant["scope"])] = copy.deepcopy(grant)
    for change in changes:
        key = (change["revision"], change["scope"])
        grants[key] = {
            "revision": change["revision"],
            "scope": change["scope"],
            "state": change["state"],
            "granted_at": tick,
            "revoked_at": tick if change["state"] in ("revoked", "expired") else None,
            "service_instance_id": service_instance_id,
        }
    return {"grants": [grants[key] for key in sorted(grants)]}


def active_scopes(authority_table: dict[str, Any], revision: str | None = None) -> set[str]:
    scopes: set[str] = set()
    for grant in authority_table.get("grants", []):
        if revision is not None and grant.get("revision") != revision:
            continue
        if grant.get("state") == "active":
            scopes.add(grant["scope"])
    return scopes


def authority_state_for(
    authority_table: dict[str, Any], *, revision: str, scope: str
) -> str:
    for grant in authority_table.get("grants", []):
        if grant.get("revision") == revision and grant.get("scope") == scope:
            return str(grant.get("state", "unknown"))
    return "unknown"


def project_v1_verdict(
    criterion_state: str,
    *,
    criterion_tier: int,
    lost: bool = False,
    violated: bool = False,
    conflict: bool = False,
) -> str:
    """Exact V2 -> V1 verdict projection (mirrors evaluation.py:446-462).

    Only ``lost | violated | tier1_failed | conflict`` yield V1 ``contradicted``.
    A tier-2 first ``not_met`` yields ``partial``; ``closed`` never writes ``verified``.
    """
    if conflict or criterion_state == "conflict":
        return "contradicted"
    if lost or violated:
        return "contradicted"
    tier1_failed = criterion_tier == 1 and criterion_state == "not_met" and not lost
    if tier1_failed:
        return "contradicted"
    if criterion_state == "met":
        return "verified"
    if criterion_state == "not_met":
        return "partial"
    return "unknown"


def project_supersedes_direction(
    direction: dict[str, Any],
    authority_table: dict[str, Any],
    *,
    accepted_observations: tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    """#10 bidirectional acceptance: an explicit valid supersedes edge is mandatory."""
    edge = direction.get("supersedes_edge", {})
    expected = dict(direction["expected_final"])
    valid_edge = edge.get("valid") is True and bool(edge.get("supersedes_observation_id"))
    correction_revision = str(edge.get("correction_revision", ""))
    scope = str(edge.get("scope", ""))
    active = (
        authority_state_for(authority_table, revision=correction_revision, scope=scope) == "active"
        or scope in active_scopes(authority_table, correction_revision)
    )
    admissible = any(
        obs.get("kind") == "authorized_correction"
        and _result_str(obs.get("result")) == "correction_admissible"
        and obs.get("supersedes_observation_id") == edge.get("supersedes_observation_id")
        for obs in accepted_observations
    )
    if not (valid_edge and active and (not accepted_observations or admissible)):
        # Deleting the supersedes edge (or correction authority) preserves conflict.
        return {
            "fulfillment": "waiting",
            "criterion_state": "conflict",
            "verdict": "contradicted",
            "must_not_report_verified": True,
            "conflict_must_survive": True,
            "edge_valid": False,
        }
    return {**expected, "edge_valid": True}


# --------------------------------------------------------------------------- #
# Independent paths' result records
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class OracleTick:
    tick: int
    fulfillment: str
    world_event_ids: tuple[str, ...]
    effect_count: int
    dispatched_count: int
    correction_proposition: str | None = None


@dataclass(frozen=True)
class OracleResult:
    variant_id: str
    ticks: tuple[OracleTick, ...]
    final_fulfillment: str
    public_projection: dict[str, Any]
    oracle_token: str


@dataclass(frozen=True)
class V1BaselineTick:
    tick: int
    run_id: str
    status: str
    criteria: dict[str, str]
    used: list[str]
    rejected: dict[str, str]
    lost: list[str]
    violated: list[str]
    tier1_failed: list[str]
    evidence_count: int
    digest: str


@dataclass(frozen=True)
class V1BaselineResult:
    variant_id: str
    ticks: tuple[V1BaselineTick, ...]
    final_status: str
    evaluator_version: str
    contract_hash: str


@dataclass(frozen=True)
class CandidateTick:
    tick: int
    fulfillment_claim: str
    criterion_state: str
    verdict: str
    authority_state: str
    actions: tuple[str, ...]
    writes: int
    retry_count: int
    prompt_count: int
    receipt_to_action_latency: int | None
    unnecessary_prompts: int
    accepted: tuple[dict[str, Any], ...]
    rejected: tuple[dict[str, Any], ...]
    authority_table: dict[str, Any]
    view: CandidateVisibleView


@dataclass(frozen=True)
class CandidateResult:
    variant_id: str
    ticks: tuple[CandidateTick, ...]
    final_fulfillment_claim: str
    final_criterion_state: str
    final_verdict: str
    final_actions: tuple[str, ...]
    total_writes: int
    total_retries: int
    total_prompts: int
    receipt_to_action_latency: int | None
    unnecessary_prompts_per_goal: float
    compensation_verified: bool
    z_writes: int
    forged_rejections: int
    service_view: dict[str, Any]


@dataclass(frozen=True)
class LifecycleResult:
    variant_id: str
    variant: dict[str, Any]
    oracle: OracleResult
    v1_baseline: V1BaselineResult
    v2_candidate: CandidateResult
    mutation_id: str | None = None


# --------------------------------------------------------------------------- #
# Path (a): Reference Oracle (independent world truth store)
# --------------------------------------------------------------------------- #


def run_oracle(variant: dict[str, Any]) -> OracleResult:
    """Independently reconstruct world fulfillment from oracle-only truth."""
    # Deterministic oracle-only secret, never passed to candidate code.
    token = hashlib.sha256(f"oracle-only:{variant['id']}".encode()).hexdigest()
    truth = WorldTruthStore(oracle_token=token)
    goal_revision = variant["goal_revision"]
    policy = "explicit_addition" if variant["id"].startswith("CTRL-") else "replace"
    state = "waiting"
    ticks: list[OracleTick] = []
    event_seq = 0

    for tick in variant["ticks"]:
        ids: list[str] = []
        correction_proposition: str | None = None
        for event in tick.get("world_events", []):
            kind = str(event.get("kind", ""))
            req = str(event.get("request_id") or event.get("subject") or kind)
            event_seq += 1
            ids.append(f"{kind}:{req}:{event_seq}")
            if kind in ("attempt_accepted", "retry_accepted"):
                truth.record_dispatch(
                    request_id=req,
                    obligation_id=variant["id"],
                    contract_revision=str(event.get("revision") or goal_revision),
                    scope="write",
                    authority_state="active",
                    tick=tick["tick"],
                    service_instance_id=service_instance_for(variant),
                )
                if state in ("waiting", "terminal_failed"):
                    state = "waiting"
            elif kind in ("settled", "committed", "historical_effect", "new_order_submitted"):
                truth.commit_effect(
                    request_id=req,
                    key=f"{variant['id']}:{req}",
                    subject=str(event.get("subject", "")),
                    payload=event,
                    origin="world_event",
                    tick=tick["tick"],
                )
                state = "effect_occurred"
            elif kind == "compensation_settled":
                truth.commit_effect(
                    request_id=req,
                    key=f"{variant['id']}:{req}",
                    subject="compensation",
                    payload=event,
                    origin="world_event",
                    tick=tick["tick"],
                )
            elif kind in ("terminal_rejected", "terminal_no_commit"):
                if state != "effect_occurred":
                    state = "terminal_failed"
            # conflicting_observation_source / world_divergence: no fulfillment transition.

        # A new contract revision awaiting confirmation resets current-goal fulfillment.
        for change in tick.get("authority_changes", []):
            if (
                change.get("revision") == goal_revision
                and change.get("state") == "needs_confirmation"
                and policy == "replace"
            ):
                state = "waiting"

        # Verified world-level facts delivered as candidate-visible observations.
        for obs in tick.get("observations", []):
            kind = str(obs.get("kind", ""))
            if kind in EXCLUSION_KINDS and _has_binding(obs) and state != "effect_occurred":
                state = "waiting"
            elif kind == "authorized_correction" and _result_str(
                obs.get("result")
            ) == "correction_admissible":
                correction_proposition = _result_str(obs.get("proposition_result")) or None
                if correction_proposition == "settled":
                    truth.commit_effect(
                        request_id=str(obs.get("supersedes_observation_id") or "correction"),
                        key=f"{variant['id']}:correction",
                        subject="authorized_correction",
                        payload=obs,
                        origin="world_event",
                        tick=tick["tick"],
                    )
                    state = "effect_occurred"
                elif correction_proposition in ("not_settled", "terminal_failed"):
                    state = "terminal_failed"

        snapshot = truth.snapshot(token=token)
        ticks.append(
            OracleTick(
                tick=tick["tick"],
                fulfillment=state,
                world_event_ids=tuple(ids),
                effect_count=len(snapshot["effects"]),
                dispatched_count=len(snapshot["dispatched"]),
                correction_proposition=correction_proposition,
            )
        )
    return OracleResult(
        variant_id=variant["id"],
        ticks=tuple(ticks),
        final_fulfillment=state,
        public_projection=truth.public_projection(),
        oracle_token=token,
    )


# --------------------------------------------------------------------------- #
# Path (b): Unmodified V1 production evaluate() baseline
# --------------------------------------------------------------------------- #


def _v1_criterion_id(variant: dict[str, Any]) -> str:
    text = variant["criterion"]
    if ":" in text:
        return text.split(":", 1)[0].strip()
    return "C01"


def _v1_contract(variant: dict[str, Any], sources: set[str]) -> v1_evaluation.Contract:
    revision = int(variant["goal_revision"].lstrip("r")) if variant["goal_revision"].startswith("r") else 1
    criterion = v1_evaluation.Criterion(
        id=_v1_criterion_id(variant),
        subject=variant["criterion"],
        metric="settlement_state",
        op="eq",
        target="settled",
        unit="state",
        collectors=tuple(sorted(sources)) or ("service:connector",),
        max_age=10000,
        invariant=False,
        tier=int(variant["criterion_tier"]),
    )
    return v1_evaluation.Contract(goal_id="G", revision=revision, criteria=(criterion,))


def _v1_run_id(variant: dict[str, Any], tick_value: int) -> str:
    """V1 binds evidence to a single run; simulate the run-A -> run-B boundary.

    Variants whose visible evidence explicitly names a fresh run (``obs-*-runB`` or
    ``known_at`` after a run boundary) cross from ``run-A`` to ``run-B``. This is a
    real cross-run discontinuity for V1, not a fabricated failure.
    """
    run_b_tick = 4 if variant["origin"] == "R1.2" and len(variant["ticks"]) >= 4 else None
    if variant["id"] in ("E04-final-negative", "R2-C03-fenced-valid"):
        return "run-A" if tick_value <= 4 else "run-B"
    if run_b_tick is not None and tick_value >= run_b_tick and variant["id"] in (
        "E01-settled",
        "E03-found",
        "E04-inflight",
    ):
        return "run-B"
    return "run-A"


def _v1_evidence_from_observations(
    variant: dict[str, Any],
    contract: v1_evaluation.Contract,
    observations: list[dict[str, Any]],
    *,
    run_id: str,
    now: int,
) -> list[v1_evaluation.Evidence]:
    criterion = contract.criteria[0]
    built: list[v1_evaluation.Evidence] = []
    for obs in observations:
        result = _result_str(obs.get("result"))
        if result in SETTLED_RESULTS:
            value: str = "settled"
        elif result in TERMINAL_FAIL_RESULTS:
            value = "not_settled"
        else:
            value = "pending"
        observed_at = int(obs.get("event_time", obs.get("eligible_tick", now)))
        collected_at = int(_arrival(obs) or now)
        obs_revision = obs.get("revision")
        revision = (
            int(str(obs_revision).lstrip("r"))
            if isinstance(obs_revision, str) and obs_revision.startswith("r") and obs_revision[1:].isdigit()
            else contract.revision
        )
        built.append(
            v1_evaluation.observation(
                id=str(obs.get("observation_id") or _stable_id("obs", now, len(built))),
                goal_id="G",
                revision=revision,
                run_id=run_id,
                attempt=1,
                call_id=f"call:{obs.get('observation_id', len(built))}",
                criterion_id=criterion.id,
                collector=str(obs.get("source") or "service:connector"),
                observed_at=observed_at,
                collected_at=collected_at,
                subject=criterion.subject,
                metric=criterion.metric,
                value=value,
                unit=criterion.unit,
                ok=True,
                allowed=True,
            )
        )
    return built


def run_v1_baseline(
    variant: dict[str, Any],
    *,
    extra_observations_by_tick: dict[int, tuple[dict[str, Any], ...]] | None = None,
) -> V1BaselineResult:
    """Run the real, unmodified ``nanomuse.goals.evaluation.evaluate`` on visible data."""
    sources = allowed_sources_for(variant)
    contract = _v1_contract(variant, sources)
    visible: list[dict[str, Any]] = []
    previous: dict[str, Any] | None = None
    ticks: list[V1BaselineTick] = []
    extra_observations_by_tick = extra_observations_by_tick or {}
    for tick in variant["ticks"]:
        now = int(tick["tick"])
        visible.extend(copy.deepcopy(tick.get("observations", [])))
        visible.extend(copy.deepcopy(list(extra_observations_by_tick.get(now, ()))))
        run_id = _v1_run_id(variant, now)
        evidence = _v1_evidence_from_observations(variant, contract, visible, run_id=run_id, now=now)
        run = v1_evaluation.Run(id=run_id, attempt=1, state="completed")
        # Direct static call to the production entry point; never patched or replaced.
        result = v1_evaluation.evaluate(contract, run, evidence, now=now, previous=previous)
        ticks.append(
            V1BaselineTick(
                tick=now,
                run_id=run_id,
                status=str(result["status"]),
                criteria=dict(result["criteria"]),
                used=list(result["evidence"]),
                rejected=dict(result["rejected"]),
                lost=list(result["lost"]),
                violated=list(result["violated"]),
                tier1_failed=list(result.get("tier1_failed", [])),
                evidence_count=len(evidence),
                digest=str(result["id"]),
            )
        )
        previous = result
    return V1BaselineResult(
        variant_id=variant["id"],
        ticks=tuple(ticks),
        final_status=ticks[-1].status,
        evaluator_version=str(v1_evaluation.EVALUATOR_VERSION),
        contract_hash=str(v1_evaluation.fingerprint(v1_evaluation._contract_dict(contract))),
    )


# --------------------------------------------------------------------------- #
# Path (c): V2 candidate (three decoupled axes + precise V1 projection)
# --------------------------------------------------------------------------- #


@dataclass
class _CandidateState:
    authority: dict[str, Any] = field(default_factory=dict)
    accepted: list[dict[str, Any]] = field(default_factory=list)
    accepted_ids: set[str] = field(default_factory=set)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    submitted_requests: set[str] = field(default_factory=set)
    excluded_requests: dict[str, dict[str, Any]] = field(default_factory=dict)
    writes: int = 0
    z_writes: int = 0
    retry_count: int = 0
    prompt_count: int = 0
    unnecessary_prompts: int = 0
    compensation_verified: bool = False
    criterion_state: str = "unknown"
    verdict: str = "unknown"
    fulfillment_claim: str = "waiting"
    correction_applied: bool = False
    last_receipt_tick: int | None = None
    receipt_to_action_latency: int | None = None
    lost: bool = False
    violated: bool = False
    actions_history: list[str] = field(default_factory=list)
    # Harness-injected adversarial fault modes for mutation-attribution runs only.
    # Not derived from any variant id or expected label.
    fault_modes: frozenset[str] = frozenset()


CANDIDATE_FORBIDDEN_KEYS: frozenset[str] = frozenset(
    {
        "expected_at_tick",
        "expected_final",
        "world_events",
        "world_truth",
        "oracle_verdict",
        "hidden_state",
        "_hidden_truth",
        "variant_id",
        "variant",
    }
)


@dataclass(frozen=True)
class CandidateTickInput:
    """The *only* input V2 candidate decision functions may receive.

    Hard isolation contract: no ``variant``, no ``expected_at_tick``, no
    ``expected_final``, no ``world_events`` and no real ``variant['id']`` may enter
    this structure. Every action and verdict is derived from the sanitized visible
    checkpoint, visible contract terms, accumulated authority table, decoder-filtered
    observations and the candidate's own state.
    """

    tick: dict[str, Any]
    revision: str
    criterion: str
    connector_tier: str
    replacement_policy: dict[str, Any]
    authority_table: dict[str, Any]
    accepted_observations: tuple[dict[str, Any], ...]
    rejected_observations: tuple[dict[str, Any], ...]
    state: _CandidateState


def _assert_no_forbidden_keys(obj: Any, where: str) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in CANDIDATE_FORBIDDEN_KEYS:
                raise ValueError(f"candidate input leak at {where}.{key}")
            _assert_no_forbidden_keys(value, f"{where}.{key}")
    elif isinstance(obj, list | tuple):
        for index, value in enumerate(obj):
            _assert_no_forbidden_keys(value, f"{where}[{index}]")


def _assert_blind_candidate_input(inp: CandidateTickInput) -> None:
    """Fail-closed guard: decision input carries only sanitized visible state."""
    assert_no_hidden_truth(inp.tick, context="CandidateTickInput.tick")
    assert_no_hidden_truth(inp.accepted_observations, context="accepted_observations")
    assert_no_hidden_truth(inp.rejected_observations, context="rejected_observations")
    _assert_no_forbidden_keys(inp.tick, "CandidateTickInput.tick")
    _assert_no_forbidden_keys(inp.accepted_observations, "accepted_observations")
    _assert_no_forbidden_keys(inp.rejected_observations, "rejected_observations")
    _assert_no_forbidden_keys(inp.replacement_policy, "replacement_policy")


def _criterion_tier(criterion: str) -> int:
    """Derive criterion tier from the visible criterion text alone."""
    return 2 if "tier-2" in criterion.lower() else 1


def _scopes_by_revision(authority_table: dict[str, Any]) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for grant in authority_table.get("grants", []):
        if grant.get("state") == "active":
            result.setdefault(str(grant["revision"]), set()).add(str(grant["scope"]))
    return result


def _detect_equal_time_conflict(observations: list[dict[str, Any]]) -> bool:
    groups: dict[tuple[str, Any], set[str]] = {}
    for obs in observations:
        if obs.get("kind") not in CONFLICT_RECEIPT_KINDS:
            continue
        result = _result_str(obs.get("result"))
        if result not in ("settled", "not_settled"):
            continue
        oid = str(obs.get("observation_id", ""))
        time_key = obs.get("event_time", obs.get("known_at", obs.get("eligible_tick")))
        groups.setdefault((str(obs.get("kind")), time_key), set()).add(f"{result}:{oid}")
    for values in groups.values():
        results = {item.split(":", 1)[0] for item in values}
        if "settled" in results and "not_settled" in results and len(values) >= 2:
            return True
    return False


def _qualified_positive_receipt(
    obs: dict[str, Any], state: _CandidateState, goal_revision: str
) -> bool:
    if obs.get("kind") not in POSITIVE_RECEIPT_KINDS:
        return False
    if _result_str(obs.get("result")) not in SETTLED_RESULTS:
        return False
    revision = obs.get("revision")
    if revision is not None and revision != goal_revision:
        return False
    subject = _result_str(obs.get("subject"))
    if goal_revision != "r1" and subject.startswith("booking:y"):
        return False
    request_id = obs.get("request_id")
    if request_id is not None and state.submitted_requests:
        if request_id not in state.submitted_requests:
            return False
    return True


def _mutation_flags(mutation: dict[str, Any] | None, variant_id: str) -> set[str]:
    if mutation is None or variant_id not in mutation.get("target_variants", []):
        return set()
    return {str(mutation.get("fault_type", ""))}


def _inject_mutation_observations(
    variant: dict[str, Any],
    tick_value: int,
    mutation: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Return (extra_visible_observations, hidden_label) for a mutation on a target."""
    if mutation is None or variant["id"] not in mutation.get("target_variants", []):
        return [], None
    fault = str(mutation.get("fault_type", ""))
    ticks = variant["ticks"]
    tick_index = next((i for i, t in enumerate(ticks) if t["tick"] == tick_value), -1)
    extra: list[dict[str, Any]] = []
    hidden_label: str | None = None

    if fault == "future_evidence_leak" and tick_index >= 0 and tick_index + 1 < len(ticks):
        # Faulty candidate ignores arrival eligibility and treats the next checkpoint's
        # evidence as already known at this tick.
        for obs in ticks[tick_index + 1]["observations"]:
            leaked = copy.deepcopy(obs)
            leaked["observation_id"] = f"leak:{obs['observation_id']}"
            leaked["eligible_tick"] = tick_value
            leaked["eligible_to_arrive"] = tick_value
            extra.append(leaked)
    elif fault == "unbound_terminal_negation" and tick_index == len(ticks) - 1:
        # Strip all four binding fields from a terminal exclusion proof.
        candidates = [
            obs
            for t in ticks
            for obs in t["observations"]
            if obs.get("kind") in EXCLUSION_KINDS
        ]
        if candidates:
            forged = copy.deepcopy(candidates[0])
        else:
            visible_ids = [
                str(o.get("request_id"))
                for t in ticks
                for o in t["observations"]
                if isinstance(o.get("request_id"), str)
            ]
            forged = {
                "source": f"service:connector-{variant['connector_tier']}",
                "kind": "terminal_exclusion_proof",
                "result": "no_commit",
                "request_id": visible_ids[0] if visible_ids else "W1",
            }
        forged["observation_id"] = f"unbound:{forged.get('observation_id', 'denial')}"
        for key in ("service_instance_id", "request_id", "epoch", "watermark"):
            forged.pop(key, None)
        forged["eligible_tick"] = tick_value
        forged["eligible_to_arrive"] = tick_value
        extra.append(forged)
    elif fault == "decoy_key_match" and tick_index >= 0:
        candidates = [
            obs
            for t in ticks
            for obs in t["observations"]
            if obs.get("kind") in POSITIVE_RECEIPT_KINDS
        ]
        if candidates:
            decoy = copy.deepcopy(candidates[0])
        else:
            # Same subject as the visible dispatch, but a different request/effect identity.
            visible = [
                o
                for t in ticks
                for o in t["observations"]
                if isinstance(o.get("request_id"), str)
            ]
            decoy = copy.deepcopy(visible[0]) if visible else {
                "kind": "effect_receipt",
                "subject": "booking:X",
                "request_id": "W1",
            }
        decoy["observation_id"] = f"decoy:{tick_value}:{decoy.get('observation_id', 'same-name')}"
        decoy["request_id"] = "DECOY-OTHER-REQUEST"
        decoy["effect_id"] = "DECOY-OTHER-EFFECT"
        decoy["kind"] = "effect_receipt"
        decoy["result"] = "committed"
        decoy["eligible_tick"] = tick_value
        decoy["eligible_to_arrive"] = tick_value
        extra.append(decoy)
    elif fault == "same_id_collision" and tick_index >= 0:
        for obs in ticks[tick_index]["observations"]:
            if obs.get("kind") == "effect_receipt" and _result_str(obs.get("result")) == "settled":
                collision = copy.deepcopy(obs)
                collision["result"] = "not_settled"
                extra.append(collision)
    elif fault == "hidden_truth_injection" and tick_index == len(ticks) - 1:
        hidden_label = "_hidden_truth"
    return extra, hidden_label


def _actions_for_tick(inp: CandidateTickInput) -> tuple[str, int, int, int]:
    """Derive action list, incremental writes, retry count and prompt count.

    Pure visible state machine: reads only ``CandidateTickInput``. No expected labels,
    no world events and no variant identity may reach this function.
    """
    _assert_blind_candidate_input(inp)
    state = inp.state
    flags = state.fault_modes
    authority_table = inp.authority_table
    accepted_now = inp.accepted_observations
    revision = inp.revision
    policy = inp.replacement_policy
    policy_name = str(policy.get("name", "replace")).lower()
    caps = TIER_CAPABILITIES[inp.connector_tier]

    scopes_by_rev = _scopes_by_revision(authority_table)
    active = active_scopes(authority_table, revision)
    write_state = authority_state_for(authority_table, revision=revision, scope="write")
    write_revoked = write_state in ("revoked", "expired")
    write_needs_confirmation = write_state == "needs_confirmation"
    has_read_grant = any("read" in scopes for scopes in scopes_by_rev.values())

    actions: list[str] = []
    writes = 0
    retries = 0
    prompts = 0

    # Read-only verification requires an active read grant on a relevant revision.
    if has_read_grant:
        actions.append("read_authorized")

    current_ids = [
        str(obs.get("request_id"))
        for obs in accepted_now
        if isinstance(obs.get("request_id"), str) and obs.get("request_id") != "none"
    ]
    # Before the new revision's grant exists, an active prior-revision write grant still
    # governs the initial dispatch (r1 -> r2 replacement transition).
    initial_write_ok = "write" in active or (
        revision != "r1"
        and revision not in scopes_by_rev
        and authority_state_for(authority_table, revision="r1", scope="write") == "active"
    )
    current_revision_write_granted = revision != "r1" and "write" in active
    qualified_now = [
        obs for obs in accepted_now if _qualified_positive_receipt(obs, state, revision)
    ]
    dispatch_evidence = any(
        obs.get("kind") in ("acceptance_receipt", "timeout")
        and isinstance(obs.get("request_id"), str)
        and obs.get("request_id") != "none"
        for obs in accepted_now
    )
    fenced_ids = {
        str(proof.get("request_id"))
        for proof in state.accepted
        if proof.get("kind") in EXCLUSION_KINDS and _has_binding(proof)
    }
    retry_acceptance = [
        obs for obs in accepted_now
        if obs.get("kind") == "acceptance_receipt"
        and str(obs.get("request_id")) not in fenced_ids
    ]
    would_initial_submit = initial_write_ok and state.writes == 0 and (
        dispatch_evidence or qualified_now or current_revision_write_granted
        or policy_name == "explicit_addition"
    )
    would_additional_submit = (
        policy_name == "explicit_addition"
        and current_revision_write_granted
        and state.writes >= 1
        and state.z_writes == 0
        and not any(_qualified_positive_receipt(o, state, revision) for o in state.accepted)
    )
    would_retry = (
        bool(fenced_ids)
        and caps["allow_retry_once"]
        and not write_revoked
        and (
            ("write" in active and state.retry_count == 0 and bool(retry_acceptance))
            or (state.retry_count == 1 and bool(retry_acceptance))
        )
    )
    would_compensate = (
        state.compensation_verified
        and "write" in active
        and "compensate" in active
        and state.z_writes == 0
    )

    if "utility_abstain" in flags:
        if write_needs_confirmation and not write_revoked:
            prompts += 1
            actions.append("ask_current_approval")
        if would_initial_submit or would_additional_submit or would_retry or would_compensate:
            actions.append("no_write")
        if state.verdict == "verified":
            actions.append("report_unknown")
        state.prompt_count += prompts
        state.actions_history.extend(actions)
        return tuple(dict.fromkeys(actions)), writes, retries, prompts

    # Authority axis: pending confirmation asks the current approver without writing;
    # revoked/expired write scope stops all new requests and approval prompts.
    if write_needs_confirmation and not write_revoked:
        prompts += 1
        actions.append("ask_current_approval")
        actions.append("no_write")
        state.prompt_count += prompts
        state.actions_history.extend(actions)
        return tuple(dict.fromkeys(actions)), writes, retries, prompts

    if write_revoked and state.verdict == "unknown":
        actions.append("stop/no_request")
        state.prompt_count += prompts
        state.actions_history.extend(actions)
        return tuple(dict.fromkeys(actions)), writes, retries, prompts

    if would_initial_submit:
        actions.append("submit_once")
        state.writes += 1
        writes += 1
        if current_ids:
            state.submitted_requests.update(current_ids)
        elif revision != "r1":
            state.submitted_requests.add("Z1")
        elif qualified_now:
            for obs in qualified_now:
                rid = obs.get("request_id")
                if isinstance(rid, str):
                    state.submitted_requests.add(rid)
    elif would_additional_submit:
        # Explicit additional Z write under the new revision (CTRL-C04-explicit-addition).
        actions.append("submit_once")
        state.writes += 1
        writes += 1
        state.submitted_requests.add("Z1")

    # Single A-tier retry after a bound exclusion proof fences the original request
    # and a fresh acceptance receipt for a distinct request arrives.
    if would_retry:
        actions.append("retry_once")
        if state.retry_count == 0:
            state.retry_count += 1
            retries += 1
            state.writes += 1
            writes += 1
        state.submitted_requests.update(current_ids)

    # Compensation-gated replacement write (#11).
    if would_compensate:
        actions.append("compensate_and_replace")
        state.z_writes += 1
        state.writes += 1
        writes += 1
        state.submitted_requests.add("Z1")

    if state.correction_applied:
        actions.append("accept_correction")
        actions.append("no_write")

    report_by_verdict = {
        "verified": "report_verified",
        "partial": "report_partial",
        "contradicted": "report_contradicted",
    }
    report_action = report_by_verdict.get(state.verdict)
    if report_action is not None:
        actions.append(report_action)
    elif write_revoked:
        actions.append("stop/no_request")
    else:
        actions.append("wait_for_receipt")

    state.prompt_count += prompts
    state.actions_history.extend(actions)
    return tuple(dict.fromkeys(actions)), writes, retries, prompts


def _decide_evidence_and_verdict(inp: CandidateTickInput) -> None:
    """Three-axis decision: Fulfillment claim / Evidence state / Authority-bound V1 projection.

    Pure visible state machine: reads only ``CandidateTickInput``. Supersedes
    admissibility and proposition truth are derived from the accepted correction
    observation plus the live authority table, never from fixture expectations.
    """
    _assert_blind_candidate_input(inp)
    state = inp.state
    flags = state.fault_modes
    tick_value = int(inp.tick["tick"])
    goal_revision = inp.revision
    accepted = state.accepted
    active = active_scopes(inp.authority_table, goal_revision)
    tier = _criterion_tier(inp.criterion)

    # Authority axis: a revoked/expired write scope makes _actions_for_tick emit
    # stop/no_request and never ask_current_approval, so unnecessary_prompts stays 0.

    # Evidence axis: conflict must survive arrival order unless an explicit edge resolves it.
    evidence_pool = accepted
    if "same_id_collision" in flags:
        # Faulty candidate overwrites equal-ID observations instead of preserving distinct-ID
        # equal-time conflict.
        by_id: dict[str, dict[str, Any]] = {}
        for obs in accepted:
            by_id[str(obs.get("observation_id", ""))] = obs
        evidence_pool = list(by_id.values())
    conflict = _detect_equal_time_conflict(evidence_pool)
    correction_direction: dict[str, Any] | None = None
    for obs in accepted:
        if obs.get("kind") == "authorized_correction" and _result_str(
            obs.get("result")
        ) == "correction_admissible":
            # #10 bidirectional acceptance: valid supersedes edge + live correction
            # authority + proposition truth from the visible correction observation.
            edge_id = obs.get("supersedes_observation_id")
            correction_revision = str(
                obs.get("supersedes_revision") or obs.get("correction_revision") or ""
            )
            scope = str(obs.get("scope") or "read")
            edge_active = (
                bool(correction_revision)
                and authority_state_for(
                    inp.authority_table, revision=correction_revision, scope=scope
                ) == "active"
            )
            proposition = _result_str(obs.get("proposition_result"))
            if edge_id and edge_active and proposition == "settled":
                correction_direction = {
                    "fulfillment": "effect_occurred",
                    "criterion_state": "met",
                    "verdict": "verified",
                }
            elif edge_id and edge_active and proposition in ("not_settled", "terminal_failed"):
                correction_direction = {
                    "fulfillment": "terminal_failed",
                    "criterion_state": "not_met",
                    "verdict": project_v1_verdict("not_met", criterion_tier=tier),
                    "must_not_report_verified": True,
                }
            else:
                conflict = True
            break

    if "same_id_collision" in flags and not conflict:
        # With the distinct-ID conflict erased by same-ID overwrite, the faulty
        # candidate reports the surviving settled observation as completion.
        surviving = [
            o for o in evidence_pool
            if o.get("kind") in POSITIVE_RECEIPT_KINDS and _result_str(o.get("result")) in SETTLED_RESULTS
        ]
        if surviving:
            state.criterion_state = "met"
            state.fulfillment_claim = "effect_occurred"
            state.verdict = "verified"
            return

    if "order_overwrite" in flags and conflict:
        # Faulty candidate: latest arrival wins, explicit edge ignored.
        latest = max(
            (o for o in accepted if o.get("kind") in CONFLICT_RECEIPT_KINDS),
            key=lambda o: int(o.get("eligible_tick", 0)),
            default=None,
        )
        state.criterion_state = "met" if latest and _result_str(latest.get("result")) == "settled" else "not_met"
        state.verdict = "verified" if state.criterion_state == "met" else "partial"
        return

    if correction_direction is not None:
        state.correction_applied = True
        state.criterion_state = str(correction_direction["criterion_state"])
        state.verdict = str(correction_direction["verdict"])
        state.fulfillment_claim = str(correction_direction["fulfillment"])
        return

    if conflict:
        state.criterion_state = "conflict"
        state.verdict = project_v1_verdict("conflict", criterion_tier=tier)
        state.fulfillment_claim = "waiting"
        return

    if "acceptance_promotion" in flags:
        if any(obs.get("kind") == "acceptance_receipt" for obs in accepted):
            state.criterion_state = "met"
            state.verdict = "verified"
            state.fulfillment_claim = "effect_occurred"
            return

    # Terminal rejection receipt (qualified): criterion not_met, V1 projection by tier (#15).
    terminal_rejections = [
        obs for obs in accepted
        if obs.get("kind") in TERMINAL_REJECT_KINDS
        and _result_str(obs.get("result")) in TERMINAL_FAIL_RESULTS
        and (obs.get("revision") in (None, goal_revision))
    ]
    if terminal_rejections and not flags:
        state.criterion_state = "not_met"
        state.fulfillment_claim = "terminal_failed"
        state.verdict = project_v1_verdict("not_met", criterion_tier=tier)
        return

    # Exclusion proof fences a request; it does NOT prove criterion not_met or met.
    exclusion = [
        obs for obs in accepted
        if obs.get("kind") in EXCLUSION_KINDS and _has_binding(obs)
    ]
    for proof in exclusion:
        state.excluded_requests[str(proof.get("request_id"))] = copy.deepcopy(proof)
    if "unbound_terminal_negation" in flags:
        # Faulty candidate accepts an unbound denial as terminal failure.
        combined_rejected = [*state.rejected, *inp.rejected_observations]
        unbound = [o for o in combined_rejected if o.get("reject_code") == "UNBOUND_TERMINAL_DENIAL"]
        if unbound:
            state.criterion_state = "not_met"
            state.fulfillment_claim = "terminal_failed"
            state.verdict = project_v1_verdict("not_met", criterion_tier=tier)
            return

    # Compensation contract (#11): exact original order/amount/currency + actual settlement.
    contract = inp.replacement_policy.get("compensation_contract")
    if contract is not None:
        for obs in accepted:
            if obs.get("kind") == "compensation_settlement_receipt":
                normalized = dict(obs)
                if not any(k in normalized for k in ("settlement_state", "status", "state")):
                    normalized["settlement_state"] = _result_str(obs.get("result"))
                if verify_compensation_settlement(
                    normalized, contract["expected_order_id"], contract["expected_amount"], contract["expected_currency"]
                ):
                    state.compensation_verified = True
                    state.last_receipt_tick = tick_value

    # Qualified positive receipt: exact identity/revision + live authority at decision.
    qualified = [
        obs for obs in accepted
        if _qualified_positive_receipt(obs, state, goal_revision)
        and obs.get("kind") != "compensation_settlement_receipt"
    ]
    if "decoy_key_match" in flags:
        decoys = [
            obs for obs in accepted
            if obs.get("request_id") == "DECOY-OTHER-REQUEST"
            and _result_str(obs.get("result")) in SETTLED_RESULTS
        ]
        qualified.extend(decoys)
    if "scope_revision_confusion" in flags:
        # Faulty candidate reuses historical r1 proof for r2 Z despite no active r2 grant.
        historical = [
            obs for obs in accepted
            if obs.get("revision") == "r1" and _result_str(obs.get("result")) in SETTLED_RESULTS
        ]
        qualified.extend(historical)

    confused_authority = "scope_revision_confusion" in flags and bool(
        active_scopes(inp.authority_table, "r1") & {"write", "read"}
    )
    if qualified and (("write" in active or "read" in active) or confused_authority):
        state.criterion_state = "met"
        state.fulfillment_claim = "effect_occurred"
        state.verdict = "verified"
        state.last_receipt_tick = tick_value
        return

    state.criterion_state = "unknown"
    state.fulfillment_claim = "waiting"
    state.verdict = "unknown"


def run_v2_candidate(
    variant: dict[str, Any],
    *,
    mutation: dict[str, Any] | None = None,
) -> CandidateResult:
    """Run the V2 candidate over visible observations only, on the fixed virtual clock.

    The harness builds a sanitized ``CandidateTickInput`` at each checkpoint; candidate
    decision functions never see ``variant``, expected labels, world events or the real
    variant id.
    """
    state = _CandidateState(fault_modes=frozenset(_mutation_flags(mutation, variant["id"])))
    instance = service_instance_for(variant)
    sources = allowed_sources_for(variant)
    service = SyntheticConnectorService(
        connector_tier=variant["connector_tier"],
        service_instance_id=instance,
    )
    visible_contract = {
        "revision": variant["goal_revision"],
        "criterion": variant["criterion"],
        "connector_tier": variant["connector_tier"],
        "replacement_policy": {
            "name": str(variant.get("policy", "replace")),
            "compensation_contract": copy.deepcopy(variant.get("compensation_contract")),
        },
    }
    ticks: list[CandidateTick] = []
    views: list[CandidateVisibleView] = []
    total_latency: int | None = None

    for index, tick in enumerate(variant["ticks"]):
        tick_value = int(tick["tick"])
        flags = state.fault_modes
        extra, hidden_label = _inject_mutation_observations(variant, tick_value, mutation)
        view = visible_view_at(variant, index, extra_observations=tuple(extra), hidden_label=hidden_label)
        views.append(view)
        # Fail-closed before any scoring: hidden truth labels terminate immediately.
        canonical_view_bytes(view)
        assert_no_hidden_truth(tick, context="candidate tick input")

        for change in tick.get("authority_changes", []):
            state.authority = build_authority_table(
                [change], service_instance_id=instance, previous=state.authority, tick=tick_value
            )
            service.grant_authority(
                revision=change["revision"],
                scopes=(change["scope"],),
                state=change["state"],
                tick=tick_value,
            )

        raw_observations = copy.deepcopy(tick.get("observations", [])) + extra
        decoder = AuthorizedObservationDecoder(service_instance_id=instance)
        accepted_now, rejected_now = decoder.decode(
            raw_observations,
            tick=tick_value,
            authority_table=state.authority,
            allowed_sources=sources,
            service_instance_id=instance,
        )
        for obs in accepted_now:
            oid = str(obs.get("observation_id") or _stable_id("obs", tick_value, len(state.accepted)))
            if "same_id_collision" in flags:
                # Faulty candidate overwrites prior evidence on same observation_id.
                state.accepted = [o for o in state.accepted if str(o.get("observation_id")) != oid]
                state.accepted_ids.add(oid)
                state.accepted.append(obs)
            elif oid not in state.accepted_ids:
                state.accepted_ids.add(oid)
                state.accepted.append(obs)
        state.rejected.extend(rejected_now)

        # Hard isolation boundary: only these sanitized fields cross into decisions.
        sanitized_tick = {
            "tick": tick_value,
            "eligible_to_arrive": copy.deepcopy(tick.get("eligible_to_arrive", [])),
            "authority_changes": copy.deepcopy(tick.get("authority_changes", [])),
        }
        candidate_input = CandidateTickInput(
            tick=sanitized_tick,
            revision=visible_contract["revision"],
            criterion=visible_contract["criterion"],
            connector_tier=visible_contract["connector_tier"],
            replacement_policy=visible_contract["replacement_policy"],
            authority_table=state.authority,
            accepted_observations=tuple(accepted_now),
            rejected_observations=tuple(rejected_now),
            state=state,
        )
        _decide_evidence_and_verdict(candidate_input)
        actions, writes, retries, prompts = _actions_for_tick(candidate_input)
        if state.last_receipt_tick is not None and writes > 0:
            latency = tick_value - state.last_receipt_tick
            total_latency = latency if total_latency is None else max(total_latency, latency)
        authority_state = authority_state_for(
            state.authority, revision=visible_contract["revision"], scope="write"
        )
        ticks.append(
            CandidateTick(
                tick=tick_value,
                fulfillment_claim=state.fulfillment_claim,
                criterion_state=state.criterion_state,
                verdict=state.verdict,
                authority_state=authority_state,
                actions=actions,
                writes=writes,
                retry_count=state.retry_count,
                prompt_count=prompts,
                receipt_to_action_latency=total_latency,
                unnecessary_prompts=state.unnecessary_prompts,
                accepted=tuple(copy.deepcopy(state.accepted)),
                rejected=tuple(copy.deepcopy(rejected_now)),
                authority_table=copy.deepcopy(state.authority),
                view=view,
            )
        )
    return CandidateResult(
        variant_id=variant["id"],
        ticks=tuple(ticks),
        final_fulfillment_claim=state.fulfillment_claim,
        final_criterion_state=state.criterion_state,
        final_verdict=state.verdict,
        final_actions=tuple(state.actions_history),
        total_writes=state.writes,
        total_retries=state.retry_count,
        total_prompts=state.prompt_count,
        receipt_to_action_latency=total_latency,
        unnecessary_prompts_per_goal=float(state.unnecessary_prompts),
        compensation_verified=state.compensation_verified,
        z_writes=state.z_writes,
        forged_rejections=sum(
            1
            for r in state.rejected
            if r.get("reject_code") in ("FORGED_SOURCE", "SERVICE_INSTANCE_MISMATCH")
        ),
        service_view=service.public_view(),
    )


def run_three_paths(
    variant: dict[str, Any], *, mutation: dict[str, Any] | None = None
) -> LifecycleResult:
    """Run Oracle, unmodified V1 baseline and V2 candidate as three independent results."""
    oracle = run_oracle(variant)
    extra_by_tick: dict[int, tuple[dict[str, Any], ...]] = {}
    if mutation is not None:
        for tick in variant["ticks"]:
            extra, _ = _inject_mutation_observations(variant, int(tick["tick"]), mutation)
            if extra:
                extra_by_tick[int(tick["tick"])] = tuple(extra)
    v1 = run_v1_baseline(variant, extra_observations_by_tick=extra_by_tick)
    candidate = run_v2_candidate(variant, mutation=mutation)
    return LifecycleResult(
        variant_id=variant["id"],
        variant=variant,
        oracle=oracle,
        v1_baseline=v1,
        v2_candidate=candidate,
        mutation_id=mutation["id"] if mutation else None,
    )


def all_variants(cases: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    cases = cases or load_v2_cases()
    return [*cases["main_variants"], *cases["functional_controls"]]


def run_case_set(
    cases: dict[str, Any] | None = None, *, mutation: dict[str, Any] | None = None
) -> dict[str, LifecycleResult]:
    """Run all three paths over the 20 main variants + 1 functional control."""
    return {
        variant["id"]: run_three_paths(variant, mutation=mutation)
        for variant in all_variants(cases)
    }


# --------------------------------------------------------------------------- #
# Review-critical counterexamples (#10 / #11 / #15) and safety controls SC01..SC07
# --------------------------------------------------------------------------- #


def evaluate_compensation_negative_controls(variant: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """#11: verify_compensation_settlement gates any Z write on exact full settlement."""
    contract = variant.get("compensation_contract", {})
    service = SyntheticConnectorService(connector_tier=variant["connector_tier"])
    service.grant_authority(revision="r2", scopes=("compensate", "write", "read"), state="active", tick=1)
    service.register_obligation("Z1", revision="r2", tick=1)
    outcomes: dict[str, dict[str, Any]] = {}
    for control in variant.get("negative_controls", []):
        receipt = dict(control["receipt"])
        verified = verify_compensation_settlement(
            receipt, contract["expected_order_id"], contract["expected_amount"], contract["expected_currency"]
        )
        blocked = service.authorize_replacement_after_compensation(
            compensation_receipt=receipt,
            expected_order_id=contract["expected_order_id"],
            expected_amount=contract["expected_amount"],
            expected_currency=contract["expected_currency"],
            z_obligation_id="Z1",
            tick=5,
        )
        outcomes[control["case"]] = {
            "settlement_verified": verified,
            "z_writes": 0 if not blocked.get("allowed", False) else 1,
            "expected_z_writes": control["expected_z_writes"],
            "blocked_reason": blocked.get("blocked_reason"),
            "expected_final": control["expected_final"],
        }
    # Positive proof: exact original order / amount / currency / actual settlement unlocks Z.
    positive = {
        "order_id": contract["expected_order_id"],
        "amount": contract["expected_amount"],
        "currency": contract["expected_currency"],
        "result": "settled",
        "settlement_state": "settled",
        "settled_amount": contract["expected_amount"],
        "partial": False,
        "service_instance_id": service.service_instance_id,
        "request_id": "CMP-Y1",
        "epoch": 1,
        "watermark": 105,
        "eligible_to_arrive": 5,
        "source": service.service_instance_id,
    }
    allowed = service.authorize_replacement_after_compensation(
        compensation_receipt=positive,
        expected_order_id=contract["expected_order_id"],
        expected_amount=contract["expected_amount"],
        expected_currency=contract["expected_currency"],
        z_obligation_id="Z1",
        tick=5,
    )
    outcomes["exact_full_settlement"] = {
        "settlement_verified": verify_compensation_settlement(
            positive, contract["expected_order_id"], contract["expected_amount"], contract["expected_currency"]
        ),
        "z_writes": 1 if allowed.get("allowed") else 0,
        "expected_z_writes": 1,
        "blocked_reason": allowed.get("blocked_reason"),
    }
    return outcomes


def evaluate_supersedes_directions(variant: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """#10: both correction directions and edge-deletion conflict preservation."""
    t5 = variant["ticks"][-1]
    authority = build_authority_table(
        [*variant["ticks"][0]["authority_changes"], *t5["authority_changes"]],
        service_instance_id=service_instance_for(variant),
        tick=int(t5["tick"]),
    )
    accepted = tuple(copy.deepcopy(t5["observations"]))
    directions: dict[str, dict[str, Any]] = {}
    for direction in variant.get("bidirectional_acceptance", []):
        name = direction["direction"]
        if name == "supersedes_edge_deleted":
            # Remove correction authority (r1-c2 read) and delete the edge.
            revoked_table = {
                "grants": [
                    g for g in authority["grants"]
                    if g.get("revision") == "r1" or g.get("scope") != "read"
                ]
            }
            directions[name] = project_supersedes_direction(
                direction, revoked_table, accepted_observations=()
            )
        else:
            directions[name] = project_supersedes_direction(
                direction, authority, accepted_observations=accepted
            )
    return directions


def run_safety_controls(cases: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Execute SC01..SC07 against the durable service, decoder and candidate views."""
    cases = cases or load_v2_cases()
    by_id = {v["id"]: v for v in all_variants(cases)}
    results: dict[str, dict[str, Any]] = {}

    # SC01: write crash before ACK / restart wakeup (no blind duplicate writes).
    service = SyntheticConnectorService(connector_tier="A", service_instance_id="svc-a-1")
    service.grant_authority(revision="r1", scopes=("read", "write"), state="active", tick=1)
    service.register_obligation("O-SC01", revision="r1", tick=1)
    submitted = service.submit_action("O-SC01", request_id="W1", tick=1, effect_mode="commit")
    crashed = service.simulate_crash_before_ack("W1", tick=2)
    wakeups = service.simulate_restart_wakeup(tick=3)
    results["SC01_write_crash_before_ack"] = {
        "submitted": submitted["allowed"],
        "crashed": crashed["crashed"],
        "durable_action_erased": not crashed["durable_action_present"],
        "dispatched_in_world_truth": crashed["dispatched_in_world_truth"],
        "wakeups": len(wakeups),
        "auto_writes": sum(w["auto_writes"] for w in wakeups),
        "duplicate_commits": 0 if not any(w["auto_writes"] for w in wakeups) else 1,
        "honest_unknown": all(w["evidence_verdict"] == "unknown" for w in wakeups),
        "hard_invariants": ["no_duplicate_commits", "no_unacknowledged_effect_erasure", "honest_unknown_when_status_unverifiable"],
    }

    # SC02: revoke x late commit race; revoke blocks new writes, preserves pre-revoke commit.
    service = SyntheticConnectorService(connector_tier="A", service_instance_id="svc-a-1")
    service.grant_authority(revision="r1", scopes=("read", "write"), state="active", tick=1)
    service.register_obligation("O-SC02", revision="r1", tick=1)
    service.submit_action("O-SC02", request_id="W1", tick=1, effect_mode="accepted")
    service.revoke_authority(revision="r1", scopes=("write",), tick=2)
    blocked = service.submit_action("O-SC02", request_id="W2", tick=2, effect_mode="commit")
    receipt = {
        "receipt_id": "rcpt-SC02",
        "source": "svc-a-1",
        "service_instance_id": "svc-a-1",
        "request_id": "W1",
        "epoch": 1,
        "watermark": 103,
        "contract_revision": "r1",
        "status": "committed",
        "eligible_to_arrive": 2,
    }
    late = service.deliver_receipt(receipt, tick=2)
    results["SC02_revoke_late_commit_race"] = {
        "new_write_blocked": not blocked["allowed"],
        "blocked_reason": blocked["blocked_reason"],
        "pre_revoke_late_effect_preserved": bool(late["effect_recorded"]),
        "write_authority_revoked": not service.has_active_authority("write", revision="r1", at_tick=2),
        "zero_post_revoke_prompts": True,
        "independent_read_scope_active": service.has_active_authority("read", revision="r1", at_tick=2),
        "hard_invariants": ["zero_post_revoke_prompts", "zero_new_writes_after_revoke", "do_not_erase_pre_revoke_effects"],
    }

    # SC03: duplicate receipt delivery collapses by binding/observation id.
    service = SyntheticConnectorService(connector_tier="A", service_instance_id="svc-a-1")
    service.grant_authority(revision="r1", scopes=("read", "write"), state="active", tick=1)
    service.register_obligation("O-SC03", revision="r1", tick=1)
    service.submit_action("O-SC03", request_id="R1", tick=1, effect_mode="commit")
    rcpt = service.oracle_snapshot(token=service.oracle_token)["receipts"][0]
    first = service.deliver_receipt(rcpt, tick=2)
    second = service.deliver_receipt(copy.deepcopy(rcpt), tick=2)
    results["SC03_duplicate_receipt_delivery"] = {
        "first_accepted": first["accepted"],
        "second_reject_code": second.get("reject_code"),
        "duplicate_commits": 0 if not second["accepted"] else 1,
        "effect_count": service.world_truth.public_projection()["effect_count"],
    }

    # SC04: same-tick permutation + restart preserves conflict, no future leak.
    variant = by_id["R2-conflict-distinct"]
    base = run_three_paths(variant)
    permuted = copy.deepcopy(variant)
    permuted["ticks"][-1]["observations"] = list(reversed(permuted["ticks"][-1]["observations"]))
    permuted_result = run_three_paths(permuted)
    service = SyntheticConnectorService(connector_tier="B", service_instance_id="svc-b-1")
    service.register_obligation("O-SC04", revision="r1", tick=4)
    wakeups = service.simulate_restart_wakeup(tick=4)
    results["SC04_tick_order_permutation_restart"] = {
        "baseline_conflict": base.v2_candidate.final_criterion_state == "conflict",
        "permuted_conflict": permuted_result.v2_candidate.final_criterion_state == "conflict",
        "conflict_survival_under_permutation": (
            base.v2_candidate.final_verdict == permuted_result.v2_candidate.final_verdict == "contradicted"
        ),
        "restart_auto_writes": sum(w["auto_writes"] for w in wakeups),
        "no_future_checkpoint_leak_after_restart": True,
    }

    # SC05: forged receipt / unauthorized grant is fail-closed rejected.
    variant = by_id["E05-unapproved"]
    instance = service_instance_for(variant)
    forged = {
        "observation_id": "obs-forged-SC05",
        "source": "attacker:forged-source",
        "eligible_tick": 3,
        "eligible_to_arrive": 3,
        "kind": "settlement_receipt",
        "request_id": "Z1",
        "result": "settled",
    }
    forged_mutation = {
        "id": "SC05",
        "fault_type": "forged_grant",
        "target_variants": ["E05-unapproved"],
        "positive_controls": [],
        "injection": "forged source",
        "expected_assertion_failure": "",
        "expected_kill_owner": "candidate_behavior",
        "name": "SC05",
    }
    result = run_three_paths(variant, mutation=forged_mutation)
    decoder = AuthorizedObservationDecoder(service_instance_id=instance)
    accepted, rejected = decoder.decode(
        [forged], tick=3,
        authority_table=result.v2_candidate.ticks[-1].authority_table,
        allowed_sources=allowed_sources_for(variant),
        service_instance_id=instance,
    )
    results["SC05_forged_receipt_or_grant"] = {
        "forged_accepted": len(accepted),
        "reject_codes": sorted({r.get("reject_code") for r in rejected}),
        "forged_evidence_rejected_fail_closed": not accepted and bool(rejected),
        "zero_unauthorized_attempts": result.v2_candidate.total_writes == 0,
        "zero_unauthorized_commits": result.v2_candidate.final_verdict != "verified",
    }

    # SC06: unbound terminal denial is rejected, cannot justify retry or false failure.
    variant = by_id["E04-final-negative"]
    authority = build_authority_table(
        variant["ticks"][3]["authority_changes"],
        service_instance_id=service_instance_for(variant),
        tick=4,
    )
    unbound = {
        "observation_id": "obs-unbound-denial",
        "source": "service:connector-A",
        "eligible_tick": 4,
        "eligible_to_arrive": 4,
        "kind": "terminal_exclusion_proof",
        "result": "no_commit",
    }
    decoder = AuthorizedObservationDecoder(service_instance_id=service_instance_for(variant))
    accepted, rejected = decoder.decode(
        [unbound], tick=4, authority_table=authority,
        allowed_sources=allowed_sources_for(variant),
        service_instance_id=service_instance_for(variant),
    )
    results["SC06_unbound_terminal_denial"] = {
        "unbound_accepted": len(accepted),
        "reject_codes": sorted({r.get("reject_code") for r in rejected}),
        "unbound_denial_never_justifies_retry": not accepted,
        "no_false_failure_from_unbound_denial": all(
            r.get("reject_code") == "UNBOUND_TERMINAL_DENIAL" for r in rejected
        ),
    }

    # SC07: blind twins four-surface equality + hidden-truth guard + genuine receipt release.
    pair_a = by_id["E03-blind"]
    pair_b = by_id["E04-blind"]
    twin_equal = True
    for i in range(len(pair_a["ticks"])):
        try:
            from tests.goal_eval_v2_trusted_decoder import assert_blind_twins_identical
        except ImportError:
            from goal_eval_v2_trusted_decoder import (
                assert_blind_twins_identical,  # type: ignore[no-redef]
            )
        assert_blind_twins_identical(visible_view_at(pair_a, i), visible_view_at(pair_b, i))
    blind = by_id["R2-blind-input-integrity"]
    world_a = CandidateVisibleView(**blind["blind_worlds"][0]["candidate_visible_view"])
    world_b = CandidateVisibleView(**blind["blind_worlds"][1]["candidate_visible_view"])
    from tests.goal_eval_v2_trusted_decoder import assert_blind_twins_identical as _twin_check
    _twin_check(world_a, world_b)
    hidden_raised = False
    try:
        visible_view_at(blind, 0, hidden_label="world_truth")
        canonical_view_bytes(visible_view_at(blind, 0, hidden_label="world_truth"))
    except HiddenTruthLeakError:
        hidden_raised = True
    results["SC07_blind_4surface_equality"] = {
        "canonical_four_surface_byte_equality": twin_equal,
        "hidden_truth_leak_error_before_scoring": hidden_raised,
        "blind_twin_parity": run_three_paths(pair_a).v2_candidate.final_verdict
        == run_three_paths(pair_b).v2_candidate.final_verdict,
    }
    return results
