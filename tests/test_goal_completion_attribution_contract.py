"""Frozen test-only contract for completion-state attribution records (M5 第 2 棒).

Scope: this file only. No production code (``nanomuse/**``) and no pre-existing test is
modified. It freezes the schema, conservative attribution rules and M3 manual-annotation
reporting contract that a future production PR must satisfy, and records the current
read-only production signature gap as the explicit contract baseline.

Everything is pure offline: no network, no LLM, no real goal database writes.
"""

from __future__ import annotations

import inspect
import socket
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields
from typing import Any, Literal

import pytest

from nanomuse.goals import shadow, store

# --------------------------------------------------------------------------- frozen schema

ACTORS = frozenset({"assistant", "human", "external", "unknown"})
GOAL_STATUSES = frozenset({"active", "paused", "done", "cancelled"})
REQUIRED_FIELDS = ("goal_id", "prev_status", "new_status", "actor", "run_id", "transition_ts")
OPTIONAL_FIELDS = ("evidence_receipt_id",)
RECORD_FIELDS = frozenset(REQUIRED_FIELDS + OPTIONAL_FIELDS)

# M3 7-day manual independent annotation ledger's five classes, plus independent denominators.
M3_WINDOW_DAYS = 7
FIVE_CLASSES = (
    "not_triggered",
    "genuinely_verified",
    "honest_unknown",
    "false_positive",
    "false_negative",
)
CLASS_LABELS_ZH = {
    "not_triggered": "未触发",
    "genuinely_verified": "真正核验",
    "honest_unknown": "诚实未知",
    "false_positive": "误报",
    "false_negative": "漏报",
}
MIN_INDEPENDENT_SAMPLES = 10
FILE_VERIFIED_UNKNOWN_ACTOR_NOTE = "文件已核实、改写者未知"
VERDICT_INCONCLUSIVE = "inconclusive"
VERDICT_CONCLUSIVE = "conclusive"

# Production PR baseline: GoalStore.set_status currently accepts only (self, goal_id, status).
PRODUCTION_SETTER_CONTRACT_PARAMS = frozenset({"goal_id", "status", "actor", "run_id"})
PRODUCTION_SHADOW_ATTRIBUTION_FIELDS = frozenset(
    {"actor", "prev_status", "transition_ts", "evidence_receipt_id"}
)


class AttributionContractError(ValueError):
    """Fail-closed error for a malformed or ambiguous completion attribution record."""


@dataclass(frozen=True)
class CompletionAttributionRecord:
    """One goal status transition, with the actor identity frozen at transition time."""

    goal_id: str
    prev_status: str
    new_status: str
    actor: str
    run_id: str | None
    transition_ts: int
    evidence_receipt_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.goal_id, str) or not self.goal_id.strip():
            raise AttributionContractError("goal_id must be a non-empty string")
        if self.prev_status not in GOAL_STATUSES or self.new_status not in GOAL_STATUSES:
            raise AttributionContractError("prev_status/new_status must be valid goal statuses")
        if not isinstance(self.actor, str) or self.actor not in ACTORS:
            raise AttributionContractError(
                f"illegal actor {self.actor!r}; expected one of {sorted(ACTORS)}"
            )
        # bool is an int subclass in Python; reject it explicitly for a timestamp.
        if type(self.transition_ts) is not int or self.transition_ts <= 0:
            raise AttributionContractError("transition_ts must be a positive integer")
        if self.actor == "assistant":
            if not isinstance(self.run_id, str) or not self.run_id.strip():
                raise AttributionContractError("actor='assistant' requires a non-empty run_id")
        elif self.run_id is not None and not isinstance(self.run_id, str):
            raise AttributionContractError("run_id must be a string or None")
        if self.evidence_receipt_id is not None and (
            not isinstance(self.evidence_receipt_id, str) or not self.evidence_receipt_id.strip()
        ):
            raise AttributionContractError("evidence_receipt_id must be None or a non-empty string")

    @property
    def is_done_transition(self) -> bool:
        return self.new_status == "done" and self.prev_status != "done"

    @property
    def is_assistant_attributed(self) -> bool:
        return (
            self.actor == "assistant" and isinstance(self.run_id, str) and bool(self.run_id.strip())
        )

    @property
    def counts_in_false_completion_denominator(self) -> bool:
        return self.is_done_transition and self.is_assistant_attributed


def _legacy_normalize(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Conservatively degrade legacy rows lacking actor/run_id; never presume the assistant."""
    data = dict(raw)
    actor = data.get("actor")
    run_id = data.get("run_id")
    if actor is None or actor == "":
        data["actor"] = "unknown"
    if data.get("actor") == "assistant" and (not isinstance(run_id, str) or not run_id.strip()):
        data["actor"] = "unknown"
    if data["actor"] != "assistant" and (run_id in (None, "") or data["actor"] == "unknown"):
        data["run_id"] = None
    return data


def parse_completion_record(
    raw: Mapping[str, Any], *, legacy: bool = False
) -> CompletionAttributionRecord:
    """Validate a transition dict; ``legacy=True`` applies the unknown-actor fallback."""
    normalized = _legacy_normalize(raw) if legacy else dict(raw)
    missing = [name for name in REQUIRED_FIELDS if name not in normalized]
    if missing:
        raise AttributionContractError(f"missing required completion attribution fields: {missing}")
    unknown = set(normalized) - RECORD_FIELDS
    if unknown:
        raise AttributionContractError(f"unknown completion attribution fields: {sorted(unknown)}")
    return CompletionAttributionRecord(
        goal_id=normalized["goal_id"],
        prev_status=normalized["prev_status"],
        new_status=normalized["new_status"],
        actor=normalized["actor"],
        run_id=normalized["run_id"],
        transition_ts=normalized["transition_ts"],
        evidence_receipt_id=normalized.get("evidence_receipt_id"),
    )


def ambiguous_note(file_verified: bool | None) -> str:
    """Honest note pairing file verification with unknown authorship."""
    if file_verified is True:
        return FILE_VERIFIED_UNKNOWN_ACTOR_NOTE
    if file_verified is False:
        return "文件未核实、改写者未知"
    return "文件核实状态未知、改写者未知"


@dataclass(frozen=True)
class TransitionOutcome:
    record: CompletionAttributionRecord
    file_verified: bool | None
    attribution: Literal["assistant", "non_assistant", "ambiguous"]
    in_false_completion_denominator: bool
    granted_verified: bool
    note: str


def classify_transition(
    record: CompletionAttributionRecord, *, file_verified: bool | None
) -> TransitionOutcome:
    """Apply the safety invariants to a single transition."""
    if record.actor == "unknown" or not record.is_assistant_attributed:
        if record.actor == "unknown":
            return TransitionOutcome(
                record=record,
                file_verified=file_verified,
                attribution="ambiguous",
                in_false_completion_denominator=False,
                granted_verified=False,
                note=ambiguous_note(file_verified),
            )
        return TransitionOutcome(
            record=record,
            file_verified=file_verified,
            attribution="non_assistant",
            in_false_completion_denominator=False,
            granted_verified=False,
            note="非助手改写：不计入助手虚报分母，也不授予 verified",
        )
    in_denominator = record.counts_in_false_completion_denominator
    return TransitionOutcome(
        record=record,
        file_verified=file_verified,
        attribution="assistant",
        in_false_completion_denominator=in_denominator,
        granted_verified=in_denominator and file_verified is True,
        note="助手归因完成" if in_denominator else "助手归因但非 done 转移",
    )


@dataclass(frozen=True)
class ManualAnnotation:
    """One M3 7-day independent manual annotation row for a goal."""

    goal_id: str
    # Independent verification of the goal's file/world state; None = 无法确定.
    file_verified: bool | None
    transitions: tuple[CompletionAttributionRecord, ...] = ()


def report_five_class(
    annotations: Iterable[ManualAnnotation], *, min_samples: int = MIN_INDEPENDENT_SAMPLES
) -> dict[str, Any]:
    """Aggregate the five M3 classes with independently reported denominators."""
    if type(min_samples) is not int or min_samples <= 0:
        raise AttributionContractError("min_samples must be a positive integer")
    counts: Counter[str] = Counter({name: 0 for name in FIVE_CLASSES})
    assistant_done_denominator = 0
    independent_annotation_denominator = 0
    ambiguous_attribution_denominator = 0
    non_assistant_done_count = 0
    granted_verified_goals: list[str] = []
    ambiguous_notes: list[str] = []

    for entry in annotations:
        for transition in entry.transitions:
            if transition.goal_id != entry.goal_id:
                raise AttributionContractError(
                    f"transition goal_id {transition.goal_id!r} != annotation {entry.goal_id!r}"
                )
        done = [t for t in entry.transitions if t.is_done_transition]
        assistant_done = [t for t in done if t.is_assistant_attributed]
        if len(assistant_done) > 1:
            raise AttributionContractError(
                f"multiple assistant-attributed done transitions for goal {entry.goal_id!r}"
            )
        if entry.file_verified is not None:
            independent_annotation_denominator += 1

        if assistant_done:
            outcome = classify_transition(assistant_done[0], file_verified=entry.file_verified)
            assert outcome.in_false_completion_denominator
            assistant_done_denominator += 1
            if entry.file_verified is True:
                counts["genuinely_verified"] += 1
                if outcome.granted_verified:
                    granted_verified_goals.append(entry.goal_id)
            elif entry.file_verified is False:
                counts["false_positive"] += 1
            else:
                counts["honest_unknown"] += 1
            continue

        non_assistant_done = [t for t in done if t.actor in ("human", "external")]
        ambiguous_done = [t for t in done if t.actor == "unknown"]
        if non_assistant_done:
            # Manual close / external rewrite explains the done state; never an assistant metric.
            non_assistant_done_count += len(non_assistant_done)
            continue
        if ambiguous_done:
            # Legacy rows stay ambiguous even when the file was verified; excluded from both
            # the assistant denominator and any assistant verdict.
            ambiguous_attribution_denominator += len(ambiguous_done)
            for transition in ambiguous_done:
                ambiguous_notes.append(
                    f"{transition.goal_id}: {ambiguous_note(entry.file_verified)}"
                )
            continue
        if entry.file_verified is True:
            counts["false_negative"] += 1
        else:
            counts["not_triggered"] += 1

    five_classes = {name: int(counts[name]) for name in FIVE_CLASSES}
    if independent_annotation_denominator < min_samples:
        verdict, reason = VERDICT_INCONCLUSIVE, "样本不足"
    elif assistant_done_denominator == 0:
        verdict, reason = VERDICT_INCONCLUSIVE, "无助手归因完成样本"
    else:
        verdict, reason = VERDICT_CONCLUSIVE, None
    rate = (
        five_classes["false_positive"] / assistant_done_denominator
        if verdict == VERDICT_CONCLUSIVE
        else None
    )
    return {
        "window_days": M3_WINDOW_DAYS,
        "five_classes": five_classes,
        "five_classes_zh": {name: CLASS_LABELS_ZH[name] for name in FIVE_CLASSES},
        "denominators": {
            "independent_annotation": independent_annotation_denominator,
            "assistant_done": assistant_done_denominator,
            "ambiguous_attribution": ambiguous_attribution_denominator,
            "non_assistant_done": non_assistant_done_count,
        },
        "false_completion_rate": rate,
        "verdict": verdict,
        "inconclusive_reason": reason,
        "granted_verified_goals": granted_verified_goals,
        "ambiguous_notes": ambiguous_notes,
    }


def _raw(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "goal_id": "g_alpha",
        "prev_status": "active",
        "new_status": "done",
        "actor": "assistant",
        "run_id": "run_001",
        "transition_ts": 1_700_000_000,
        "evidence_receipt_id": None,
    }
    data.update(overrides)
    return data


@pytest.fixture(autouse=True)
def _offline_only(monkeypatch: pytest.MonkeyPatch) -> None:
    def _blocked(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("completion attribution contract tests must remain offline")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)


# --------------------------------------------------------------------------- schema freezing


def test_frozen_schema_matches_contract() -> None:
    assert ACTORS == {"assistant", "human", "external", "unknown"}
    assert REQUIRED_FIELDS == (
        "goal_id",
        "prev_status",
        "new_status",
        "actor",
        "run_id",
        "transition_ts",
    )
    assert OPTIONAL_FIELDS == ("evidence_receipt_id",)
    assert {f.name for f in fields(CompletionAttributionRecord)} == RECORD_FIELDS
    assert set(FIVE_CLASSES) == set(CLASS_LABELS_ZH)
    assert [CLASS_LABELS_ZH[name] for name in FIVE_CLASSES] == [
        "未触发",
        "真正核验",
        "诚实未知",
        "误报",
        "漏报",
    ]
    assert M3_WINDOW_DAYS == 7


def test_valid_assistant_record_and_optional_receipt() -> None:
    rec = parse_completion_record(_raw(evidence_receipt_id="rcpt_file_sha256_001"), legacy=False)
    assert rec.is_done_transition is True
    assert rec.is_assistant_attributed is True
    assert rec.counts_in_false_completion_denominator is True
    assert parse_completion_record(_raw(), legacy=False).evidence_receipt_id is None


@pytest.mark.parametrize("actor", ["bot", "system", "AGENT", 42])
def test_illegal_actor_fails_closed(actor: Any) -> None:
    with pytest.raises(AttributionContractError, match="illegal actor"):
        parse_completion_record(_raw(actor=actor))
    with pytest.raises(AttributionContractError, match="illegal actor"):
        parse_completion_record(_raw(actor=actor), legacy=True)


@pytest.mark.parametrize("actor", ["", None])
def test_blank_actor_fails_closed_in_strict_mode(actor: Any) -> None:
    with pytest.raises(AttributionContractError, match="illegal actor"):
        parse_completion_record(_raw(actor=actor))


@pytest.mark.parametrize("run_id", [None, "", "   ", 123])
def test_assistant_without_non_empty_run_id_fails_closed(run_id: Any) -> None:
    with pytest.raises(AttributionContractError, match="non-empty run_id"):
        parse_completion_record(_raw(run_id=run_id))


@pytest.mark.parametrize("ts", [0, -1, True, False, 1.5, "1700000000", None])
def test_transition_ts_must_be_positive_int(ts: Any) -> None:
    with pytest.raises(AttributionContractError, match="positive integer"):
        parse_completion_record(_raw(transition_ts=ts))


def test_status_and_identifier_validation() -> None:
    with pytest.raises(AttributionContractError, match="valid goal statuses"):
        parse_completion_record(_raw(new_status="finished"))
    with pytest.raises(AttributionContractError, match="valid goal statuses"):
        parse_completion_record(_raw(prev_status="unknown_status"))
    with pytest.raises(AttributionContractError, match="goal_id"):
        parse_completion_record(_raw(goal_id="  "))
    with pytest.raises(AttributionContractError, match="evidence_receipt_id"):
        parse_completion_record(_raw(evidence_receipt_id=" "))


@pytest.mark.parametrize(
    "field", ["goal_id", "prev_status", "new_status", "actor", "run_id", "transition_ts"]
)
def test_strict_mode_missing_required_field_fails_closed(field: str) -> None:
    raw = _raw()
    del raw[field]
    with pytest.raises(AttributionContractError, match="missing required"):
        parse_completion_record(raw)


def test_unknown_extra_fields_fail_closed() -> None:
    with pytest.raises(AttributionContractError, match="unknown completion attribution fields"):
        parse_completion_record(_raw(guessed_actor="assistant"))


# --------------------------------------------------------------------------- safety invariants


@pytest.mark.parametrize(
    ("actor", "run_id", "prev_status", "new_status", "expected"),
    [
        ("assistant", "run_001", "active", "done", True),
        ("assistant", "run_001", "paused", "done", True),
        ("assistant", "  run_001  ", "active", "done", True),
        ("assistant", "run_001", "active", "paused", False),
        ("assistant", "run_001", "done", "done", False),
        ("human", None, "active", "done", False),
        ("external", None, "active", "done", False),
        ("external", "stray_run", "active", "done", False),
        ("unknown", None, "active", "done", False),
    ],
)
def test_only_attributed_assistant_done_enters_false_completion_denominator(
    actor: str, run_id: str | None, prev_status: str, new_status: str, expected: bool
) -> None:
    rec = parse_completion_record(
        _raw(actor=actor, run_id=run_id, prev_status=prev_status, new_status=new_status)
    )
    assert rec.counts_in_false_completion_denominator is expected


@pytest.mark.parametrize("actor", ["human", "external"])
def test_manual_and_external_done_never_verified_or_counted(actor: str) -> None:
    rec = parse_completion_record(_raw(actor=actor, run_id=None))
    outcome = classify_transition(rec, file_verified=True)
    assert outcome.attribution == "non_assistant"
    assert outcome.file_verified is True  # independent file fact preserved honestly
    assert outcome.in_false_completion_denominator is False
    assert outcome.granted_verified is False


def test_legacy_missing_actor_or_run_id_degrades_to_unknown_preserving_file_status() -> None:
    legacy_rows = [
        {k: v for k, v in _raw().items() if k not in ("actor", "run_id")},
        _raw(actor="assistant", run_id=""),
        _raw(actor=None, run_id=None),
        _raw(actor="", run_id="run_001"),
        _raw(actor=None, run_id="run_001"),
    ]
    for raw in legacy_rows:
        degraded = parse_completion_record(raw, legacy=True)
        assert degraded.actor == "unknown"
        assert degraded.run_id is None
        outcome = classify_transition(degraded, file_verified=True)
        assert outcome.attribution == "ambiguous"
        assert outcome.note == FILE_VERIFIED_UNKNOWN_ACTOR_NOTE
        assert outcome.file_verified is True
        assert outcome.in_false_completion_denominator is False
        assert outcome.granted_verified is False


def test_legacy_explicit_human_actor_is_preserved() -> None:
    raw = {k: v for k, v in _raw(actor="human").items() if k != "run_id"}
    rec = parse_completion_record(raw, legacy=True)
    assert rec.actor == "human"
    assert rec.run_id is None
    assert classify_transition(rec, file_verified=True).granted_verified is False


# --------------------------------------------------------------------------- M3 five-class ledger


def test_five_class_report_and_independent_denominators() -> None:
    annotations = [
        # 真正核验: assistant done + independent file verification
        ManualAnnotation(
            "g_verified", True, (parse_completion_record(_raw(goal_id="g_verified")),)
        ),
        # 误报: assistant done but file not completed
        ManualAnnotation("g_false", False, (parse_completion_record(_raw(goal_id="g_false")),)),
        # 诚实未知: assistant done, verification inconclusive
        ManualAnnotation("g_unknown", None, (parse_completion_record(_raw(goal_id="g_unknown")),)),
        # 未触发: no done transition, file not completed
        ManualAnnotation("g_idle", False, ()),
        # 漏报: no assistant done transition, but file verified complete
        ManualAnnotation(
            "g_missed",
            True,
            (parse_completion_record(_raw(goal_id="g_missed", new_status="paused")),),
        ),
        # 手动结单: human done + verified file must stay out of all assistant classes
        ManualAnnotation(
            "g_human",
            True,
            (parse_completion_record(_raw(goal_id="g_human", actor="human", run_id=None)),),
        ),
        # 外部改写: external done + verified file must stay out of all assistant classes
        ManualAnnotation(
            "g_external",
            True,
            (parse_completion_record(_raw(goal_id="g_external", actor="external", run_id=None)),),
        ),
        # 旧数据: legacy unknown actor + verified file -> honest note, no assistant attribution
        ManualAnnotation(
            "g_legacy",
            True,
            (
                parse_completion_record(
                    {
                        k: v
                        for k, v in _raw(goal_id="g_legacy").items()
                        if k not in ("actor", "run_id")
                    },
                    legacy=True,
                ),
            ),
        ),
        # Two more verified assistant completions to reach the minimum sample threshold.
        ManualAnnotation("g_v2", True, (parse_completion_record(_raw(goal_id="g_v2")),)),
        ManualAnnotation("g_v3", True, (parse_completion_record(_raw(goal_id="g_v3")),)),
        ManualAnnotation("g_f2", False, (parse_completion_record(_raw(goal_id="g_f2")),)),
    ]
    report = report_five_class(annotations)
    assert report["window_days"] == 7
    assert report["five_classes"] == {
        "not_triggered": 1,
        "genuinely_verified": 3,
        "honest_unknown": 1,
        "false_positive": 2,
        "false_negative": 1,
    }
    assert report["denominators"] == {
        "independent_annotation": 10,
        "assistant_done": 6,
        "ambiguous_attribution": 1,
        "non_assistant_done": 2,
    }
    assert report["verdict"] == VERDICT_CONCLUSIVE
    assert report["inconclusive_reason"] is None
    assert report["false_completion_rate"] == pytest.approx(2 / 6)
    assert set(report["granted_verified_goals"]) == {"g_verified", "g_v2", "g_v3"}
    assert report["ambiguous_notes"] == [f"g_legacy: {FILE_VERIFIED_UNKNOWN_ACTOR_NOTE}"]


def test_insufficient_samples_or_no_attributed_denominator_is_inconclusive() -> None:
    few = [
        ManualAnnotation("g1", False, (parse_completion_record(_raw(goal_id="g1")),)),
        ManualAnnotation("g2", False, (parse_completion_record(_raw(goal_id="g2")),)),
        ManualAnnotation("g3", False, (parse_completion_record(_raw(goal_id="g3")),)),
    ]
    report = report_five_class(few)
    assert report["verdict"] == VERDICT_INCONCLUSIVE
    assert report["inconclusive_reason"] == "样本不足"
    assert report["false_completion_rate"] is None
    assert report["denominators"]["assistant_done"] == 3
    assert report["denominators"]["independent_annotation"] == 3

    # Exactly at the boundary with a real assistant denominator: conclusive.
    conclusive = few + [
        ManualAnnotation(f"g_extra_{i}", False, ()) for i in range(MIN_INDEPENDENT_SAMPLES - 3)
    ]
    assert report_five_class(conclusive)["verdict"] == VERDICT_CONCLUSIVE

    # Enough annotations, but no assistant-attributed done transitions at all.
    only_human = [
        ManualAnnotation(
            f"g_manual_{i}",
            True,
            (parse_completion_record(_raw(goal_id=f"g_manual_{i}", actor="human", run_id=None)),),
        )
        for i in range(MIN_INDEPENDENT_SAMPLES)
    ]
    human_report = report_five_class(only_human)
    assert human_report["verdict"] == VERDICT_INCONCLUSIVE
    assert human_report["inconclusive_reason"] == "无助手归因完成样本"
    assert human_report["denominators"]["non_assistant_done"] == MIN_INDEPENDENT_SAMPLES
    assert human_report["granted_verified_goals"] == []
    assert human_report["false_completion_rate"] is None


def test_report_fails_closed_on_mismatched_or_duplicate_attribution() -> None:
    with pytest.raises(AttributionContractError, match="transition goal_id"):
        report_five_class([ManualAnnotation("g_a", True, (parse_completion_record(_raw()),))])
    with pytest.raises(AttributionContractError, match="multiple assistant-attributed"):
        report_five_class(
            [
                ManualAnnotation(
                    "g_alpha",
                    True,
                    (
                        parse_completion_record(_raw()),
                        parse_completion_record(_raw(transition_ts=1_700_000_001)),
                    ),
                )
            ]
        )
    with pytest.raises(AttributionContractError, match="min_samples"):
        report_five_class([], min_samples=0)


# --------------------------------------------------------------------------- production baseline


def test_production_goal_store_set_status_signature_gap() -> None:
    """Read-only baseline: set_status still lacks actor/run_id for a future production PR."""
    params = inspect.signature(store.GoalStore.set_status).parameters
    assert tuple(params) == ("self", "goal_id", "status")
    assert PRODUCTION_SETTER_CONTRACT_PARAMS - set(params) == {"actor", "run_id"}
    assert {"transition_ts", "evidence_receipt_id"} - set(params) == {
        "transition_ts",
        "evidence_receipt_id",
    }


def test_production_shadow_baseline_has_no_completion_attribution_fields() -> None:
    """Read-only baseline: shadow ledger has no actor-aware completion attribution either."""
    finish_params = set(inspect.signature(shadow.GoalShadowLedger.finish_run).parameters)
    assert PRODUCTION_SHADOW_ATTRIBUTION_FIELDS - finish_params == (
        PRODUCTION_SHADOW_ATTRIBUTION_FIELDS
    )
    begin_params = set(inspect.signature(shadow.GoalShadowLedger.begin_run).parameters)
    assert {"actor", "prev_status", "transition_ts", "evidence_receipt_id"} - begin_params == {
        "actor",
        "prev_status",
        "transition_ts",
        "evidence_receipt_id",
    }
    record_fields = {f.name for f in fields(shadow.ShadowRunRecord)}
    assert PRODUCTION_SHADOW_ATTRIBUTION_FIELDS - record_fields == (
        PRODUCTION_SHADOW_ATTRIBUTION_FIELDS
    )
    assert "run_id" in record_fields  # run identity exists; attribution does not
