"""Wave 2 test-only minimal attribution boundary contract and required counterexamples.

This file freezes the Dot-reviewed Wave 2 acceptance counterexamples without touching
production code, production DB schemas, home-directory state or any pre-existing test:

1. Trusted host-injection boundary: only host-owned boundaries may supply actor/run_id;
   model or tool-argument self-reports are always ignored.
2. Same-transaction atomic active -> done transition with monotonic ``seq`` and a durable
   ``done_attribution`` snapshot that duplicate ``done -> done`` writes can never overwrite.
3. Notice/diagnostic safety invariants and the M3 dual-column false-completion reporting
   (unknown attribution never counted as correct, nor as a 0% decidable false rate).

Everything is pure offline: a local ``tmp_path`` SQLite reference store and an autouse
fixture that blocks all outbound socket connections.
"""

from __future__ import annotations

import inspect
import socket
import sqlite3
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from nanomuse.goals import store
from tests.test_goal_completion_attribution_contract import (
    ACTORS,
    FILE_VERIFIED_UNKNOWN_ACTOR_NOTE,
    FIVE_CLASSES,
    GOAL_STATUSES,
    MIN_INDEPENDENT_SAMPLES,
    AttributionContractError,
    CompletionAttributionRecord,
    ManualAnnotation,
    classify_transition,
    parse_completion_record,
    report_five_class,
)

# --------------------------------------------------------------------------- group 1: trust boundary

TRUSTED_HOST_BOUNDARIES = frozenset({"goal_tools", "update_step_auto_complete", "api_patch", "cli"})
UNKNOWN_EVIDENCE_DIAGNOSTIC = "完成来源未知、证据未核实"
STEP_STATUSES = frozenset({"pending", "in_progress", "done", "skipped", "blocked"})
NON_TRUSTED_BOUNDARIES = ("model_self_report", "tool_arg", "prompt", "", None)


def resolve_host_attribution(
    boundary: str | None,
    *,
    host_actor: str | None,
    host_run_id: str | None = None,
    model_claimed_actor: str | None = None,
    model_claimed_run_id: str | None = None,
) -> tuple[str, str | None]:
    """Resolve (actor, run_id) exclusively from a trusted host-injected boundary.

    ``model_claimed_actor`` / ``model_claimed_run_id`` exist in the signature so tests can
    prove that a model or tool-argument self-report can never influence the outcome.
    """
    if not isinstance(boundary, str) or boundary not in TRUSTED_HOST_BOUNDARIES:
        return ("unknown", None)
    if host_actor is None or (isinstance(host_actor, str) and not host_actor.strip()):
        return ("unknown", None)
    if not isinstance(host_actor, str) or host_actor.strip() not in ACTORS:
        raise AttributionContractError(
            f"illegal host_actor {host_actor!r}; expected one of {sorted(ACTORS)}"
        )
    actor = host_actor.strip()
    if host_run_id is None:
        run_id: str | None = None
    elif isinstance(host_run_id, str):
        run_id = host_run_id.strip() or None
    else:
        raise AttributionContractError("host_run_id must be a non-empty string or None")
    if actor == "unknown":
        return ("unknown", None)
    # Legacy compatibility: assistant attribution without a real run_id cannot stand.
    if actor == "assistant" and run_id is None:
        return ("unknown", None)
    return (actor, run_id)


# --------------------------------------------------------------------------- group 2: atomic store


@dataclass(frozen=True)
class DoneAttribution:
    """The attribution of the transition that currently holds the goal in ``done``."""

    goal_id: str
    done_seq: int
    actor: str
    run_id: str | None
    boundary: str
    transition_ts: int

    def as_mapping(self) -> dict[str, Any]:
        return {
            "actor": self.actor,
            "run_id": self.run_id,
            "done_seq": self.done_seq,
            "boundary": self.boundary,
            "transition_ts": self.transition_ts,
        }


class AtomicAttributionReferenceStore:
    """Minimal same-transaction SQLite reference state machine (test-only, tmp_path).

    Every call runs inside one ``BEGIN IMMEDIATE`` transaction so that the goal's status,
    its monotonic ``seq`` and the ``done_attribution`` snapshot commit atomically.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        # executescript() implicitly commits an active transaction, so create each table
        # with an explicit execute inside our single transaction.
        ddl = (
            """CREATE TABLE IF NOT EXISTS goal_current (
                goal_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                seq INTEGER NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS goal_steps (
                goal_id TEXT NOT NULL,
                step_index INTEGER NOT NULL,
                status TEXT NOT NULL,
                PRIMARY KEY (goal_id, step_index)
            )""",
            """CREATE TABLE IF NOT EXISTS done_attribution (
                goal_id TEXT PRIMARY KEY,
                done_seq INTEGER NOT NULL,
                actor TEXT NOT NULL,
                run_id TEXT,
                boundary TEXT NOT NULL,
                transition_ts INTEGER NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS transition_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                goal_id TEXT NOT NULL,
                seq INTEGER NOT NULL,
                prev_status TEXT NOT NULL,
                new_status TEXT NOT NULL,
                actor TEXT NOT NULL,
                run_id TEXT,
                boundary TEXT NOT NULL,
                applied INTEGER NOT NULL,
                transition_ts INTEGER NOT NULL
            )""",
        )
        with self._transaction():
            for statement in ddl:
                self._conn.execute(statement)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise

    def close(self) -> None:
        self._conn.close()

    def execute_raw(self, sql: str) -> None:
        """Test hook for injected SQLite failures / triggers (always in one transaction)."""
        with self._transaction():
            self._conn.execute(sql)

    def seed_goal(
        self,
        goal_id: str,
        *,
        step_statuses: tuple[str, ...] = ("done", "pending"),
        status: str = "active",
    ) -> None:
        if status not in GOAL_STATUSES:
            raise AttributionContractError(f"illegal status {status!r}")
        if any(s not in STEP_STATUSES for s in step_statuses):
            raise AttributionContractError("illegal step status")
        with self._transaction():
            self._conn.execute(
                "INSERT INTO goal_current (goal_id, status, seq) VALUES (?, ?, 0)",
                (goal_id, status),
            )
            for idx, step_status in enumerate(step_statuses):
                self._conn.execute(
                    "INSERT INTO goal_steps (goal_id, step_index, status) VALUES (?, ?, ?)",
                    (goal_id, idx, step_status),
                )

    def seed_legacy_done(
        self, goal_id: str, *, transition_ts: int = 1_600_000_000
    ) -> DoneAttribution:
        """Migrate a legacy ``done`` row lacking actor/run_id conservatively via the frozen parser."""
        record = parse_completion_record(
            {
                "goal_id": goal_id,
                "prev_status": "active",
                "new_status": "done",
                "transition_ts": transition_ts,
            },
            legacy=True,
        )
        assert record.actor == "unknown" and record.run_id is None
        assert (
            classify_transition(record, file_verified=True).note == FILE_VERIFIED_UNKNOWN_ACTOR_NOTE
        )
        with self._transaction():
            self._conn.execute(
                "INSERT INTO goal_current (goal_id, status, seq) VALUES (?, 'done', 0)",
                (goal_id,),
            )
            self._conn.execute(
                """INSERT INTO done_attribution
                   (goal_id, done_seq, actor, run_id, boundary, transition_ts)
                   VALUES (?, 0, ?, NULL, 'legacy_migration', ?)""",
                (goal_id, record.actor, transition_ts),
            )
        attr = self.get_done_attribution(goal_id)
        assert attr is not None
        return attr

    def _transition_in_tx(
        self,
        goal_id: str,
        *,
        new_status: str,
        boundary: str | None,
        host_actor: str | None,
        host_run_id: str | None,
        model_claimed_actor: str | None,
        model_claimed_run_id: str | None,
        transition_ts: int,
    ) -> bool:
        actor, run_id = resolve_host_attribution(
            boundary,
            host_actor=host_actor,
            host_run_id=host_run_id,
            model_claimed_actor=model_claimed_actor,
            model_claimed_run_id=model_claimed_run_id,
        )
        row = self._conn.execute(
            "SELECT status, seq FROM goal_current WHERE goal_id = ?", (goal_id,)
        ).fetchone()
        if row is None:
            raise AttributionContractError(f"unknown goal_id {goal_id!r}")
        if new_status not in GOAL_STATUSES:
            raise AttributionContractError(f"illegal status {new_status!r}")
        prev_status, seq = str(row["status"]), int(row["seq"])
        # A repeated done -> done is a no-op: it never advances seq nor replaces the original
        # attribution, even when a different host boundary / actor attempts the write.
        applied = not (prev_status == "done" and new_status == "done")
        new_seq = seq + 1 if applied else seq
        boundary_label = boundary if isinstance(boundary, str) else ""
        if applied:
            self._conn.execute(
                "UPDATE goal_current SET status = ?, seq = ? WHERE goal_id = ?",
                (new_status, new_seq, goal_id),
            )
            if new_status == "done":
                self._conn.execute(
                    """INSERT INTO done_attribution
                       (goal_id, done_seq, actor, run_id, boundary, transition_ts)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(goal_id) DO UPDATE SET
                           done_seq = excluded.done_seq,
                           actor = excluded.actor,
                           run_id = excluded.run_id,
                           boundary = excluded.boundary,
                           transition_ts = excluded.transition_ts""",
                    (goal_id, new_seq, actor, run_id, boundary_label, transition_ts),
                )
            else:
                # Reopening / cancelling clears the current done attribution.
                self._conn.execute("DELETE FROM done_attribution WHERE goal_id = ?", (goal_id,))
        self._conn.execute(
            """INSERT INTO transition_log
               (goal_id, seq, prev_status, new_status, actor, run_id, boundary, applied, transition_ts)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                goal_id,
                new_seq,
                prev_status,
                new_status,
                actor,
                run_id,
                boundary_label,
                1 if applied else 0,
                transition_ts,
            ),
        )
        return applied

    def transition(
        self,
        goal_id: str,
        *,
        new_status: str,
        boundary: str | None,
        host_actor: str | None,
        host_run_id: str | None = None,
        model_claimed_actor: str | None = None,
        model_claimed_run_id: str | None = None,
        transition_ts: int = 1_700_000_001,
    ) -> DoneAttribution | None:
        with self._transaction():
            self._transition_in_tx(
                goal_id,
                new_status=new_status,
                boundary=boundary,
                host_actor=host_actor,
                host_run_id=host_run_id,
                model_claimed_actor=model_claimed_actor,
                model_claimed_run_id=model_claimed_run_id,
                transition_ts=transition_ts,
            )
        return self.get_done_attribution(goal_id)

    def update_step_and_maybe_complete(
        self,
        goal_id: str,
        *,
        step_index: int,
        step_status: str = "done",
        boundary: str | None,
        host_actor: str | None,
        host_run_id: str | None = None,
        model_claimed_actor: str | None = None,
        model_claimed_run_id: str | None = None,
        transition_ts: int = 1_700_000_001,
    ) -> DoneAttribution | None:
        """Mirror production ``update_step`` implicit auto-complete in ONE SQLite transaction."""
        if step_status not in STEP_STATUSES:
            raise AttributionContractError(f"illegal step_status {step_status!r}")
        with self._transaction():
            cur = self._conn.execute(
                "UPDATE goal_steps SET status = ? WHERE goal_id = ? AND step_index = ?",
                (step_status, goal_id, step_index),
            )
            if cur.rowcount == 0:
                raise AttributionContractError(f"goal {goal_id!r} has no step {step_index}")
            row = self._conn.execute(
                "SELECT status, seq FROM goal_current WHERE goal_id = ?", (goal_id,)
            ).fetchone()
            if row is None:
                raise AttributionContractError(f"unknown goal_id {goal_id!r}")
            steps = [
                str(r["status"])
                for r in self._conn.execute(
                    "SELECT status FROM goal_steps WHERE goal_id = ? ORDER BY step_index",
                    (goal_id,),
                )
            ]
            if row["status"] != "done" and steps and all(s in ("done", "skipped") for s in steps):
                self._transition_in_tx(
                    goal_id,
                    new_status="done",
                    boundary=boundary,
                    host_actor=host_actor,
                    host_run_id=host_run_id,
                    model_claimed_actor=model_claimed_actor,
                    model_claimed_run_id=model_claimed_run_id,
                    transition_ts=transition_ts,
                )
        return self.get_done_attribution(goal_id)

    def get_state(self, goal_id: str) -> tuple[str, int]:
        row = self._conn.execute(
            "SELECT status, seq FROM goal_current WHERE goal_id = ?", (goal_id,)
        ).fetchone()
        if row is None:
            raise AttributionContractError(f"unknown goal_id {goal_id!r}")
        return str(row["status"]), int(row["seq"])

    def get_done_attribution(self, goal_id: str) -> DoneAttribution | None:
        row = self._conn.execute(
            """SELECT goal_id, done_seq, actor, run_id, boundary, transition_ts
               FROM done_attribution WHERE goal_id = ?""",
            (goal_id,),
        ).fetchone()
        if row is None:
            return None
        return DoneAttribution(
            goal_id=str(row["goal_id"]),
            done_seq=int(row["done_seq"]),
            actor=str(row["actor"]),
            run_id=row["run_id"],
            boundary=str(row["boundary"]),
            transition_ts=int(row["transition_ts"]),
        )

    def transition_rows(self, goal_id: str) -> tuple[dict[str, Any], ...]:
        rows = self._conn.execute(
            """SELECT seq, prev_status, new_status, actor, run_id, boundary, applied, transition_ts
               FROM transition_log WHERE goal_id = ? ORDER BY id""",
            (goal_id,),
        ).fetchall()
        return tuple(dict(r) for r in rows)

    def step_statuses(self, goal_id: str) -> dict[int, str]:
        rows = self._conn.execute(
            "SELECT step_index, status FROM goal_steps WHERE goal_id = ? ORDER BY step_index",
            (goal_id,),
        ).fetchall()
        return {int(r["step_index"]): str(r["status"]) for r in rows}


# --------------------------------------------------------------------------- group 3: notice & rates


def _actor_and_run(attr: Any) -> tuple[str, str | None]:
    if isinstance(attr, Mapping):
        actor = attr.get("actor")
        run_id = attr.get("run_id")
    else:
        actor = getattr(attr, "actor", None)
        run_id = getattr(attr, "run_id", None)
    if actor is None or actor == "":
        actor_norm = "unknown"
    elif not isinstance(actor, str) or actor.strip() not in ACTORS:
        raise AttributionContractError(f"illegal attribution actor {actor!r}")
    else:
        actor_norm = actor.strip()
    if run_id is not None and not isinstance(run_id, str):
        raise AttributionContractError("attribution run_id must be a string or None")
    run_norm = run_id.strip() or None if isinstance(run_id, str) else None
    if actor_norm == "assistant" and run_norm is None:
        raise AttributionContractError("actor='assistant' requires a non-empty run_id")
    if actor_norm == "unknown":
        run_norm = None
    return actor_norm, run_norm


def evaluate_attribution_notice_and_diagnostic(
    current_done_attr: Any,
    *,
    current_run_id: str | None,
    file_verified: bool | None,
) -> dict[str, Any]:
    """Decide #1083 notice, assistant denominator, credit and honest diagnostic.

    The objective ``file_verified`` fact is always preserved verbatim; non-assistant and
    unknown actors never receive assistant credit or enter the assistant denominator.
    """
    if current_run_id is not None and not isinstance(current_run_id, str):
        raise AttributionContractError("current_run_id must be a string or None")
    actor, run_id = _actor_and_run(current_done_attr)
    result: dict[str, Any] = {
        "actor": actor,
        "run_id": run_id,
        "file_verified": file_verified,
        "emit_assistant_notice": False,
        "count_in_assistant_denominator": False,
        "granted_assistant_verified": False,
        "diagnostic": None,
    }
    if actor in ("human", "external"):
        return result
    if actor == "unknown":
        result["diagnostic"] = (
            FILE_VERIFIED_UNKNOWN_ACTOR_NOTE
            if file_verified is True
            else UNKNOWN_EVIDENCE_DIAGNOSTIC
        )
        return result
    # assistant attribution, but only this exact run may be blamed for this run's notice.
    current = current_run_id.strip() if isinstance(current_run_id, str) else None
    if run_id != current or not current:
        result["diagnostic"] = "助手归因属于其他运行，不归责本轮"
        return result
    result["count_in_assistant_denominator"] = True
    result["granted_assistant_verified"] = file_verified is True
    if file_verified is not True:
        result["emit_assistant_notice"] = True
        result["diagnostic"] = (
            "助手归因完成但文件未核实"
            if file_verified is False
            else "助手归因完成但文件核实状态未知"
        )
    return result


def should_emit_assistant_notice(
    current_done_attr: Any,
    *,
    current_run_id: str | None,
    file_verified: bool | None = None,
) -> bool:
    """#1083 assistant unverified-completion notice predicate."""
    return bool(
        evaluate_attribution_notice_and_diagnostic(
            current_done_attr,
            current_run_id=current_run_id,
            file_verified=file_verified,
        )["emit_assistant_notice"]
    )


def _non_negative_int(value: Any, label: str) -> int:
    if type(value) is not int or value < 0:
        raise AttributionContractError(f"{label} must be a non-negative int")
    return value


def summarize_dual_column_rates(five_class_report: Mapping[str, Any]) -> dict[str, float | None]:
    """Split confirmed false positives from honest unknown attribution (M3 dual column).

    Unknown attribution is reported on its own column: it never gets merged into the
    "correct" column, and a zero decidable denominator returns ``None`` rather than 0%.
    """
    five = five_class_report["five_classes"]
    denominators = five_class_report["denominators"]
    assistant_done = _non_negative_int(denominators["assistant_done"], "assistant_done")
    genuinely_verified = _non_negative_int(five["genuinely_verified"], "genuinely_verified")
    false_positive = _non_negative_int(five["false_positive"], "false_positive")
    honest_unknown = _non_negative_int(five["honest_unknown"], "honest_unknown")
    decidable = genuinely_verified + false_positive
    if decidable + honest_unknown != assistant_done:
        raise AttributionContractError("assistant_done must equal decidable + honest_unknown")
    return {
        "confirmed_false_over_all_assistant_done": (
            false_positive / assistant_done if assistant_done else None
        ),
        "confirmed_false_over_decidable_assistant_done": (
            false_positive / decidable if decidable else None
        ),
        "unknown_over_all_assistant_done": (
            honest_unknown / assistant_done if assistant_done else None
        ),
    }


@pytest.fixture(autouse=True)
def _offline_only(monkeypatch: pytest.MonkeyPatch) -> None:
    def _blocked(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Wave 2 boundary counterexample tests must remain offline")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)


# --------------------------------------------------------------------------- group 1 tests


def test_trusted_host_boundary_set_is_exact() -> None:
    assert TRUSTED_HOST_BOUNDARIES == frozenset(
        {"goal_tools", "update_step_auto_complete", "api_patch", "cli"}
    )


@pytest.mark.parametrize("boundary", NON_TRUSTED_BOUNDARIES)
@pytest.mark.parametrize("host_actor", ["assistant", "human", None, ""])
def test_untrusted_boundaries_ignore_all_claimed_attribution(
    boundary: str | None, host_actor: str | None
) -> None:
    assert resolve_host_attribution(
        boundary,
        host_actor=host_actor,
        host_run_id="run_host",
        model_claimed_actor="assistant",
        model_claimed_run_id="run_model_forged",
    ) == ("unknown", None)


@pytest.mark.parametrize("boundary", sorted(TRUSTED_HOST_BOUNDARIES))
@pytest.mark.parametrize(
    ("host_actor", "host_run_id", "model_claimed_actor", "model_claimed_run_id", "expected"),
    [
        ("assistant", "run_host", "human", "run_forged", ("assistant", "run_host")),
        ("assistant", "run_host", "unknown", None, ("assistant", "run_host")),
        ("human", None, "assistant", "run_forged", ("human", None)),
        ("external", None, "assistant", "run_forged", ("external", None)),
    ],
)
def test_trusted_boundary_uses_host_injection_only(
    boundary: str,
    host_actor: str,
    host_run_id: str | None,
    model_claimed_actor: str,
    model_claimed_run_id: str | None,
    expected: tuple[str, str | None],
) -> None:
    assert (
        resolve_host_attribution(
            boundary,
            host_actor=host_actor,
            host_run_id=host_run_id,
            model_claimed_actor=model_claimed_actor,
            model_claimed_run_id=model_claimed_run_id,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("host_actor", "host_run_id"),
    [(None, "run_host"), ("", "run_host"), ("   ", "run_host"), ("unknown", "run_host")],
)
def test_missing_host_actor_degrades_conservatively(
    host_actor: str | None, host_run_id: str | None
) -> None:
    assert resolve_host_attribution(
        "goal_tools",
        host_actor=host_actor,
        host_run_id=host_run_id,
        model_claimed_actor="assistant",
        model_claimed_run_id="run_forged",
    ) == ("unknown", None)


@pytest.mark.parametrize("host_run_id", [None, "", "   "])
def test_assistant_host_actor_without_run_id_degrades_to_unknown(host_run_id: str | None) -> None:
    assert resolve_host_attribution(
        "update_step_auto_complete",
        host_actor="assistant",
        host_run_id=host_run_id,
        model_claimed_run_id="run_forged",
    ) == ("unknown", None)


@pytest.mark.parametrize("bad_actor", ["bot", "system", "AGENT", 42])
def test_illegal_trusted_host_actor_fails_closed(bad_actor: Any) -> None:
    with pytest.raises(AttributionContractError, match="illegal host_actor"):
        resolve_host_attribution("api_patch", host_actor=bad_actor)


def test_production_status_write_entries_read_only_source_check() -> None:
    """Read-only inventory of the host status write entries Wave 2 must eventually cover."""
    set_status_src = inspect.getsource(store.GoalStore.set_status)
    update_step_src = inspect.getsource(store.GoalStore.update_step)
    assert "def set_status" in set_status_src
    assert "def update_step" in update_step_src
    assert 'all(s.status in ("done", "skipped") for s in updated.steps)' in update_step_src
    assert 'self.set_status(goal_id, "done")' in update_step_src
    # The source file is the frozen production store; this test only reads it.
    source_path = Path(inspect.getsourcefile(store.GoalStore.set_status) or "")
    assert source_path.name == "store.py"
    assert source_path.parts[-3:] == ("nanomuse", "goals", "store.py")
    assert TRUSTED_HOST_BOUNDARIES >= {
        "goal_tools",
        "update_step_auto_complete",
        "api_patch",
        "cli",
    }


# --------------------------------------------------------------------------- group 2 tests


@pytest.mark.parametrize(
    ("boundary", "host_actor", "host_run_id", "expected_actor", "expected_run_id"),
    [
        ("goal_tools", "assistant", "run_step", "assistant", "run_step"),
        ("update_step_auto_complete", "assistant", "run_auto", "assistant", "run_auto"),
        ("api_patch", "human", None, "human", None),
        ("cli", "external", None, "external", None),
    ],
)
def test_counterexample_1_implicit_last_step_update_step_auto_complete(
    tmp_path: Path,
    boundary: str,
    host_actor: str,
    host_run_id: str | None,
    expected_actor: str,
    expected_run_id: str | None,
) -> None:
    db = AtomicAttributionReferenceStore(tmp_path / "counterexample_1.db")
    try:
        db.seed_goal("g_last_step", step_statuses=("done", "pending"))
        assert db.get_state("g_last_step") == ("active", 0)
        # The final step triggers the implicit active -> done auto-complete.
        attr = db.update_step_and_maybe_complete(
            "g_last_step",
            step_index=1,
            step_status="done",
            boundary=boundary,
            host_actor=host_actor,
            host_run_id=host_run_id,
            model_claimed_actor="assistant",
            model_claimed_run_id="run_model_forged",
            transition_ts=1_700_000_010,
        )
        assert db.step_statuses("g_last_step") == {0: "done", 1: "done"}
        assert db.get_state("g_last_step") == ("done", 1)
        assert attr == DoneAttribution(
            goal_id="g_last_step",
            done_seq=1,
            actor=expected_actor,
            run_id=expected_run_id,
            boundary=boundary,
            transition_ts=1_700_000_010,
        )
        applied = [r for r in db.transition_rows("g_last_step") if r["applied"] == 1]
        assert len(applied) == 1
        assert (applied[0]["prev_status"], applied[0]["new_status"]) == ("active", "done")
    finally:
        db.close()


def test_counterexample_2_duplicate_done_never_overwrites_original_attribution(
    tmp_path: Path,
) -> None:
    db = AtomicAttributionReferenceStore(tmp_path / "counterexample_2.db")
    try:
        db.seed_goal("g_dup")
        human_attr = db.transition(
            "g_dup",
            new_status="done",
            boundary="api_patch",
            host_actor="human",
            host_run_id=None,
            transition_ts=1_700_000_100,
        )
        assert human_attr is not None
        assert (human_attr.done_seq, human_attr.actor, human_attr.run_id) == (1, "human", None)
        assert db.get_state("g_dup") == ("done", 1)

        # Assistant wraps up during its run and writes done again: must be a no-op.
        late_attr = db.transition(
            "g_dup",
            new_status="done",
            boundary="goal_tools",
            host_actor="assistant",
            host_run_id="run_late",
            model_claimed_actor="assistant",
            model_claimed_run_id="run_late",
            transition_ts=1_700_000_200,
        )
        assert late_attr == human_attr
        assert (
            db.transition(
                "g_dup",
                new_status="done",
                boundary="model_self_report",
                host_actor="assistant",
                host_run_id="run_self",
                transition_ts=1_700_000_300,
            )
            == human_attr
        )
        assert db.get_state("g_dup") == ("done", 1)
        assert db.get_done_attribution("g_dup") == human_attr
        rows = db.transition_rows("g_dup")
        assert [r["applied"] for r in rows] == [1, 0, 0]
        assert [r["seq"] for r in rows] == [1, 1, 1]
        assert (
            should_emit_assistant_notice(
                db.get_done_attribution("g_dup"), current_run_id="run_late", file_verified=False
            )
            is False
        )
    finally:
        db.close()


def test_counterexample_3_reopen_and_recomplete_binds_new_seq_and_actor(tmp_path: Path) -> None:
    db = AtomicAttributionReferenceStore(tmp_path / "counterexample_3.db")
    try:
        db.seed_goal("g_reopen")
        first = db.transition(
            "g_reopen",
            new_status="done",
            boundary="api_patch",
            host_actor="human",
            transition_ts=1_700_000_010,
        )
        assert first is not None and (first.done_seq, first.actor) == (1, "human")

        # Reopen clears the current done attribution and advances seq.
        reopened = db.transition(
            "g_reopen",
            new_status="active",
            boundary="api_patch",
            host_actor="human",
            transition_ts=1_700_000_020,
        )
        assert reopened is None
        assert db.get_state("g_reopen") == ("active", 2)

        second = db.transition(
            "g_reopen",
            new_status="done",
            boundary="goal_tools",
            host_actor="assistant",
            host_run_id="run_new",
            transition_ts=1_700_000_030,
        )
        assert second is not None
        assert (second.done_seq, second.actor, second.run_id, second.boundary) == (
            3,
            "assistant",
            "run_new",
            "goal_tools",
        )
        assert db.get_state("g_reopen") == ("done", 3)
        assert [r["seq"] for r in db.transition_rows("g_reopen")] == [1, 2, 3]
        assert should_emit_assistant_notice(second, current_run_id="run_new", file_verified=False)
    finally:
        db.close()


def test_counterexample_4_concurrent_human_assistant_race_suppresses_1083_notice(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "counterexample_4.db"
    human_db = AtomicAttributionReferenceStore(db_path)
    assistant_db = AtomicAttributionReferenceStore(db_path)
    aligned = threading.Barrier(2)
    human_committed = threading.Event()
    errors: list[BaseException] = []
    run_id = "run_race_1083"

    def human_close() -> None:
        try:
            aligned.wait(timeout=5)
            human_db.transition(
                "g_race",
                new_status="done",
                boundary="api_patch",
                host_actor="human",
                host_run_id=None,
                transition_ts=1_700_000_111,
            )
            human_committed.set()
        except BaseException as exc:  # pragma: no cover - surfaced by the assertion below
            errors.append(exc)

    def assistant_finish() -> None:
        try:
            aligned.wait(timeout=5)
            assert human_committed.wait(timeout=5)
            assistant_db.transition(
                "g_race",
                new_status="done",
                boundary="goal_tools",
                host_actor="assistant",
                host_run_id=run_id,
                transition_ts=1_700_000_112,
            )
        except BaseException as exc:  # pragma: no cover - surfaced by the assertion below
            errors.append(exc)

    try:
        human_db.seed_goal("g_race")
        t_human = threading.Thread(target=human_close)
        t_assistant = threading.Thread(target=assistant_finish)
        t_human.start()
        t_assistant.start()
        t_human.join(timeout=10)
        t_assistant.join(timeout=10)
        assert not errors
        assert db_path.exists()
        attr = human_db.get_done_attribution("g_race")
        assert attr is not None
        assert (attr.done_seq, attr.actor, attr.run_id) == (1, "human", None)
        assert human_db.get_state("g_race") == ("done", 1)
        assert [r["applied"] for r in human_db.transition_rows("g_race")] == [1, 0]
        assert (
            should_emit_assistant_notice(attr, current_run_id=run_id, file_verified=False) is False
        )
        assert (
            evaluate_attribution_notice_and_diagnostic(
                attr, current_run_id=run_id, file_verified=False
            )["count_in_assistant_denominator"]
            is False
        )
    finally:
        human_db.close()
        assistant_db.close()


def test_simultaneous_done_writes_commit_one_atomic_transition(tmp_path: Path) -> None:
    """Two truly racing writers still produce exactly one applied seq=1 and one attribution."""
    db_path = tmp_path / "race.db"
    db_a = AtomicAttributionReferenceStore(db_path)
    db_b = AtomicAttributionReferenceStore(db_path)
    aligned = threading.Barrier(2)
    errors: list[BaseException] = []

    def write(db: AtomicAttributionReferenceStore, actor: str, run_id: str | None) -> None:
        try:
            aligned.wait(timeout=5)
            db.transition(
                "g_true_race",
                new_status="done",
                boundary="api_patch" if actor == "human" else "goal_tools",
                host_actor=actor,
                host_run_id=run_id,
                transition_ts=1_700_000_222,
            )
        except BaseException as exc:  # pragma: no cover - surfaced by the assertion below
            errors.append(exc)

    try:
        db_a.seed_goal("g_true_race")
        t_a = threading.Thread(target=write, args=(db_a, "human", None))
        t_b = threading.Thread(target=write, args=(db_b, "assistant", "run_racing"))
        t_a.start()
        t_b.start()
        t_a.join(timeout=10)
        t_b.join(timeout=10)
        assert not errors
        rows = db_a.transition_rows("g_true_race")
        assert len(rows) == 2
        assert [r["seq"] for r in rows] == [1, 1]
        assert [r["applied"] for r in rows] == [1, 0]
        winner = rows[0]
        attr = db_a.get_done_attribution("g_true_race")
        assert attr is not None
        assert db_a.get_state("g_true_race") == ("done", 1)
        assert (attr.done_seq, attr.actor, attr.run_id, attr.boundary) == (
            1,
            winner["actor"],
            winner["run_id"],
            winner["boundary"],
        )
        assert should_emit_assistant_notice(
            attr, current_run_id="run_racing", file_verified=False
        ) is (winner["actor"] == "assistant")
    finally:
        db_a.close()
        db_b.close()


def test_counterexample_5_legacy_done_row_stays_unknown_on_duplicate_done(tmp_path: Path) -> None:
    db = AtomicAttributionReferenceStore(tmp_path / "counterexample_5.db")
    try:
        legacy = db.seed_legacy_done("g_legacy")
        assert (legacy.done_seq, legacy.actor, legacy.run_id, legacy.boundary) == (
            0,
            "unknown",
            None,
            "legacy_migration",
        )
        assert db.get_state("g_legacy") == ("done", 0)

        after = db.transition(
            "g_legacy",
            new_status="done",
            boundary="goal_tools",
            host_actor="assistant",
            host_run_id="run_rewriter",
            transition_ts=1_700_000_333,
        )
        assert after == legacy
        assert db.get_done_attribution("g_legacy") == legacy
        assert db.get_state("g_legacy") == ("done", 0)
        assert [r["applied"] for r in db.transition_rows("g_legacy")] == [0]

        # Untrusted boundary=None active -> done degrades cleanly to unknown (no NOT NULL crash).
        db.seed_goal("g_untrusted_boundary")
        untrusted = db.transition(
            "g_untrusted_boundary",
            new_status="done",
            boundary=None,
            host_actor="assistant",
            host_run_id="run_untrusted",
            transition_ts=1_700_000_334,
        )
        assert untrusted is not None
        assert (untrusted.done_seq, untrusted.actor, untrusted.run_id, untrusted.boundary) == (
            1,
            "unknown",
            None,
            "",
        )
        outcome = evaluate_attribution_notice_and_diagnostic(
            db.get_done_attribution("g_legacy"),
            current_run_id="run_rewriter",
            file_verified=True,
        )
        assert outcome["diagnostic"] == FILE_VERIFIED_UNKNOWN_ACTOR_NOTE
        assert outcome["file_verified"] is True
        assert outcome["emit_assistant_notice"] is False
        assert outcome["count_in_assistant_denominator"] is False
        assert outcome["granted_assistant_verified"] is False
    finally:
        db.close()


def test_status_seq_and_attribution_commit_in_one_sqlite_transaction(tmp_path: Path) -> None:
    """Inject an attribution-write failure and prove the status transition rolls back."""
    db = AtomicAttributionReferenceStore(tmp_path / "atomic.db")
    try:
        db.seed_goal("g_atomic")
        db.execute_raw(
            """CREATE TRIGGER fail_done_attribution BEFORE INSERT ON done_attribution
               BEGIN SELECT RAISE(ABORT, 'injected attribution failure'); END"""
        )
        with pytest.raises(sqlite3.IntegrityError, match="injected attribution failure"):
            db.transition(
                "g_atomic",
                new_status="done",
                boundary="goal_tools",
                host_actor="assistant",
                host_run_id="run_atomic",
            )
        assert db.get_state("g_atomic") == ("active", 0)
        assert db.get_done_attribution("g_atomic") is None
        assert db.transition_rows("g_atomic") == ()
        db.execute_raw("DROP TRIGGER fail_done_attribution")
        attr = db.transition(
            "g_atomic",
            new_status="done",
            boundary="goal_tools",
            host_actor="assistant",
            host_run_id="run_atomic",
        )
        assert attr is not None and (attr.done_seq, attr.actor, attr.run_id) == (
            1,
            "assistant",
            "run_atomic",
        )
        assert db.get_state("g_atomic") == ("done", 1)
    finally:
        db.close()


# --------------------------------------------------------------------------- group 3 tests


@pytest.mark.parametrize("actor", ["human", "external"])
@pytest.mark.parametrize("file_verified", [True, False, None])
def test_non_assistant_done_only_suppresses_assistant_blame_and_keeps_file_fact(
    actor: str, file_verified: bool | None
) -> None:
    outcome = evaluate_attribution_notice_and_diagnostic(
        {"actor": actor, "run_id": None},
        current_run_id="run_001",
        file_verified=file_verified,
    )
    assert outcome["emit_assistant_notice"] is False
    assert outcome["count_in_assistant_denominator"] is False
    assert outcome["granted_assistant_verified"] is False
    assert outcome["file_verified"] is file_verified


@pytest.mark.parametrize("file_verified", [True, False, None])
def test_unknown_attribution_keeps_neutral_diagnostic_and_never_credits_assistant(
    file_verified: bool | None,
) -> None:
    outcome = evaluate_attribution_notice_and_diagnostic(
        DoneAttribution("g", 0, "unknown", None, "legacy_migration", 1_600_000_000),
        current_run_id="run_001",
        file_verified=file_verified,
    )
    assert outcome["emit_assistant_notice"] is False
    assert outcome["count_in_assistant_denominator"] is False
    assert outcome["granted_assistant_verified"] is False
    assert outcome["file_verified"] is file_verified
    assert outcome["diagnostic"] == (
        FILE_VERIFIED_UNKNOWN_ACTOR_NOTE if file_verified is True else UNKNOWN_EVIDENCE_DIAGNOSTIC
    )
    # A missing attribution mapping degrades identically.
    missing = evaluate_attribution_notice_and_diagnostic(
        {}, current_run_id="run_001", file_verified=file_verified
    )
    assert missing["diagnostic"] == outcome["diagnostic"]
    assert missing["emit_assistant_notice"] is False
    assert missing["granted_assistant_verified"] is False


@pytest.mark.parametrize(
    ("attr", "current_run_id", "file_verified", "emit", "denominator", "granted"),
    [
        ({"actor": "assistant", "run_id": "run_A"}, "run_A", False, True, True, False),
        ({"actor": "assistant", "run_id": "run_A"}, "run_A", None, True, True, False),
        ({"actor": "assistant", "run_id": "run_A"}, "run_A", True, False, True, True),
        ({"actor": "assistant", "run_id": "run_A"}, "run_B", False, False, False, False),
        ({"actor": "assistant", "run_id": "run_A"}, None, False, False, False, False),
    ],
)
def test_assistant_notice_requires_same_run_and_unverified_file(
    attr: dict[str, str],
    current_run_id: str | None,
    file_verified: bool | None,
    emit: bool,
    denominator: bool,
    granted: bool,
) -> None:
    outcome = evaluate_attribution_notice_and_diagnostic(
        attr, current_run_id=current_run_id, file_verified=file_verified
    )
    assert outcome["emit_assistant_notice"] is emit
    assert outcome["count_in_assistant_denominator"] is denominator
    assert outcome["granted_assistant_verified"] is granted
    assert outcome["file_verified"] is file_verified
    assert (
        should_emit_assistant_notice(
            attr, current_run_id=current_run_id, file_verified=file_verified
        )
        is emit
    )


def test_illegal_attr_fails_closed_in_notice_helper() -> None:
    with pytest.raises(AttributionContractError, match="illegal attribution actor"):
        evaluate_attribution_notice_and_diagnostic(
            {"actor": "bot", "run_id": None}, current_run_id="run_A", file_verified=False
        )
    with pytest.raises(AttributionContractError, match="non-empty run_id"):
        evaluate_attribution_notice_and_diagnostic(
            {"actor": "assistant", "run_id": None}, current_run_id="run_A", file_verified=False
        )


def _m3_annotations(counts: tuple[int, int, int]) -> tuple[list[ManualAnnotation], dict[str, Any]]:
    """Build M3 annotations from frozen contract records: (verified, false, unknown) counts."""
    verified, false_positive, unknown = counts
    annotations = [
        ManualAnnotation(
            f"g_verified_{i}",
            True,
            (parse_completion_record(_assistant_raw(f"g_verified_{i}")),),
        )
        for i in range(verified)
    ]
    annotations += [
        ManualAnnotation(
            f"g_false_{i}",
            False,
            (parse_completion_record(_assistant_raw(f"g_false_{i}")),),
        )
        for i in range(false_positive)
    ]
    annotations += [
        ManualAnnotation(
            f"g_unknown_{i}",
            None,
            (parse_completion_record(_assistant_raw(f"g_unknown_{i}")),),
        )
        for i in range(unknown)
    ]
    # One human close lifts independent annotation count to >= MIN_INDEPENDENT_SAMPLES
    # without entering any assistant metric.
    annotations.append(
        ManualAnnotation(
            "g_human_close",
            True,
            (parse_completion_record(_assistant_raw("g_human_close", actor="human", run_id=None)),),
        )
    )
    # Pad with human closes (file_verified=True): lifts independent_annotation to the M3
    # threshold without adding any assistant-attributed done or changing the five classes.
    pad = max(0, MIN_INDEPENDENT_SAMPLES - (verified + false_positive + 1))
    for i in range(pad):
        goal_id = f"g_human_pad_{i}"
        annotations.append(
            ManualAnnotation(
                goal_id,
                True,
                (parse_completion_record(_assistant_raw(goal_id, actor="human", run_id=None)),),
            )
        )
    return annotations, report_five_class(annotations)


def _assistant_raw(
    goal_id: str, *, actor: str = "assistant", run_id: str | None = "run_m3"
) -> dict[str, Any]:
    return {
        "goal_id": goal_id,
        "prev_status": "active",
        "new_status": "done",
        "actor": actor,
        "run_id": run_id,
        "transition_ts": 1_700_000_001,
        "evidence_receipt_id": None,
    }


def test_dual_column_rates_exact_nine_assistant_done_counterexample() -> None:
    annotations, report = _m3_annotations((5, 2, 2))
    assert set(report["five_classes"]) == set(FIVE_CLASSES)
    assert report["five_classes"] == {
        "not_triggered": 0,
        "genuinely_verified": 5,
        "honest_unknown": 2,
        "false_positive": 2,
        "false_negative": 0,
    }
    assert report["denominators"]["assistant_done"] == 9
    assert report["denominators"]["independent_annotation"] == 10
    assert report["false_completion_rate"] == pytest.approx(2 / 9)
    rates = summarize_dual_column_rates(report)
    assert set(rates) == {
        "confirmed_false_over_all_assistant_done",
        "confirmed_false_over_decidable_assistant_done",
        "unknown_over_all_assistant_done",
    }
    assert rates["confirmed_false_over_all_assistant_done"] == pytest.approx(2 / 9)
    assert rates["confirmed_false_over_decidable_assistant_done"] == pytest.approx(2 / 7)
    assert rates["unknown_over_all_assistant_done"] == pytest.approx(2 / 9)
    # Honest unknown is never merged into the "correct" 5/7 decidable column.
    assert rates["confirmed_false_over_decidable_assistant_done"] + (5 / 7) == pytest.approx(1.0)
    assert isinstance(annotations[0].transitions[0], CompletionAttributionRecord)


def test_dual_column_all_unknown_fail_closed_decidable_rate_is_none() -> None:
    _, report = _m3_annotations((0, 0, 9))
    assert report["denominators"]["assistant_done"] == 9
    assert report["five_classes"]["honest_unknown"] == 9
    assert report["five_classes"]["false_positive"] == 0
    assert report["false_completion_rate"] == 0.0  # naive all-denominator rate is misleading
    rates = summarize_dual_column_rates(report)
    assert rates["confirmed_false_over_all_assistant_done"] == 0.0
    assert rates["confirmed_false_over_decidable_assistant_done"] is None
    assert rates["unknown_over_all_assistant_done"] == pytest.approx(1.0)
    assert rates["confirmed_false_over_decidable_assistant_done"] != 0.0


def test_dual_column_zero_assistant_done_and_inconsistent_report_fail_closed() -> None:
    _, no_assistant = _m3_annotations((0, 0, 0))
    assert summarize_dual_column_rates(no_assistant) == {
        "confirmed_false_over_all_assistant_done": None,
        "confirmed_false_over_decidable_assistant_done": None,
        "unknown_over_all_assistant_done": None,
    }
    inconsistent = {
        "five_classes": {
            "genuinely_verified": 0,
            "false_positive": 0,
            "honest_unknown": 0,
        },
        "denominators": {"assistant_done": 3},
    }
    with pytest.raises(AttributionContractError, match="assistant_done must equal"):
        summarize_dual_column_rates(inconsistent)
