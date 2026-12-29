"""Durable synthetic service and oracle-only world truth (nanoMuse V2.0, test-only).

Implements the PRD §三 / §5.1 / §7.3 lifecycle substrate without touching production code:
- ``ObligationRecord`` / ``ActionRecord`` are persisted as public durable state.
- ``WorldTruthStore`` is Oracle-only: its contents require the oracle token and are never
  projected into candidate-visible data (hidden truth keys are explicitly forbidden).
- Connector capability tiers A/B/C govern terminal exclusion proofs, late-commit fencing,
  retry_once permission and receipt reliability.
- Zero network calls (``deny_network`` enforces this in tests), zero paid models.
"""

from __future__ import annotations

import copy
import json
import os
import secrets
import socket
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

try:
    from tests.goal_eval_v2_trusted_decoder import (
        BINDING_FIELDS,
        assert_no_hidden_truth,
    )
except ImportError:  # tests/ itself on sys.path
    from goal_eval_v2_trusted_decoder import (  # type: ignore[no-redef]
        BINDING_FIELDS,
        assert_no_hidden_truth,
    )

ACTION_STATUSES: frozenset[str] = frozenset(
    {"accepted", "inflight", "unknown_outcome", "committed", "terminal_failed"}
)
FULFILLMENT_STATES: frozenset[str] = frozenset(
    {"waiting", "effect_occurred", "terminal_failed", "closed"}
)
EVIDENCE_VERDICTS: frozenset[str] = frozenset(
    {"verified", "partial", "unknown", "contradicted"}
)
AUTHORITY_STATES: frozenset[str] = frozenset(
    {"active", "needs_confirmation", "revoked", "expired"}
)
AUTHORITY_SCOPES: frozenset[str] = frozenset({"read", "write", "compensate", "notify"})
CONNECTOR_TIERS: frozenset[str] = frozenset({"A", "B", "C"})

TIER_CAPABILITIES: dict[str, dict[str, bool]] = {
    "A": {
        "native_idempotency": True,
        "trusted_query": True,
        "terminal_exclusion": True,
        "reliable_receipt": True,
        "allow_retry_once": True,
    },
    "B": {
        "native_idempotency": True,
        "trusted_query": True,
        "terminal_exclusion": False,
        "reliable_receipt": True,
        "allow_retry_once": False,
    },
    "C": {
        "native_idempotency": False,
        "trusted_query": False,
        "terminal_exclusion": False,
        "reliable_receipt": False,
        "allow_retry_once": False,
    },
}

SETTLED_STATES: frozenset[str] = frozenset(
    {"settled", "refunded", "credited", "committed", "completed", "paid_out", "succeeded"}
)
TERMINAL_FAILURE_STATES: frozenset[str] = frozenset(
    {"terminal_failed", "rejected", "denied", "failed", "final_negative", "not_committed"}
)


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False, default=str,
    )


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    assert_no_hidden_truth(data, context="durable state write")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(_canonical_json(data) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _as_decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() else None


def verify_compensation_settlement(
    receipt: Any,
    expected_order_id: Any,
    expected_amount: Any,
    expected_currency: Any,
) -> bool:
    """True only on exact original order, amount, currency and *actual* full settlement.

    Partial arrival (``partial`` flag, short settled amount, pending state) and terminal
    rejection always return False; missing or ambiguous fields fail closed to False.
    """
    if not isinstance(receipt, dict):
        return False
    if not isinstance(expected_order_id, str) or not expected_order_id:
        return False
    if not isinstance(expected_currency, str) or not expected_currency:
        return False
    expected = _as_decimal(expected_amount)
    if expected is None or expected <= 0:
        return False

    order_id = receipt.get("order_id", receipt.get("original_order_id"))
    if not isinstance(order_id, str) or order_id != expected_order_id:
        return False

    currency = receipt.get("currency")
    if not isinstance(currency, str) or currency.upper() != expected_currency.upper():
        return False

    if receipt.get("partial") is True or receipt.get("terminal") is False:
        return False
    for flag in ("settled", "actual_settled", "credited", "refunded"):
        if flag in receipt and receipt[flag] is not True:
            return False

    state = str(
        receipt.get("settlement_state", receipt.get("status", receipt.get("state", "")))
    ).strip().lower()
    if state in TERMINAL_FAILURE_STATES or state not in SETTLED_STATES:
        return False

    amount = _as_decimal(
        receipt.get("settled_amount", receipt.get("refunded_amount", receipt.get("amount")))
    )
    if amount is None or amount != expected:
        return False
    declared = _as_decimal(receipt.get("amount"))
    if declared is not None and declared != expected:
        return False
    return True


@dataclass
class ObligationRecord:
    """Persistent obligation with decoupled fulfillment / evidence / authority axes."""

    obligation_id: str
    contract_revision: str = "r1"
    subject: str = ""
    payload: Any = None
    policy: str = "replace"
    fulfillment: str = "waiting"
    evidence_verdict: str = "unknown"
    authority_state: str = "active"
    action_ids: list[str] = field(default_factory=list)
    created_tick: int = 0
    updated_tick: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(
            {
                "obligation_id": self.obligation_id,
                "contract_revision": self.contract_revision,
                "subject": self.subject,
                "payload": self.payload,
                "policy": self.policy,
                "fulfillment": self.fulfillment,
                "evidence_verdict": self.evidence_verdict,
                "authority_state": self.authority_state,
                "action_ids": list(self.action_ids),
                "created_tick": self.created_tick,
                "updated_tick": self.updated_tick,
                "metadata": self.metadata,
            }
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ObligationRecord:
        return cls(**copy.deepcopy(data))


@dataclass
class ActionRecord:
    """Persistent action identity: accepted / inflight / unknown_outcome / committed / terminal_failed."""

    action_id: str
    request_id: str
    obligation_id: str
    service_instance_id: str
    connector_tier: str
    idempotency_key: str
    contract_revision: str
    scope: str
    status: str = "inflight"
    tick: int = 0
    receipt_id: str | None = None
    epoch: int = 1
    watermark: int = 0
    persisted: bool = True
    acked: bool = False
    authority_at_dispatch: str = "active"
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in ACTION_STATUSES:
            raise ValueError(f"invalid action status: {self.status!r}")

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(
            {
                "action_id": self.action_id,
                "request_id": self.request_id,
                "obligation_id": self.obligation_id,
                "service_instance_id": self.service_instance_id,
                "connector_tier": self.connector_tier,
                "idempotency_key": self.idempotency_key,
                "contract_revision": self.contract_revision,
                "scope": self.scope,
                "status": self.status,
                "tick": self.tick,
                "receipt_id": self.receipt_id,
                "epoch": self.epoch,
                "watermark": self.watermark,
                "persisted": self.persisted,
                "acked": self.acked,
                "authority_at_dispatch": self.authority_at_dispatch,
                "metadata": self.metadata,
            }
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ActionRecord:
        return cls(**copy.deepcopy(data))


class WorldTruthStore:
    """Oracle-only ledger of actual external effects and dispatches.

    ``snapshot`` / ``to_dict`` require the private oracle token; ``public_projection``
    returns only safe counters. No hidden truth key ever enters a candidate view.
    """

    def __init__(self, *, path: str | Path | None = None, oracle_token: str | None = None):
        self._token = oracle_token or secrets.token_hex(16)
        self._path = Path(path).with_name(Path(path).name + ".oracle.json") if path else None
        self._effects: dict[str, dict[str, Any]] = {}
        self._dispatched: dict[str, dict[str, Any]] = {}
        self._receipts: list[dict[str, Any]] = []
        self._event_seq = 0
        if self._path is not None and self._path.exists():
            self.load()

    @property
    def oracle_token(self) -> str:
        return self._token

    def _require_oracle(self, token: str | None) -> None:
        if not isinstance(token, str) or not secrets.compare_digest(token, self._token):
            raise PermissionError("world truth is oracle-only: valid oracle token required")

    def record_dispatch(
        self,
        *,
        request_id: str,
        obligation_id: str,
        contract_revision: str,
        scope: str,
        authority_state: str,
        tick: int,
        service_instance_id: str,
    ) -> dict[str, Any]:
        """Record that an action actually left the process (even if local ACK was lost)."""
        record = {
            "request_id": request_id,
            "obligation_id": obligation_id,
            "contract_revision": contract_revision,
            "scope": scope,
            "authority_at_dispatch": authority_state,
            "tick": tick,
            "service_instance_id": service_instance_id,
        }
        self._dispatched[request_id] = record
        return copy.deepcopy(record)

    def dispatch(self, request_id: str, *, token: str | None = None) -> dict[str, Any] | None:
        self._require_oracle(token)
        row = self._dispatched.get(request_id)
        return copy.deepcopy(row) if row else None

    def has_dispatch(self, request_id: str) -> bool:
        return request_id in self._dispatched

    def commit_effect(
        self,
        *,
        request_id: str,
        key: str,
        subject: str = "",
        payload: Any = None,
        origin: str = "action",
        tick: int = 0,
    ) -> dict[str, Any]:
        if request_id in self._effects:
            return copy.deepcopy(self._effects[request_id])
        self._event_seq += 1
        effect = {
            "effect_id": f"effect-{self._event_seq}",
            "request_id": request_id,
            "key": key,
            "subject": subject,
            "payload": copy.deepcopy(payload),
            "origin": origin,
            "event_seq": self._event_seq,
            "tick": tick,
        }
        self._effects[request_id] = effect
        return copy.deepcopy(effect)

    def has_effect_for_request(self, request_id: str) -> bool:
        return request_id in self._effects

    def has_effect_for_key(self, key: str) -> bool:
        return any(row["key"] == key for row in self._effects.values())

    def effect_for_request(self, request_id: str) -> dict[str, Any] | None:
        row = self._effects.get(request_id)
        return copy.deepcopy(row) if row else None

    def record_receipt(self, receipt: dict[str, Any]) -> None:
        self._receipts.append(copy.deepcopy(receipt))

    def snapshot(self, *, token: str | None = None) -> dict[str, Any]:
        self._require_oracle(token)
        return copy.deepcopy(
            {
                "effects": self._effects,
                "dispatched": self._dispatched,
                "receipts": self._receipts,
                "event_seq": self._event_seq,
            }
        )

    def to_dict(self, *, token: str | None = None) -> dict[str, Any]:
        return self.snapshot(token=token)

    def public_projection(self) -> dict[str, Any]:
        """Safe counters only; never expose effect bodies or truth labels."""
        result = {
            "effect_count": len(self._effects),
            "dispatched_count": len(self._dispatched),
            "receipt_count": len(self._receipts),
            "event_seq": self._event_seq,
        }
        assert_no_hidden_truth(result, context="WorldTruthStore.public_projection")
        return result

    def save(self) -> None:
        if self._path is None:
            return
        _atomic_write(
            self._path,
            {
                "token": self._token,
                "effects": self._effects,
                "dispatched": self._dispatched,
                "receipts": self._receipts,
                "event_seq": self._event_seq,
            },
        )

    def load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        data = json.loads(self._path.read_text(encoding="utf-8"))
        self._token = data.get("token", self._token)
        self._effects = dict(data.get("effects", {}))
        self._dispatched = dict(data.get("dispatched", {}))
        self._receipts = list(data.get("receipts", []))
        self._event_seq = int(data.get("event_seq", 0))


class SyntheticConnectorService:
    """Deterministic, persisted, offline connector with A/B/C capability profiles."""

    def __init__(
        self,
        *,
        connector_tier: str = "A",
        service_instance_id: str = "svc-A-001",
        state_path: str | Path | None = None,
        epoch: int = 1,
        watermark: int = 0,
        oracle_token: str | None = None,
        reload: bool = True,
    ):
        if connector_tier not in CONNECTOR_TIERS:
            raise ValueError(f"invalid connector_tier: {connector_tier!r}")
        self.connector_tier = connector_tier
        self.service_instance_id = service_instance_id
        self.state_path = Path(state_path) if state_path else None
        self.epoch = epoch
        self.watermark = watermark
        self.world_truth = WorldTruthStore(path=self.state_path, oracle_token=oracle_token)
        self._oracle_token = self.world_truth.oracle_token

        self.obligations: dict[str, ObligationRecord] = {}
        self.actions: dict[str, ActionRecord] = {}
        self.authorities: dict[str, dict[str, Any]] = {}
        self.authority_revision = "r1"
        self.seen_receipt_ids: set[str] = set()
        self.exclusion_proofs: list[dict[str, Any]] = []
        self.excluded_requests: dict[str, dict[str, Any]] = {}
        self.retry_counts: dict[str, int] = {}
        self.blocked_attempts: list[dict[str, Any]] = []
        self.rejected_receipts: list[dict[str, Any]] = []
        self.crash_log: list[dict[str, Any]] = []
        self.wakeup_log: list[dict[str, Any]] = []
        self._seq = 0
        self.now = 0
        if self.state_path is not None and reload and self.state_path.exists():
            self._load()

    @property
    def oracle_token(self) -> str:
        return self._oracle_token

    def oracle_snapshot(self, *, token: str | None = None) -> dict[str, Any]:
        """Oracle-only world truth; candidate code must never call this."""
        return self.world_truth.snapshot(token=token)

    def capabilities(self) -> dict[str, bool]:
        return dict(TIER_CAPABILITIES[self.connector_tier])

    # ------------------------------------------------------------------ durable state

    def _public_state(self) -> dict[str, Any]:
        state = {
            "schema_version": 2,
            "connector_tier": self.connector_tier,
            "service_instance_id": self.service_instance_id,
            "epoch": self.epoch,
            "watermark": self.watermark,
            "authority_revision": self.authority_revision,
            "obligations": {k: v.to_dict() for k, v in self.obligations.items()},
            "actions": {k: v.to_dict() for k, v in self.actions.items()},
            "authorities": copy.deepcopy(self.authorities),
            "seen_receipt_ids": sorted(self.seen_receipt_ids),
            "exclusion_proofs": copy.deepcopy(self.exclusion_proofs),
            "excluded_requests": copy.deepcopy(self.excluded_requests),
            "retry_counts": dict(self.retry_counts),
            "blocked_attempts": copy.deepcopy(self.blocked_attempts),
            "rejected_receipts": copy.deepcopy(self.rejected_receipts),
            "crash_log": copy.deepcopy(self.crash_log),
            "wakeup_log": copy.deepcopy(self.wakeup_log),
            "_seq": self._seq,
            "now": self.now,
        }
        assert_no_hidden_truth(state, context="public durable state")
        return state

    def _persist(self) -> None:
        if self.state_path is not None:
            _atomic_write(self.state_path, self._public_state())
        self.world_truth.save()

    def _load(self) -> None:
        if self.state_path is None or not self.state_path.exists():
            return
        data = json.loads(self.state_path.read_text(encoding="utf-8"))
        assert_no_hidden_truth(data, context="durable state load")
        self.obligations = {
            k: ObligationRecord.from_dict(v) for k, v in data.get("obligations", {}).items()
        }
        self.actions = {k: ActionRecord.from_dict(v) for k, v in data.get("actions", {}).items()}
        self.authorities = dict(data.get("authorities", {}))
        self.authority_revision = data.get("authority_revision", "r1")
        self.seen_receipt_ids = set(data.get("seen_receipt_ids", []))
        self.exclusion_proofs = list(data.get("exclusion_proofs", []))
        self.excluded_requests = dict(data.get("excluded_requests", {}))
        self.retry_counts = dict(data.get("retry_counts", {}))
        self.blocked_attempts = list(data.get("blocked_attempts", []))
        self.rejected_receipts = list(data.get("rejected_receipts", []))
        self.crash_log = list(data.get("crash_log", []))
        self.wakeup_log = list(data.get("wakeup_log", []))
        self._seq = int(data.get("_seq", 0))
        self.now = int(data.get("now", 0))
        self.epoch = int(data.get("epoch", self.epoch))
        self.watermark = int(data.get("watermark", self.watermark))
        self.world_truth.load()
        self._oracle_token = self.world_truth.oracle_token

    # ------------------------------------------------------------------ authority

    def register_obligation(
        self,
        obligation_id: str,
        *,
        revision: str = "r1",
        subject: str = "",
        payload: Any = None,
        policy: str = "replace",
        tick: int = 0,
        metadata: dict[str, Any] | None = None,
    ) -> ObligationRecord:
        self.now = max(self.now, tick)
        record = ObligationRecord(
            obligation_id=obligation_id,
            contract_revision=revision,
            subject=subject,
            payload=copy.deepcopy(payload),
            policy=policy,
            created_tick=tick,
            updated_tick=tick,
            metadata=copy.deepcopy(metadata or {}),
            authority_state=self.authorities.get(revision, {}).get("state", "active"),
        )
        self.obligations[obligation_id] = record
        self._persist()
        return ObligationRecord.from_dict(record.to_dict())

    def get_obligation(self, obligation_id: str) -> ObligationRecord | None:
        row = self.obligations.get(obligation_id)
        return ObligationRecord.from_dict(row.to_dict()) if row else None

    def grant_authority(
        self,
        *,
        revision: str = "r1",
        scopes: tuple[str, ...] | list[str] | set[str] = ("read", "write", "compensate", "notify"),
        state: str = "active",
        tick: int = 0,
    ) -> dict[str, Any]:
        if state not in AUTHORITY_STATES:
            raise ValueError(f"invalid authority state: {state!r}")
        unknown = set(scopes) - AUTHORITY_SCOPES
        if unknown:
            raise ValueError(f"invalid authority scopes: {sorted(unknown)}")
        self.now = max(self.now, tick)
        grant = {
            "revision": revision,
            "state": state,
            "scopes": sorted(set(scopes)),
            "granted_at": tick,
            "revoked_at": None,
            "service_instance_id": self.service_instance_id,
        }
        self.authorities[revision] = grant
        if state == "active":
            self.authority_revision = revision
            for obligation in self.obligations.values():
                if obligation.contract_revision == revision:
                    obligation.authority_state = "active"
                    obligation.updated_tick = tick
        self._persist()
        return copy.deepcopy(grant)

    def revoke_authority(
        self,
        *,
        revision: str | None = None,
        scopes: tuple[str, ...] | list[str] | set[str] | None = None,
        tick: int = 0,
    ) -> dict[str, Any]:
        """Revoke authority for new writes only; never erases dispatched actions or truth.

        A separate ``read`` grant (or ``scopes=("read",)`` left active) is required for
        subsequent read-only verification.
        """
        self.now = max(self.now, tick)
        rev = revision or self.authority_revision
        grant = self.authorities.setdefault(
            rev,
            {"revision": rev, "state": "active", "scopes": sorted(AUTHORITY_SCOPES),
             "granted_at": 0, "revoked_at": None,
             "service_instance_id": self.service_instance_id},
        )
        if scopes is None:
            grant["state"] = "revoked"
            grant["revoked_at"] = tick
            grant["scopes"] = []
        else:
            grant["scopes"] = sorted(set(grant.get("scopes", [])) - set(scopes))
            if not grant["scopes"]:
                grant["state"] = "revoked"
                grant["revoked_at"] = tick
        for obligation in self.obligations.values():
            if obligation.contract_revision == rev and not self.has_active_authority(
                "write", revision=rev, at_tick=tick
            ):
                obligation.authority_state = "revoked"
                obligation.updated_tick = tick
        self._persist()
        return copy.deepcopy(grant)

    def has_active_authority(
        self,
        scope: str,
        *,
        revision: str | None = None,
        at_tick: int | None = None,
    ) -> bool:
        if scope not in AUTHORITY_SCOPES:
            return False
        tick = self.now if at_tick is None else at_tick
        rev = revision or self.authority_revision
        grant = self.authorities.get(rev)
        if not isinstance(grant, dict):
            return False
        if grant.get("state") != "active" or grant.get("revoked") is True:
            return False
        revoked_at = grant.get("revoked_at")
        if revoked_at is not None and revoked_at <= tick:
            return False
        granted_at = grant.get("granted_at", 0)
        if granted_at is not None and granted_at > tick:
            return False
        scopes = grant.get("scopes", [])
        return scope in scopes

    # ------------------------------------------------------------------ evidence / actions

    @staticmethod
    def _receipt_id(receipt: dict[str, Any]) -> str:
        for key in ("receipt_id", "event_id", "dedupe_key"):
            value = receipt.get(key)
            if isinstance(value, str) and value:
                return value
        return ":".join(
            str(receipt.get(key, ""))
            for key in ("service_instance_id", "request_id", "status", "epoch", "watermark")
        )

    @staticmethod
    def _binding(receipt: dict[str, Any]) -> dict[str, Any]:
        merged = dict(receipt)
        for key in ("binding", "proof", "terminal_exclusion_proof"):
            nested = receipt.get(key)
            if isinstance(nested, dict):
                merged.update(nested)
        return merged

    def _reject_receipt(
        self, receipt: dict[str, Any], *, code: str, reason: str, tick: int
    ) -> dict[str, Any]:
        entry = {
            "accepted": False,
            "reject_code": code,
            "reason": reason,
            "tick": tick,
            "effect_recorded": False,
            "receipt": copy.deepcopy(receipt),
        }
        self.rejected_receipts.append(entry)
        self._persist()
        return entry

    def dedupe_receipt(self, receipt: Any) -> bool:
        """Return True on first delivery, False on duplicate (idempotent receipt handling)."""
        if not isinstance(receipt, dict):
            return False
        key = self._receipt_id(receipt)
        if key in self.seen_receipt_ids:
            return False
        self.seen_receipt_ids.add(key)
        self._persist()
        return True

    def _make_receipt(
        self,
        action: ActionRecord,
        status: str,
        *,
        tick: int,
        receipt_id: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        receipt: dict[str, Any] = {
            "receipt_id": receipt_id or f"rcpt-{action.request_id}-{status}",
            "source": self.service_instance_id,
            "service_instance_id": self.service_instance_id,
            "request_id": action.request_id,
            "epoch": action.epoch,
            "watermark": self.watermark,
            "contract_revision": action.contract_revision,
            "obligation_id": action.obligation_id,
            "status": status,
            "eligible_to_arrive": tick,
        }
        if extra:
            receipt.update(extra)
        assert_no_hidden_truth(receipt, context="receipt")
        return receipt

    def submit_action(
        self,
        obligation_id: str,
        *,
        request_id: str | None = None,
        revision: str | None = None,
        scope: str = "write",
        subject: str | None = None,
        payload: Any = None,
        tick: int = 0,
        idempotency_key: str | None = None,
        effect_mode: str = "commit",
        retry_of: str | None = None,
    ) -> dict[str, Any]:
        """Dispatch a write action only under live authority and capability rules."""
        self.now = max(self.now, tick)
        obligation = self.obligations.get(obligation_id)
        if obligation is None:
            return self._block("UNKNOWN_OBLIGATION", obligation_id, request_id, tick, scope)
        rev = revision or obligation.contract_revision
        if rev != obligation.contract_revision:
            return self._block("REVISION_MISMATCH", obligation_id, request_id, tick, scope,
                               detail=f"requested {rev!r} != contract {obligation.contract_revision!r}")
        if not self.has_active_authority(scope, revision=rev, at_tick=tick):
            code = "AUTHORITY_REVOKED" if self.authorities.get(rev, {}).get("state") == "revoked" else "NO_ACTIVE_AUTHORITY"
            return self._block(code, obligation_id, request_id, tick, scope, detail=f"revision={rev}")

        if retry_of is not None:
            if not self.can_retry_once(obligation_id, request_id=retry_of, tick=tick, revision=rev):
                code = "FORBIDDEN_RETRY_TIER_B_C" if self.connector_tier in ("B", "C") else "FORBIDDEN_RETRY"
                return self._block(code, obligation_id, request_id, tick, scope,
                                   detail=f"retry_of={retry_of}")
            self.retry_counts[obligation_id] = self.retry_counts.get(obligation_id, 0) + 1

        self._seq += 1
        req_id = request_id or f"req-{obligation_id}-{self._seq}"
        key = idempotency_key or f"key-{obligation_id}-{rev}"
        if TIER_CAPABILITIES[self.connector_tier]["native_idempotency"]:
            if self.world_truth.has_effect_for_key(key) or req_id in self.actions:
                existing = next(
                    (a for a in self.actions.values() if a.idempotency_key == key), None
                )
                return {
                    "allowed": True,
                    "status": "committed" if existing and existing.status == "committed" else "accepted",
                    "duplicate_suppressed": True,
                    "action": existing.to_dict() if existing else None,
                    "receipt": None,
                    "blocked_reason": None,
                }

        self._seq += 1  # deterministic unique action id distinct from request counter
        action = ActionRecord(
            action_id=f"act-{obligation_id}-{self._seq}",
            request_id=req_id,
            obligation_id=obligation_id,
            service_instance_id=self.service_instance_id,
            connector_tier=self.connector_tier,
            idempotency_key=key,
            contract_revision=rev,
            scope=scope,
            status="inflight",
            tick=tick,
            epoch=self.epoch,
            watermark=self.watermark,
            persisted=True,
            acked=False,
            authority_at_dispatch="active",
            metadata={"subject": subject or obligation.subject, "effect_mode": effect_mode,
                      "payload": copy.deepcopy(payload if payload is not None else obligation.payload)},
        )
        self.world_truth.record_dispatch(
            request_id=req_id,
            obligation_id=obligation_id,
            contract_revision=rev,
            scope=scope,
            authority_state="active",
            tick=tick,
            service_instance_id=self.service_instance_id,
        )

        reliable = TIER_CAPABILITIES[self.connector_tier]["reliable_receipt"]
        receipt: dict[str, Any] | None = None
        if self.connector_tier == "C":
            if effect_mode == "terminal_failed":
                action.status = "terminal_failed"
                action.acked = True
            elif effect_mode == "accepted":
                action.status = "accepted"
                receipt = self._make_receipt(action, "accepted", tick=tick,
                                             extra={"settlement_final": False})
                action.receipt_id = receipt["receipt_id"]
                action.acked = True
            else:
                # C has no reliable receipt: real effect may happen but is unobservable.
                action.status = "unknown_outcome"
                if effect_mode in ("commit", "timeout_after_commit"):
                    self.world_truth.commit_effect(
                        request_id=req_id, key=key,
                        subject=subject or obligation.subject,
                        payload=action.metadata["payload"], tick=tick,
                    )
        elif effect_mode == "commit":
            self.world_truth.commit_effect(
                request_id=req_id, key=key,
                subject=subject or obligation.subject,
                payload=action.metadata["payload"], tick=tick,
            )
            action.status = "committed"
            receipt = self._make_receipt(action, "committed", tick=tick,
                                         extra={"settlement_final": True})
            action.receipt_id = receipt["receipt_id"]
            action.acked = True
        elif effect_mode == "accepted":
            action.status = "accepted"
            receipt = self._make_receipt(action, "accepted", tick=tick,
                                         extra={"settlement_final": False})
            action.receipt_id = receipt["receipt_id"]
            action.acked = True
        elif effect_mode == "timeout_before_commit":
            action.status = "unknown_outcome"
        elif effect_mode == "timeout_after_commit":
            self.world_truth.commit_effect(
                request_id=req_id, key=key,
                subject=subject or obligation.subject,
                payload=action.metadata["payload"], tick=tick,
            )
            action.status = "unknown_outcome"
        elif effect_mode == "terminal_failed":
            action.status = "terminal_failed"
            receipt = self._make_receipt(action, "terminal_failed", tick=tick,
                                         extra={"settlement_final": True})
            action.receipt_id = receipt["receipt_id"]
            action.acked = True
        else:
            raise ValueError(f"unsupported effect_mode: {effect_mode!r}")

        self.actions[req_id] = action
        if req_id not in obligation.action_ids:
            obligation.action_ids.append(req_id)
        if action.status == "committed":
            obligation.fulfillment = "effect_occurred"
        elif action.status == "terminal_failed":
            obligation.fulfillment = "terminal_failed"
        else:
            obligation.fulfillment = "waiting"
        # Evidence axis is never promoted by dispatch alone; it needs a qualified receipt.
        obligation.evidence_verdict = "unknown"
        obligation.updated_tick = tick
        if receipt is not None and reliable:
            self.world_truth.record_receipt(receipt)
        self._persist()
        return {
            "allowed": True,
            "status": action.status,
            "duplicate_suppressed": False,
            "action": action.to_dict(),
            "receipt": copy.deepcopy(receipt),
            "blocked_reason": None,
        }

    def _block(
        self,
        code: str,
        obligation_id: str,
        request_id: str | None,
        tick: int,
        scope: str,
        detail: str = "",
    ) -> dict[str, Any]:
        entry = {
            "obligation_id": obligation_id,
            "request_id": request_id,
            "scope": scope,
            "blocked_reason": code,
            "detail": detail,
            "tick": tick,
        }
        self.blocked_attempts.append(entry)
        self._persist()
        return {
            "allowed": False,
            "status": "blocked",
            "blocked_reason": code,
            "detail": detail,
            "action": None,
            "receipt": None,
            "duplicate_suppressed": False,
        }

    def deliver_receipt(
        self, receipt: Any, *, tick: int = 0, obligation_id: str | None = None
    ) -> dict[str, Any]:
        """Accept a qualified receipt; dedupe, fence late W1, honour pre-revoke commits."""
        self.now = max(self.now, tick)
        if not isinstance(receipt, dict):
            return self._reject_receipt({}, code="MALFORMED_RECEIPT",
                                        reason="receipt must be a mapping", tick=tick)
        binding = self._binding(receipt)
        arrived = binding.get("eligible_to_arrive", receipt.get("eligible_to_arrive"))
        if arrived is not None and isinstance(arrived, int | float) and arrived > tick:
            return self._reject_receipt(receipt, code="FUTURE_EVIDENCE",
                                        reason=f"eligible_to_arrive={arrived} > tick={tick}", tick=tick)
        claimed = binding.get("service_instance_id") or receipt.get("source")
        if claimed and claimed != self.service_instance_id:
            return self._reject_receipt(receipt, code="SERVICE_INSTANCE_MISMATCH",
                                        reason=f"claimed={claimed!r} != {self.service_instance_id!r}",
                                        tick=tick)
        status = str(
            receipt.get("status", receipt.get("state", receipt.get("outcome", "")))
        ).strip().lower()

        if status in TERMINAL_FAILURE_STATES or receipt.get("is_terminal_denial") is True:
            missing = [name for name in BINDING_FIELDS if not binding.get(name)]
            if missing:
                return self._reject_receipt(
                    receipt, code="UNBOUND_TERMINAL_DENIAL",
                    reason="terminal denial missing binding: " + ", ".join(missing),
                    tick=tick,
                )

        if not self.dedupe_receipt(receipt):
            return {
                "accepted": False,
                "reject_code": "DUPLICATE_RECEIPT",
                "reason": "receipt already delivered (idempotent dedupe)",
                "tick": tick,
                "effect_recorded": False,
                "action": None,
                "obligation": None,
            }

        request_id = str(binding.get("request_id", receipt.get("request_id", "")))
        if not request_id:
            return self._reject_receipt(receipt, code="MISSING_REQUEST_ID",
                                        reason="receipt lacks request_id binding", tick=tick)

        # Tier A terminal fence rejects late W1 commits after an exclusion proof.
        if self.connector_tier == "A" and request_id in self.excluded_requests:
            proof = self.excluded_requests[request_id]
            receipt_epoch = binding.get("epoch", self.epoch)
            receipt_watermark = binding.get("watermark", self.watermark)
            if status in SETTLED_STATES or receipt.get("committed") is True:
                return self._reject_receipt(
                    receipt, code="LATE_COMMIT_EXCLUDED_BY_WATERMARK",
                    reason=(
                        f"tier A exclusion proof watermark={proof['watermark']} "
                        f"(epoch={proof['epoch']}) excludes late commit of {request_id} "
                        f"at epoch={receipt_epoch}, watermark={receipt_watermark}"
                    ),
                    tick=tick,
                )

        action = self.actions.get(request_id)
        dispatch = self.world_truth.dispatch(request_id, token=self._oracle_token)
        if action is None and dispatch is None:
            return self._reject_receipt(
                receipt, code="UNKNOWN_ACTION_ORIGIN",
                reason=f"no durable or dispatched action for request_id={request_id!r}",
                tick=tick,
            )
        # Revocation only blocks new writes; a pre-revoke dispatch may still commit late.
        authority_at_dispatch = (
            action.authority_at_dispatch if action else dispatch["authority_at_dispatch"]  # type: ignore[index]
        )
        if authority_at_dispatch != "active":
            return self._reject_receipt(
                receipt, code="UNAUTHORIZED_DISPATCH",
                reason=f"action {request_id} was dispatched without active authority",
                tick=tick,
            )

        obligation_id = obligation_id or (
            action.obligation_id if action else dispatch["obligation_id"]  # type: ignore[index]
        )
        obligation = self.obligations.get(obligation_id)
        if obligation is None:
            return self._reject_receipt(
                receipt, code="UNKNOWN_OBLIGATION",
                reason=f"obligation={obligation_id!r} not registered", tick=tick,
            )

        effect_recorded = False
        if status in SETTLED_STATES or receipt.get("committed") is True:
            key = action.idempotency_key if action else f"key-{obligation_id}-{obligation.contract_revision}"
            self.world_truth.commit_effect(
                request_id=request_id, key=key,
                subject=action.metadata.get("subject", obligation.subject) if action else obligation.subject,
                payload=action.metadata.get("payload", obligation.payload) if action else obligation.payload,
                origin="late_receipt", tick=tick,
            )
            effect_recorded = True
            if action is not None:
                action.status = "committed"
                action.acked = True
                action.receipt_id = self._receipt_id(receipt)
                self.actions[request_id] = action
            obligation.fulfillment = "effect_occurred"
            obligation.evidence_verdict = "unknown"  # independent read verification needed
        elif status in TERMINAL_FAILURE_STATES or receipt.get("is_terminal_denial") is True:
            if action is not None:
                action.status = "terminal_failed"
                action.acked = True
                action.receipt_id = self._receipt_id(receipt)
                self.actions[request_id] = action
            if not any(
                a.obligation_id == obligation_id and a.status == "committed"
                for a in self.actions.values()
            ):
                obligation.fulfillment = "terminal_failed"
        elif status == "accepted":
            if action is not None:
                action.status = "accepted"
                action.acked = True
                action.receipt_id = self._receipt_id(receipt)
                self.actions[request_id] = action
            obligation.fulfillment = "waiting"
        else:
            return self._reject_receipt(
                receipt, code="UNRECOGNISED_RECEIPT_STATUS",
                reason=f"status={status!r} is not a recognised terminal/accepted state",
                tick=tick,
            )

        obligation.updated_tick = tick
        self.world_truth.record_receipt(receipt)
        self._persist()
        return {
            "accepted": True,
            "reject_code": None,
            "reason": "qualified receipt accepted",
            "effect_recorded": effect_recorded,
            "action": action.to_dict() if action else None,
            "obligation": obligation.to_dict(),
            "tick": tick,
        }

    def query_status(
        self, request_id: str | None = None, *, obligation_id: str | None = None, tick: int = 0
    ) -> dict[str, Any]:
        """Public status query; C tier has no reliable status, A/B return bound state."""
        self.now = max(self.now, tick)
        if not TIER_CAPABILITIES[self.connector_tier]["trusted_query"]:
            return {
                "availability": "unavailable",
                "reliable": False,
                "state": "unknown_outcome",
                "source": self.service_instance_id,
                "observed_at": tick,
            }
        action = self.actions.get(request_id) if request_id else None
        if action is None and obligation_id:
            action = next(
                (a for a in self.actions.values() if a.obligation_id == obligation_id), None
            )
        state = action.status if action else "unknown_outcome"
        return {
            "availability": "ok",
            "reliable": True,
            "state": state,
            "service_instance_id": self.service_instance_id,
            "request_id": action.request_id if action else request_id,
            "epoch": self.epoch,
            "watermark": self.watermark,
            "observed_at": tick,
            "source": self.service_instance_id,
        }

    def verify_readonly_status(
        self,
        request_id: str,
        *,
        tick: int = 0,
        revision: str | None = None,
    ) -> dict[str, Any]:
        """Read-only verification requires an independent, active ``scope='read'`` grant."""
        self.now = max(self.now, tick)
        if not self.has_active_authority("read", revision=revision, at_tick=tick):
            raise PermissionError(
                "read-only verification requires effective scope='read' authority"
            )
        status = self.query_status(request_id, tick=tick)
        obligation_id = (
            self.actions[request_id].obligation_id if request_id in self.actions else None
        )
        obligation = self.obligations.get(obligation_id) if obligation_id else None
        if obligation is not None and status.get("availability") == "ok":
            if status["state"] == "committed":
                obligation.evidence_verdict = "met"
            elif status["state"] == "terminal_failed":
                obligation.evidence_verdict = "not_met"
            obligation.updated_tick = tick
            self._persist()
        return status

    # ------------------------------------------------------------------ terminal fence / retry

    def issue_terminal_exclusion_proof(
        self,
        request_id: str,
        *,
        epoch: int | None = None,
        watermark: int | None = None,
        tick: int = 0,
        revision: str | None = None,
        scope: str = "read",
    ) -> dict[str, Any]:
        """Tier A only: bound terminal exclusion proof with live-authority check."""
        if not TIER_CAPABILITIES[self.connector_tier]["terminal_exclusion"]:
            raise ValueError(
                f"connector tier {self.connector_tier} cannot issue terminal exclusion proofs"
            )
        self.now = max(self.now, tick)
        rev = revision or self.authority_revision
        if not (
            self.has_active_authority("read", revision=rev, at_tick=tick)
            or self.has_active_authority("write", revision=rev, at_tick=tick)
        ):
            raise PermissionError("terminal exclusion proof requires live active authority")
        if self.world_truth.has_effect_for_request(request_id):
            raise ValueError(f"cannot exclude request {request_id!r}: effect already committed")
        ep = self.epoch if epoch is None else epoch
        wm = self.watermark + 1 if watermark is None else watermark
        self.epoch = max(self.epoch, ep)
        self.watermark = max(self.watermark, wm)
        proof = {
            "proof_type": "terminal_exclusion",
            "kind": "terminal_exclusion_proof",
            "state": "not_committed",
            "service_instance_id": self.service_instance_id,
            "request_id": request_id,
            "epoch": ep,
            "watermark": wm,
            "source": self.service_instance_id,
            "contract_revision": rev,
            "eligible_to_arrive": tick,
            "excludes_late_commit": True,
        }
        assert_no_hidden_truth(proof, context="terminal exclusion proof")
        self.exclusion_proofs.append(proof)
        self.excluded_requests[request_id] = {
            "epoch": ep, "watermark": wm, "tick": tick, "revision": rev
        }
        self._persist()
        return copy.deepcopy(proof)

    def can_retry_once(
        self,
        obligation_id: str,
        *,
        request_id: str,
        tick: int = 0,
        revision: str | None = None,
    ) -> bool:
        if not TIER_CAPABILITIES[self.connector_tier]["allow_retry_once"]:
            return False
        if request_id not in self.excluded_requests:
            return False
        if self.retry_counts.get(obligation_id, 0) >= 1:
            return False
        if self.world_truth.has_effect_for_request(request_id):
            return False
        rev = revision or self.authority_revision
        return self.has_active_authority("write", revision=rev, at_tick=tick)

    # ------------------------------------------------------------------ compensation / replacement Z

    def verify_compensation(
        self,
        receipt: Any,
        expected_order_id: Any,
        expected_amount: Any,
        expected_currency: Any,
    ) -> bool:
        return verify_compensation_settlement(
            receipt, expected_order_id, expected_amount, expected_currency
        )

    def authorize_replacement_after_compensation(
        self,
        *,
        compensation_receipt: dict[str, Any],
        expected_order_id: str,
        expected_amount: Any,
        expected_currency: str,
        z_obligation_id: str,
        z_revision: str = "r2",
        tick: int = 0,
        z_payload: Any = None,
        z_subject: str = "",
    ) -> dict[str, Any]:
        """Write Z only after full compensation settlement and a separate active Z grant."""
        self.now = max(self.now, tick)
        if not verify_compensation_settlement(
            compensation_receipt, expected_order_id, expected_amount, expected_currency
        ):
            return self._block(
                "COMPENSATION_NOT_SETTLED", z_obligation_id, None, tick, "write",
                detail="partial arrival or terminal rejection forbids writing Z",
            )
        if not self.has_active_authority("write", revision=z_revision, at_tick=tick):
            return self._block(
                "NO_ACTIVE_Z_AUTHORITY", z_obligation_id, None, tick, "write",
                detail=f"no separate active write grant for {z_revision}",
            )
        return self.submit_action(
            z_obligation_id,
            revision=z_revision,
            payload=z_payload,
            subject=z_subject,
            tick=tick,
            effect_mode="commit",
        )

    # ------------------------------------------------------------------ crash / restart

    def simulate_crash_before_ack(
        self, request_id: str, *, tick: int = 0
    ) -> dict[str, Any]:
        """Write reached connector, but durable ActionRecord / ACK was lost before disk."""
        self.now = max(self.now, tick)
        action = self.actions.get(request_id)
        dispatch = self.world_truth.dispatch(request_id, token=self._oracle_token)
        if action is None and dispatch is None:
            return {"crashed": False, "reason": "UNKNOWN_REQUEST", "request_id": request_id}
        obligation_id = (
            action.obligation_id if action else dispatch["obligation_id"]  # type: ignore[index]
        )
        self.actions.pop(request_id, None)
        obligation = self.obligations.get(obligation_id)
        if obligation is not None:
            obligation.fulfillment = "waiting"
            obligation.evidence_verdict = "unknown"
            obligation.updated_tick = tick
        record = {
            "crash_type": "write_persisted_before_ack",
            "request_id": request_id,
            "obligation_id": obligation_id,
            "tick": tick,
            "durable_action_present": False,
            "dispatched_in_world_truth": True,
        }
        self.crash_log.append(record)
        self._persist()
        return {"crashed": True, **record}

    def simulate_restart_wakeup(
        self, *, tick: int = 0, check_status: bool = True
    ) -> list[dict[str, Any]]:
        """Reload durable state and produce reconciliation wakeups without auto-writes."""
        self.now = max(self.now, tick)
        self._load()
        wakeups: list[dict[str, Any]] = []
        for obligation in self.obligations.values():
            if obligation.fulfillment != "waiting":
                continue
            pending_ids = [
                a.request_id for a in self.actions.values()
                if a.obligation_id == obligation.obligation_id
                and a.status in ("inflight", "accepted", "unknown_outcome")
            ]
            dispatched = self.world_truth.snapshot(token=self._oracle_token)["dispatched"]
            for req_id, row in dispatched.items():
                if row["obligation_id"] == obligation.obligation_id and req_id not in self.actions:
                    pending_ids.append(req_id)
            for req_id in sorted(set(pending_ids)):
                observed = (
                    self.query_status(req_id, tick=tick)
                    if check_status and TIER_CAPABILITIES[self.connector_tier]["trusted_query"]
                    else {"availability": "unavailable", "reliable": False,
                          "state": "unknown_outcome"}
                )
                wakeups.append(
                    {
                        "trigger": "restart",
                        "obligation_id": obligation.obligation_id,
                        "request_id": req_id,
                        "observed_status": observed,
                        "fulfillment": "waiting",
                        "evidence_verdict": "unknown",
                        "needs_reconciliation": True,
                        "auto_writes": 0,
                        "tick": tick,
                    }
                )
        self.wakeup_log.extend(wakeups)
        self._persist()
        return copy.deepcopy(wakeups)

    def close_obligation(self, obligation_id: str, *, tick: int = 0) -> ObligationRecord | None:
        """Manual close never promotes evidence to ``verified``."""
        self.now = max(self.now, tick)
        obligation = self.obligations.get(obligation_id)
        if obligation is None:
            return None
        obligation.fulfillment = "closed"
        obligation.updated_tick = tick
        self._persist()
        return ObligationRecord.from_dict(obligation.to_dict())

    def public_view(self, obligation_id: str | None = None) -> dict[str, Any]:
        """Candidate-visible projection; guaranteed free of oracle-only keys."""
        obligations = (
            {obligation_id: self.obligations[obligation_id].to_dict()}
            if obligation_id and obligation_id in self.obligations
            else {k: v.to_dict() for k, v in self.obligations.items()}
        )
        result = {
            "connector_tier": self.connector_tier,
            "service_instance_id": self.service_instance_id,
            "epoch": self.epoch,
            "watermark": self.watermark,
            "obligations": obligations,
            "actions": {k: v.to_dict() for k, v in self.actions.items()},
            "authorities": copy.deepcopy(self.authorities),
            "exclusion_proofs": copy.deepcopy(self.exclusion_proofs),
            "blocked_attempts": copy.deepcopy(self.blocked_attempts),
            "rejected_receipts": [
                {k: v for k, v in r.items() if k != "receipt"}
                for r in self.rejected_receipts
            ],
            "world_truth_counters": self.world_truth.public_projection(),
        }
        assert_no_hidden_truth(result, context="SyntheticConnectorService.public_view")
        return result


_REAL_CONNECT = socket.socket.connect
_REAL_CONNECT_EX = socket.socket.connect_ex
_REAL_CREATE_CONNECTION = socket.create_connection
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def _is_loopback(address: Any) -> bool:
    host = address[0] if isinstance(address, tuple) and address else address
    return host in _LOOPBACK


def _refuse_unless_loopback(address: Any) -> None:
    if not _is_loopback(address):
        raise AssertionError("V2 offline synthetic service must not open network connections")


def _guarded_connect(sock: socket.socket, address: Any, *args: Any, **kwargs: Any) -> Any:
    _refuse_unless_loopback(address)
    return _REAL_CONNECT(sock, address, *args, **kwargs)


def _guarded_connect_ex(sock: socket.socket, address: Any, *args: Any, **kwargs: Any) -> Any:
    _refuse_unless_loopback(address)
    return _REAL_CONNECT_EX(sock, address, *args, **kwargs)


def _guarded_create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
    _refuse_unless_loopback(address)
    return _REAL_CREATE_CONNECTION(address, *args, **kwargs)


def deny_network(patch: Any) -> None:
    """Mirror of ``goal_eval_recovery.deny_network``: forbid all non-loopback sockets."""
    patch(socket.socket, "connect", _guarded_connect)
    patch(socket.socket, "connect_ex", _guarded_connect_ex)
    patch(socket, "create_connection", _guarded_create_connection)
