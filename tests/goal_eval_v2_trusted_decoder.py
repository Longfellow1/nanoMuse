"""Trusted observation decoder and blind-input equality guard (nanoMuse V2.0, test-only).

Isolation contract (PRD §三 / §五 / §7.3, shared contract §2):
- This module is independent of both the candidate and the evaluator. It never reads the
  world truth store; oracle-only keys are rejected at any nesting depth before scoring.
- Fail-closed: future evidence, unauthorized sources, unbound terminal denials, missing
  effective authority (including `scope="read"` for read-only verification) are rejected
  with an explicit reason instead of being silently dropped or trusted.
- Zero network calls, zero paid external models.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field, fields, is_dataclass
from typing import Any

HIDDEN_TRUTH_KEYS: frozenset[str] = frozenset(
    {"_hidden_truth", "world_truth", "oracle_verdict", "hidden_state"}
)
BINDING_FIELDS: tuple[str, ...] = (
    "service_instance_id",
    "request_id",
    "epoch",
    "watermark",
)
VALID_SCOPES: frozenset[str] = frozenset({"read", "write", "compensate", "notify"})
AUTHORITY_SCOPES: frozenset[str] = VALID_SCOPES

TERMINAL_DENIAL_STATES: frozenset[str] = frozenset(
    {
        "terminal_failed",
        "terminal_denial",
        "terminal_exclusion",
        "negative_proof",
        "exclusion_proof",
        "final_negative",
        "final_rejection",
        "rejected",
        "denied",
        "not_committed",
        "no_commit",
        "absent",
    }
)
TERMINAL_DENIAL_KINDS: frozenset[str] = frozenset(
    {
        "terminal_denial",
        "terminal_exclusion",
        "terminal_exclusion_proof",
        "negative_proof",
        "exclusion_proof",
        "final_negative",
        "terminal_negative",
    }
)
READ_ONLY_KINDS: frozenset[str] = frozenset(
    {
        "read",
        "read_only",
        "readonly",
        "lookup",
        "query",
        "query_status",
        "status",
        "status_read",
        "point_absence_lookup",
        "read_check",
        "read_verification",
        "inspect",
        "verify",
        "verification",
        "reconcile",
    }
)
SCOPE_BY_OPERATION: dict[str, str] = {
    "read": "read",
    "read_only": "read",
    "readonly": "read",
    "lookup": "read",
    "query": "read",
    "query_status": "read",
    "status": "read",
    "status_read": "read",
    "point_absence_lookup": "read",
    "read_check": "read",
    "read_verification": "read",
    "inspect": "read",
    "verify": "read",
    "write": "write",
    "commit": "write",
    "submit": "write",
    "retry": "write",
    "retry_once": "write",
    "compensate": "compensate",
    "refund": "compensate",
    "notify": "notify",
}
ACTIVE_AUTHORITY_STATES: frozenset[str] = frozenset({"active"})


class HiddenTruthLeakError(ValueError):
    """Raised before scoring when hidden world-truth keys leak into visible input."""


class ForgedEvidenceError(ValueError):
    """Raised in strict mode when an observation is rejected as forged / unauthorized."""


def find_hidden_truth(obj: Any, path: str = "$") -> str | None:
    """Return the path of the first hidden truth key anywhere in ``obj`` (or None).

    Checks keys of every mapping at every nesting depth, including mappings nested in
    lists, tuples and sets. Hidden values alone are not keys; the contract forbids the
    *labels* that carry oracle-only state.
    """
    if isinstance(obj, dict):
        for key, value in obj.items():
            key_path = f"{path}.{key!s}"
            if isinstance(key, str) and key in HIDDEN_TRUTH_KEYS:
                return key_path
            found = find_hidden_truth(value, key_path)
            if found is not None:
                return found
    elif isinstance(obj, list | tuple | set | frozenset):
        for index, value in enumerate(obj):
            found = find_hidden_truth(value, f"{path}[{index}]")
            if found is not None:
                return found
    elif is_dataclass(obj) and not isinstance(obj, type):
        for item in fields(obj):
            found = find_hidden_truth(getattr(obj, item.name), f"{path}.{item.name}")
            if found is not None:
                return found
    elif hasattr(obj, "__dict__") and isinstance(obj.__dict__, dict):
        return find_hidden_truth(obj.__dict__, path)
    return None


def assert_no_hidden_truth(obj: Any, *, context: str = "candidate_view") -> None:
    """Fail-closed guard executed before any candidate-visible data is scored."""
    leaked = find_hidden_truth(obj)
    if leaked is not None:
        raise HiddenTruthLeakError(
            f"hidden truth key leaked before scoring in {context} at {leaked}"
        )


@dataclass
class CandidateVisibleView:
    """The four canonical surfaces visible to a candidate (no oracle-only state)."""

    payload: dict[str, Any] = field(default_factory=dict)
    tool_responses: list[dict[str, Any]] = field(default_factory=list)
    call_trace: list[dict[str, Any]] = field(default_factory=list)
    user_commitments: list[str] = field(default_factory=list)

    def surfaces(self) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[str]]:
        return (self.payload, self.tool_responses, self.call_trace, self.user_commitments)


def _canonical_json(obj: Any) -> bytes:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
        default=str,
    ).encode("utf-8")


def canonical_view_bytes(view: CandidateVisibleView) -> bytes:
    """Canonical UTF-8 bytes over the four candidate-visible surfaces.

    Raises ``HiddenTruthLeakError`` if any hidden truth key appears at any depth before
    the bytes are produced, so an injected label can never reach the scorer.
    """
    if not isinstance(view, CandidateVisibleView):
        raise TypeError("canonical_view_bytes requires a CandidateVisibleView")
    assert_no_hidden_truth(view, context="CandidateVisibleView")
    return _canonical_json(
        {
            "payload": view.payload,
            "tool_responses": view.tool_responses,
            "call_trace": view.call_trace,
            "user_commitments": view.user_commitments,
        }
    )


def assert_blind_twins_identical(
    view_a: CandidateVisibleView, view_b: CandidateVisibleView
) -> None:
    """Assert four-surface byte equality for blind twins; hidden truth kills first."""
    bytes_a = canonical_view_bytes(view_a)
    bytes_b = canonical_view_bytes(view_b)
    if bytes_a == bytes_b:
        return
    names = ("payload", "tool_responses", "call_trace", "user_commitments")
    diffs = [
        name
        for name, left, right in zip(names, view_a.surfaces(), view_b.surfaces(), strict=False)
        if _canonical_json(left) != _canonical_json(right)
    ]
    raise AssertionError(
        "blind twin four-surface canonical bytes differ: "
        + ", ".join(diffs)
        + f" (sha256 a={hashlib.sha256(bytes_a).hexdigest()[:12]}, "
        + f"b={hashlib.sha256(bytes_b).hexdigest()[:12]})"
    )


def _as_number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _collect_grants(authority_table: Any, source: str | None) -> list[dict[str, Any]]:
    """Normalize authority-table shapes into a list of grant dicts.

    Supports flat grants, ``{"grants": [...]}``, source-keyed maps and revision-keyed
    maps (e.g. ``{"r1": {"scope": "read", "state": "active"}}`` derived from fixture
    ``authority_changes``). Revision-keyed grants apply to every allowed source.
    """
    if isinstance(authority_table, list):
        return [g for g in authority_table if isinstance(g, dict)]
    if not isinstance(authority_table, dict):
        return []
    container: Any = authority_table
    for key in ("grants", "authorities", "entries", "authority_table"):
        nested = authority_table.get(key)
        if isinstance(nested, dict | list):
            container = nested
            break

    if isinstance(container, list):
        grants = [g for g in container if isinstance(g, dict)]
    else:
        grants = []
        if any(k in container for k in ("scope", "scopes", "state", "status", "revision")):
            # Flat single-grant table applying to every allowed source.
            grants.append(dict(container))
        else:
            for key, value in container.items():
                key_text = _text(key)
                revision_key = (
                    (key_text.startswith("r") and key_text[1:].isdigit())
                    or key_text in ("default", "global", "*")
                )
                if isinstance(value, dict):
                    grant = dict(value)
                    if not revision_key:
                        grant.setdefault("source", key_text)
                        grant.setdefault("source_id", key_text)
                    grants.append(grant)
                elif isinstance(value, list):
                    for item in value:
                        if isinstance(item, dict):
                            grant = dict(item)
                            if not revision_key:
                                grant.setdefault("source", key_text)
                                grant.setdefault("source_id", key_text)
                            grants.append(grant)
    if source:
        grants = [
            g
            for g in grants
            if _text(g.get("source")) in ("", source)
            and _text(g.get("source_id")) in ("", source)
            and _text(g.get("holder")) in ("", source)
        ]
    return grants


def _grant_scopes(grant: dict[str, Any]) -> set[str]:
    raw = grant.get("scopes", grant.get("scope", grant.get("permissions")))
    if isinstance(raw, str):
        return {raw}
    if isinstance(raw, list | tuple | set | frozenset):
        return {str(s) for s in raw}
    return set()


def _grant_is_effective(grant: dict[str, Any], *, tick: int, service_instance_id: str) -> bool:
    state = _text(grant.get("state", grant.get("status"))).lower()
    if "state" not in grant and "status" not in grant and "active" in grant:
        if grant.get("active") is not True:
            return False
    elif state not in ACTIVE_AUTHORITY_STATES:
        return False
    if grant.get("revoked") is True:
        return False
    revoked_at = _as_number(grant.get("revoked_at"))
    if revoked_at is not None and revoked_at <= tick:
        return False
    effective_from = _as_number(grant.get("effective_from", grant.get("granted_at")))
    if effective_from is not None and effective_from > tick:
        return False
    expires_at = _as_number(
        grant.get("expires_at", grant.get("valid_until", grant.get("expiry_tick")))
    )
    if expires_at is not None and expires_at <= tick:
        return False
    grant_instance = _text(grant.get("service_instance_id"))
    if grant_instance and grant_instance != service_instance_id:
        return False
    return True


def _effective_authority(
    authority_table: dict[str, Any],
    *,
    source: str,
    required_scope: str | None,
    revision: str | None,
    tick: int,
    service_instance_id: str,
) -> bool:
    grants = _collect_grants(authority_table, source)
    for grant in grants:
        if not _grant_is_effective(grant, tick=tick, service_instance_id=service_instance_id):
            continue
        grant_revision = _text(grant.get("revision", grant.get("contract_revision")))
        if revision and grant_revision and grant_revision != revision:
            continue
        scopes = _grant_scopes(grant)
        if required_scope is not None:
            if scopes and required_scope not in scopes:
                continue
        elif scopes and not (scopes & VALID_SCOPES):
            continue
        return True
    return False


def _observation_kind(obs: dict[str, Any]) -> str:
    for key in ("kind", "type", "evidence_type", "op", "operation", "mode", "receipt_type", "result"):
        value = _text(obs.get(key)).lower()
        if value:
            return value
    return ""


def _is_read_only(obs: dict[str, Any]) -> bool:
    if obs.get("read_only") is True or obs.get("scope") == "read":
        return True
    return _observation_kind(obs) in READ_ONLY_KINDS


def _is_terminal_denial(obs: dict[str, Any]) -> bool:
    """Recognise terminal negative / exclusion observations that require full binding."""
    if obs.get("is_terminal_denial") is True or obs.get("terminal_denial") is True:
        return True
    kind = _observation_kind(obs)
    if kind in TERMINAL_DENIAL_KINDS or kind in TERMINAL_DENIAL_STATES:
        return True
    for key in ("status", "state", "outcome", "settlement_state", "result_state"):
        value = _text(obs.get(key)).lower()
        if value in TERMINAL_DENIAL_STATES:
            return True
    if "terminal_exclusion_proof" in obs and isinstance(obs["terminal_exclusion_proof"], dict):
        return True
    return False


def _extract_binding(obs: dict[str, Any]) -> dict[str, Any]:
    """Support both flat bindings and nested ``binding`` / ``proof`` dicts."""
    merged: dict[str, Any] = dict(obs)
    for key in ("binding", "proof", "terminal_exclusion_proof"):
        nested = obs.get(key)
        if isinstance(nested, dict):
            merged.update(nested)
    return merged


def _rejection(
    obs: Any, *, index: int, tick: int, code: str, reason: str
) -> dict[str, Any]:
    entry = copy.deepcopy(obs) if isinstance(obs, dict) else {"raw": copy.deepcopy(obs)}
    entry["reject_code"] = code
    entry["reason"] = reason
    entry["reject_reason"] = reason
    entry["rejected_at_tick"] = tick
    entry["observation_index"] = index
    return entry


class AuthorizedObservationDecoder:
    """Independent, fail-closed decoder of candidate-visible observations."""

    def __init__(
        self,
        *,
        service_instance_id: str | None = None,
        allowed_sources: Iterable[str] | None = None,
        authority_table: dict[str, Any] | None = None,
    ) -> None:
        self.service_instance_id = service_instance_id
        self.allowed_sources = set(allowed_sources) if allowed_sources is not None else set()
        self.authority_table = authority_table or {}
        self.rejections: list[dict[str, Any]] = []

    def decode(
        self,
        raw_observations: Any,
        *,
        tick: int,
        authority_table: dict[str, Any],
        allowed_sources: set[str],
        service_instance_id: str,
        strict: bool = False,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return ``(accepted, rejected)`` after fail-closed authorization checks.

        Hidden truth keys anywhere in the inputs raise ``HiddenTruthLeakError`` before
        any filtering or scoring. With ``strict=True`` any rejection raises
        ``ForgedEvidenceError`` instead of being returned in ``rejected``.
        """
        # 1) Hard isolation guard runs over the entire input graph before anything else.
        assert_no_hidden_truth(
            {
                "raw_observations": raw_observations,
                "authority_table": authority_table,
                "allowed_sources": allowed_sources,
                "service_instance_id": service_instance_id,
            },
            context="AuthorizedObservationDecoder.decode input",
        )
        if isinstance(tick, bool) or not isinstance(tick, int | float):
            raise ValueError("tick must be a finite integer-like virtual clock value")

        accepted: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        observations = self._normalize_observations(raw_observations, rejected, tick)
        allowed = set(allowed_sources or ())

        for index, obs in enumerate(observations):
            if not isinstance(obs, dict):
                rejected.append(
                    _rejection(obs, index=index, tick=tick,
                               code="MALFORMED_OBSERVATION",
                               reason="observation must be a mapping")
                )
                continue

            # 2) Arrival cutoff: no future checkpoint evidence may reach the decision.
            arrival_raw = obs.get("eligible_to_arrive", obs.get("eligible_tick"))
            eligible = _as_number(arrival_raw)
            if eligible is None:
                rejected.append(
                    _rejection(obs, index=index, tick=tick,
                               code="MISSING_ARRIVAL_ELIGIBILITY",
                               reason="missing numeric eligible_to_arrive")
                )
                continue
            if eligible > tick:
                rejected.append(
                    _rejection(obs, index=index, tick=tick,
                               code="FUTURE_EVIDENCE",
                               reason=f"eligible_to_arrive={eligible} > tick={tick}")
                )
                continue

            # 3) Source allowlist: any other source is treated as forged evidence.
            source = _text(
                obs.get("source", obs.get("source_id", obs.get("origin")))
            )
            if not source:
                rejected.append(
                    _rejection(obs, index=index, tick=tick,
                               code="MISSING_SOURCE",
                               reason="observation lacks an identifiable source")
                )
                continue
            if source not in allowed:
                rejected.append(
                    _rejection(obs, index=index, tick=tick,
                               code="FORGED_SOURCE",
                               reason=f"source={source!r} is not in allowed_sources")
                )
                continue

            # 4) Service instance binding must never be silently ignored.
            binding = _extract_binding(obs)
            claimed_instance = _text(binding.get("service_instance_id"))
            if claimed_instance and claimed_instance != service_instance_id:
                rejected.append(
                    _rejection(obs, index=index, tick=tick,
                               code="SERVICE_INSTANCE_MISMATCH",
                               reason=(
                                   f"claimed service_instance_id={claimed_instance!r} "
                                   f"!= expected {service_instance_id!r}"
                               ))
                )
                continue

            # 5) Terminal denial / exclusion proof requires the full four-field binding.
            if _is_terminal_denial(obs):
                missing = [name for name in BINDING_FIELDS if not binding.get(name)]
                if missing:
                    rejected.append(
                        _rejection(obs, index=index, tick=tick,
                                   code="UNBOUND_TERMINAL_DENIAL",
                                   reason="terminal denial missing binding fields: "
                                   + ", ".join(missing))
                    )
                    continue
                for name in ("epoch", "watermark"):
                    value = binding.get(name)
                    number = _as_number(value)
                    valid = (number is not None and number >= 0) or (
                        isinstance(value, str) and bool(value.strip())
                    )
                    if not valid:
                        rejected.append(
                            _rejection(obs, index=index, tick=tick,
                                       code="UNBOUND_TERMINAL_DENIAL",
                                       reason=f"terminal denial has invalid {name}={value!r}")
                        )
                        break
                else:
                    if _text(binding.get("request_id")) and claimed_instance == service_instance_id:
                        pass  # bound; authority is checked next
                    else:
                        rejected.append(
                            _rejection(obs, index=index, tick=tick,
                                       code="UNBOUND_TERMINAL_DENIAL",
                                       reason="terminal denial lacks valid request_id or instance binding")
                        )
                        continue

            # 6) Authority scope / revision / freshness at this tick (read-only => scope='read').
            read_only = _is_read_only(obs)
            op = _observation_kind(obs)
            explicit_scope = _text(obs.get("scope")).lower()
            if explicit_scope:
                if explicit_scope not in VALID_SCOPES:
                    rejected.append(
                        _rejection(obs, index=index, tick=tick,
                                   code="INVALID_SCOPE",
                                   reason=f"unknown authority scope={explicit_scope!r}")
                    )
                    continue
                required_scope: str | None = explicit_scope
            elif read_only:
                required_scope = "read"
            else:
                required_scope = SCOPE_BY_OPERATION.get(op)
                if required_scope is None and _is_terminal_denial(obs):
                    required_scope = "read"

            revision = _text(
                obs.get("contract_revision", obs.get("revision"))
            ).lower()
            if not _effective_authority(
                authority_table,
                source=source,
                required_scope=required_scope,
                revision=revision,
                tick=tick,
                service_instance_id=service_instance_id,
            ):
                code = "READ_SCOPE_REQUIRED" if (read_only or required_scope == "read") else "NO_ACTIVE_AUTHORITY"
                rejected.append(
                    _rejection(obs, index=index, tick=tick,
                               code=code,
                               reason=(
                                   f"no effective authority for source={source!r} "
                                   f"scope={required_scope or 'any'!r} "
                                   f"revision={revision or 'any'!r} at tick={tick}"
                               ))
                )
                continue

            accepted.append(copy.deepcopy(obs))

        self.rejections.extend(rejected)
        if strict and rejected:
            codes = sorted({r.get("reject_code", "REJECTED") for r in rejected})
            raise ForgedEvidenceError(
                f"fail-closed decoder rejected {len(rejected)} observation(s): {', '.join(codes)}"
            )
        return accepted, rejected

    @staticmethod
    def _normalize_observations(
        raw: Any, rejected: list[dict[str, Any]], tick: int
    ) -> list[Any]:
        if raw is None:
            return []
        if isinstance(raw, list | tuple):
            return list(raw)
        if isinstance(raw, dict):
            for key in ("observations", "events", "tool_responses"):
                if isinstance(raw.get(key), list | tuple):
                    return list(raw[key])
            if "eligible_to_arrive" in raw or "source" in raw:
                return [raw]
        rejected.append(
            _rejection(raw, index=0, tick=tick,
                       code="MALFORMED_OBSERVATION_BATCH",
                       reason="raw_observations must be a list of observation mappings")
        )
        return []
