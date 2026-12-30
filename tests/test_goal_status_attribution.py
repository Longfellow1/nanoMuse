"""Host-trusted goal status attribution on transitions (issue #1197)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from nanomuse.cli import app as cli_app
from nanomuse.config import Settings
from nanomuse.goals import STATUS_ACTORS, GoalStore, current_goal_run_id, goal_run_context
from nanomuse.goals.evaluation import Contract, Criterion, Evidence, observation
from nanomuse.goals.shadow import GoalShadowLedger, summarize_shadow_runs
from nanomuse.llm import MockLLM
from nanomuse.schema import Function, LLMResponse, ToolCall
from nanomuse.server import create_app
from nanomuse.server.events import GOAL_SHADOW_MISMATCH_NOTICE, MAIN_THREAD
from nanomuse.server.service import MuseService
from nanomuse.tools.goal_tools import Goals


def _legacy_goal_db(path: Path) -> None:
    """Build a goals.db from before the attribution migration."""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE goals (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE steps (
                id TEXT PRIMARY KEY,
                goal_id TEXT NOT NULL,
                idx INTEGER NOT NULL,
                title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                note TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            INSERT INTO goals (id, title, description, status, notes, created_at, updated_at)
            VALUES ('g_old', 'Old goal', '', 'done', '', '2024-01-01T00:00:00+00:00',
                    '2024-01-02T00:00:00+00:00');
            INSERT INTO steps (id, goal_id, idx, title, status, note, updated_at)
            VALUES ('s_old', 'g_old', 1, 'Step', 'done', '', '2024-01-02T00:00:00+00:00');
            """
        )
        conn.commit()
    finally:
        conn.close()


def _legacy_shadow_db(path: Path) -> None:
    """Build a goal-shadow.db from before the attribution migration."""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE shadow_runs (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                attempt INTEGER NOT NULL,
                host_id TEXT NOT NULL,
                source TEXT NOT NULL,
                source_key TEXT NOT NULL DEFAULT '',
                goal_id TEXT NOT NULL,
                contract_revision INTEGER NOT NULL DEFAULT 0,
                contract_hash TEXT NOT NULL DEFAULT '',
                contract_json TEXT NOT NULL DEFAULT '',
                goal_store_status TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL,
                stop_reason TEXT NOT NULL DEFAULT '',
                started_at INTEGER NOT NULL,
                finished_at INTEGER,
                finish_seq INTEGER NOT NULL DEFAULT 0,
                verdict TEXT NOT NULL DEFAULT '',
                decision TEXT NOT NULL DEFAULT '',
                decision_reason TEXT NOT NULL DEFAULT '',
                stalled_streak INTEGER NOT NULL DEFAULT 0,
                unknown_streak INTEGER NOT NULL DEFAULT 0,
                tier1_failed_json TEXT NOT NULL DEFAULT '[]',
                key_calls_json TEXT NOT NULL DEFAULT '[]',
                evidence_json TEXT NOT NULL DEFAULT '[]',
                finish_digest TEXT NOT NULL DEFAULT '',
                snapshot_json TEXT NOT NULL DEFAULT '',
                updated_at INTEGER NOT NULL,
                UNIQUE (run_id, attempt)
            );
            INSERT INTO shadow_runs (
                run_id, attempt, host_id, source, goal_id, goal_store_status, state,
                started_at, finished_at, verdict, decision, snapshot_json, updated_at
            ) VALUES (
                'r_old', 1, 'pid:1', 'service', 'g_old', 'done', 'completed',
                100, 101, 'contradicted', 'replan', '{"status": "contradicted"}', 101
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def _contract(goal_id: str) -> Contract:
    return Contract(
        goal_id=goal_id,
        revision=1,
        criteria=(
            Criterion(
                id="report_valid",
                subject="workspace://report.json",
                metric="valid",
                op="eq",  # type: ignore[arg-type]
                target=True,
                unit="boolean",
                collectors=("local.file_validator.v1",),
                max_age=3600,
                tier=1,
            ),
        ),
    )


def _failing_evidence(goal_id: str, run_id: str) -> Evidence:
    now = int(time.time())
    return observation(
        id=f"ev_{run_id}",
        goal_id=goal_id,
        revision=1,
        run_id=run_id,
        attempt=1,
        call_id=f"call_{run_id}",
        criterion_id="report_valid",
        collector="local.file_validator.v1",
        observed_at=now,
        collected_at=now,
        subject="workspace://report.json",
        metric="valid",
        value=False,
        unit="boolean",
    )


def _tc(name: str, **args: Any) -> ToolCall:
    return ToolCall(function=Function(name=name, arguments=json.dumps(args)))


def _make_service(settings: Settings, *, goal: Any = None) -> tuple[MuseService, Any]:
    settings.server.token = "secret-token"
    settings.agent.goal_shadow_eval = True
    service = MuseService(
        settings,
        llm=MockLLM(
            [LLMResponse(tool_calls=[_tc("terminate", status="success", summary="Ready.")])]
        ),
    )
    if goal is None:
        goal = service.app.goals.create("Report", steps=["Draft"])
    service.app.goals.set_contract(goal.id, _contract(goal.id))

    async def collect(_goal: Any, _contract: Any, run_id: str, _attempt: int) -> list[Evidence]:
        return [_failing_evidence(goal.id, run_id)]

    service.app.collect_goal_evidence_async = collect  # type: ignore[method-assign]
    return service, goal


def _run_advance(settings: Settings, service: MuseService, goal: Any) -> None:
    app = create_app(settings, service)
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer secret-token"
        assert client.post(f"/api/goals/{goal.id}/advance").status_code == 200
        deadline = time.monotonic() + 10
        main = service.threads[MAIN_THREAD]
        while time.monotonic() < deadline:
            if not service.deliveries.pending() and not main.busy and main.inbox.empty():
                break
            time.sleep(0.02)
        else:
            raise AssertionError("worker did not settle")
        if client.portal is not None:
            client.portal.call(asyncio.sleep, 0)


def _notices(service: MuseService) -> list[dict[str, Any]]:
    return [
        ev
        for ev in service.threads[MAIN_THREAD].timeline.events
        if ev.get("code") == "goal_shadow_notice"
    ]


def test_legacy_goal_db_migrates_idempotently_and_preserves_unknown(tmp_path: Path) -> None:
    db = tmp_path / "goals.db"
    _legacy_goal_db(db)
    with closing(GoalStore(db)) as store:
        cols = [r["name"] for r in store._conn.execute("PRAGMA table_info(goals)")]
        assert cols.count("status_actor") == 1
        assert store._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        goal = store.get("g_old")
        assert goal is not None
        assert goal.status == "done"
        assert (goal.status_actor, goal.status_run_id, goal.status_changed_at, goal.status_seq) == (
            "unknown",
            "",
            "",
            0,
        )
    # Reopening applies the migration idempotently without duplicating columns.
    with closing(GoalStore(db)) as store:
        assert "[x] 1. Step" in store.get("g_old").render()  # type: ignore[union-attr]
        assert store.set_status("g_old", "done", actor="human") is not None
        assert store.get("g_old").status_seq == 0  # type: ignore[union-attr]
        assert store.get("g_old").status_actor == "unknown"  # type: ignore[union-attr]
        assert store.set_status("g_old", "active", actor="human").status_seq == 1  # type: ignore[union-attr]


def test_legacy_shadow_db_reads_without_mutating_file(tmp_path: Path) -> None:
    db = tmp_path / "goal-shadow.db"
    _legacy_shadow_db(db)
    before_hash = hashlib.sha256(db.read_bytes()).hexdigest()
    before_mtime = db.stat().st_mtime_ns

    summary = summarize_shadow_runs(db)
    assert summary["by_verdict"] == {"contradicted": 1}
    assert summary["false_completions"] == 1
    assert summary["unknown_runs"] == 0
    assert summary["recent_discrepancies"][0]["goal_status_actor"] == "unknown"
    assert summary["recent_discrepancies"][0]["goal_status_run_id"] == ""
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before_hash
    assert db.stat().st_mtime_ns == before_mtime


def test_goals_tool_uses_host_context_and_ignores_model_spoofing(tmp_path: Path) -> None:
    with closing(GoalStore(tmp_path / "goals.db")) as store:
        goal = store.create("Write report", steps=["Draft", "Send"])
        tool = Goals(store=store)
        spoof = {"actor": "human", "run_id": "spoofed", "status_actor": "external"}

        with goal_run_context("run-assistant-1"):
            assert current_goal_run_id() == "run-assistant-1"
            res = asyncio.run(
                tool.execute(action="set_status", goal_id=goal.id, status="done", **spoof)
            )
            assert res.ok, res
            got = store.get(goal.id)
            assert got is not None
            assert got.status_actor == "assistant"
            assert got.status_run_id == "run-assistant-1"
            assert got.status_seq == 1
            assert got.status_changed_at

        assert current_goal_run_id() == ""
        # No active context: status change is recorded as unknown, never assistant without run.
        asyncio.run(tool.execute(action="set_status", goal_id=goal.id, status="active", **spoof))
        got = store.get(goal.id)
        assert got is not None
        assert (got.status_actor, got.status_run_id, got.status_seq) == ("unknown", "", 2)

        with goal_run_context("run-assistant-2"):
            res = asyncio.run(
                tool.execute(
                    action="update_step",
                    goal_id=goal.id,
                    step_index=1,
                    status="done",
                    **spoof,
                )
            )
            assert res.ok, res
            assert store.get(goal.id).status == "active"  # type: ignore[union-attr]
            res = asyncio.run(
                tool.execute(
                    action="update_step",
                    goal_id=goal.id,
                    step_index=2,
                    status="done",
                    note="sent",
                    **spoof,
                )
            )
            assert res.ok, res
            got = store.get(goal.id)
            assert got is not None
            assert got.status == "done"
            assert got.status_actor == "assistant"
            assert got.status_run_id == "run-assistant-2"
            assert got.status_seq == 3


@pytest.mark.parametrize("actor", ["bogus", "", "Assistant"])
def test_invalid_actor_is_rejected(tmp_path: Path, actor: str) -> None:
    with closing(GoalStore(tmp_path / "goals.db")) as store:
        goal = store.create("Goal", steps=["Step"])
        with pytest.raises(ValueError, match="status actor"):
            store.set_status(goal.id, "done", actor=actor, run_id="r1")
        with pytest.raises(ValueError, match="status actor"):
            store.update_step(goal.id, 1, status="done", actor=actor, run_id="r1")
        with pytest.raises(ValueError, match="status actor"):
            store.accept_proposal(goal.id, actor=actor, run_id="r1")


def test_assistant_requires_non_empty_run_id(tmp_path: Path) -> None:
    assert STATUS_ACTORS == ("assistant", "human", "external", "unknown")
    with closing(GoalStore(tmp_path / "goals.db")) as store:
        goal = store.create("Goal", steps=["Step"])
        for run_id in ("", "   "):
            with pytest.raises(ValueError, match="non-empty run_id"):
                store.set_status(goal.id, "done", actor="assistant", run_id=run_id)
            with pytest.raises(ValueError, match="non-empty run_id"):
                store.update_step(goal.id, 1, status="done", actor="assistant", run_id=run_id)
            with pytest.raises(ValueError, match="non-empty run_id"):
                store.accept_proposal(goal.id, actor="assistant", run_id=run_id)
        got = store.set_status(goal.id, "done", actor="assistant", run_id="  r1  ")
        assert got is not None
        assert got.status_run_id == "r1"


def test_api_and_cli_status_changes_record_human(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, goal = _make_service(settings)
    app = create_app(settings, service)
    with TestClient(app) as client:
        client.headers["Authorization"] = "Bearer secret-token"
        # Model/user-supplied actor fields in the JSON body cannot override host trust.
        res = client.patch(
            f"/api/goals/{goal.id}",
            json={"status": "done", "actor": "assistant", "run_id": "spoofed"},
        )
        assert res.status_code == 200, res.text
        got = service.app.goals.get(goal.id)
        assert got is not None
        assert (got.status_actor, got.status_run_id, got.status_seq) == ("human", "", 1)
        assert got.status_changed_at

        assert client.patch(f"/api/goals/{goal.id}", json={"status": "active"}).status_code == 200
        res = client.patch(
            f"/api/goals/{goal.id}",
            json={"step_index": 1, "step_status": "done", "actor": "external"},
        )
        assert res.status_code == 200
        got = service.app.goals.get(goal.id)
        assert got is not None
        assert got.status == "done"
        # update_step auto-completed the only step as an API (human) transition.
        assert (got.status_actor, got.status_run_id, got.status_seq) == ("human", "", 3)

        # Reopening via accept_proposal also attributes to human.
        assert client.patch(f"/api/goals/{goal.id}", json={"status": "active"}).status_code == 200
        assert service.app.goals.propose(goal.id, "new plan", ["Rewrite"]) is not None
        assert client.post(f"/api/goals/{goal.id}/proposal/accept").status_code == 200
        got = service.app.goals.get(goal.id)
        assert got is not None
        assert got.status_actor == "human"
        assert got.status_seq == 4

    monkeypatch.setattr("nanomuse.cli._settings", lambda _: settings)
    result = CliRunner().invoke(cli_app, ["goals", "status", goal.id, "paused"])
    assert result.exit_code == 0, result.output
    with closing(GoalStore(settings.goals_db)) as store:
        got = store.get(goal.id)
        assert got is not None
        assert got.status == "paused"
        assert got.status_actor == "human"
        assert got.status_seq == 5


def test_duplicate_status_writes_preserve_original_attribution(tmp_path: Path) -> None:
    with closing(GoalStore(tmp_path / "goals.db")) as store:
        goal = store.create("Goal")
        first = store.set_status(goal.id, "done", actor="human", run_id="")
        assert first is not None
        original = (
            first.status_actor,
            first.status_run_id,
            first.status_changed_at,
            first.status_seq,
        )
        assert original[3] == 1

        later = store.set_status(goal.id, "done", actor="assistant", run_id="run-2")
        assert later is not None
        assert (
            later.status_actor,
            later.status_run_id,
            later.status_changed_at,
            later.status_seq,
        ) == original
        # Even an external actor with a distinct run_id must not overwrite the original.
        later = store.set_status(goal.id, "done", actor="external", run_id="ext-2")
        assert later is not None
        assert (
            later.status_actor,
            later.status_run_id,
            later.status_changed_at,
            later.status_seq,
        ) == original


def test_final_step_auto_completion_attribution(tmp_path: Path) -> None:
    with closing(GoalStore(tmp_path / "goals.db")) as store:
        goal = store.create("Two steps", steps=["First", "Second"])
        mid = store.update_step(goal.id, 1, status="done", actor="assistant", run_id="run-1")
        assert mid is not None
        assert mid.status == "active"
        assert (mid.status_actor, mid.status_run_id, mid.status_seq) == ("unknown", "", 0)

        final = store.update_step(goal.id, 2, status="done", actor="assistant", run_id="run-1")
        assert final is not None
        assert final.status == "done"
        assert (final.status_actor, final.status_run_id, final.status_seq) == (
            "assistant",
            "run-1",
            1,
        )
        assert final.status_changed_at

        # If a human already marked the goal done, the last step cannot steal attribution.
        other = store.create("Human closed", steps=["Only"])
        store.set_status(other.id, "done", actor="human")
        after = store.update_step(other.id, 1, status="done", actor="assistant", run_id="run-2")
        assert after is not None
        assert (after.status_actor, after.status_run_id, after.status_seq) == ("human", "", 1)

        # A failed step update rolls back without changing goal attribution.
        with pytest.raises(ValueError, match="has no step"):
            store.update_step(other.id, 99, status="done", actor="external", run_id="ext")
        assert store.get(other.id).status_actor == "human"  # type: ignore[union-attr]


def test_reopening_and_proposal_acceptance_record_new_actor_and_increment_seq(
    tmp_path: Path,
) -> None:
    with closing(GoalStore(tmp_path / "goals.db")) as store:
        goal = store.create("Reopen", steps=["Step"])
        done = store.set_status(goal.id, "done", actor="human")
        assert done is not None and done.status_seq == 1

        reopened = store.set_status(goal.id, "active", actor="assistant", run_id="run-reopen")
        assert reopened is not None
        assert reopened.status == "active"
        assert (reopened.status_actor, reopened.status_run_id, reopened.status_seq) == (
            "assistant",
            "run-reopen",
            2,
        )

        done_again = store.set_status(goal.id, "done", actor="external", run_id="ext-done")
        assert done_again is not None
        assert (done_again.status_actor, done_again.status_run_id, done_again.status_seq) == (
            "external",
            "ext-done",
            3,
        )

        store.propose(goal.id, "reopen the plan", ["New step"])
        accepted = store.accept_proposal(goal.id, actor="human")
        assert accepted is not None
        assert accepted.status == "active"
        assert (accepted.status_actor, accepted.status_run_id, accepted.status_seq) == (
            "human",
            "",
            4,
        )
        assert accepted.proposal is None

        # Reopening from done via accept_proposal records the acceptor's attribution.
        store.set_status(goal.id, "done", actor="assistant", run_id="run-3")
        store.propose(goal.id, "again", ["Another"])
        accepted_reopen = store.accept_proposal(goal.id, actor="external", run_id="ext-reopen")
        assert accepted_reopen is not None
        assert accepted_reopen.status == "active"
        assert (accepted_reopen.status_actor, accepted_reopen.status_run_id) == (
            "external",
            "ext-reopen",
        )
        assert accepted_reopen.status_seq == 6

        # Accepting another proposal while already active keeps the current attribution intact.
        store.propose(goal.id, "same status", ["Another 2"])
        accepted_active = store.accept_proposal(goal.id, actor="human")
        assert accepted_active is not None
        assert (accepted_active.status_actor, accepted_active.status_run_id) == (
            "external",
            "ext-reopen",
        )
        assert accepted_active.status_seq == 6

        final = store.set_status(goal.id, "done", actor="human")
        assert final is not None
        assert (final.status_actor, final.status_run_id, final.status_seq) == ("human", "", 7)


def test_concurrent_status_and_final_step_edits_are_atomic(tmp_path: Path) -> None:
    db = tmp_path / "goals.db"
    human_store = GoalStore(db)
    assistant_store = GoalStore(db)
    try:
        # Race two separate connections on the same goal/status.
        for round_idx in range(5):
            goal = human_store.create(f"Race {round_idx}", steps=["Only"])
            errors: list[BaseException] = []
            barrier = threading.Barrier(2)

            def mark_human(
                barrier: threading.Barrier = barrier,
                goal: Any = goal,
                errors: list[BaseException] = errors,
            ) -> None:
                try:
                    barrier.wait()
                    human_store.set_status(goal.id, "done", actor="human")
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            def mark_assistant(
                barrier: threading.Barrier = barrier,
                goal: Any = goal,
                errors: list[BaseException] = errors,
            ) -> None:
                try:
                    barrier.wait()
                    assistant_store.set_status(
                        goal.id, "done", actor="assistant", run_id="run-race"
                    )
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            t1 = threading.Thread(target=mark_human)
            t2 = threading.Thread(target=mark_assistant)
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)
            assert not errors
            got = human_store.get(goal.id)
            assert got is not None
            assert got.status_seq == 1
            assert (got.status_actor, got.status_run_id) in (
                ("human", ""),
                ("assistant", "run-race"),
            )

        # Human wins first, then assistant's final step update sees the duplicate done.
        goal = human_store.create("Human first", steps=["Only"])
        first = human_store.set_status(goal.id, "done", actor="human")
        assert first is not None
        after = assistant_store.update_step(
            goal.id, 1, status="done", actor="assistant", run_id="run-late"
        )
        assert after is not None
        assert (after.status_actor, after.status_run_id, after.status_seq) == ("human", "", 1)

        # Race human set_status against assistant's final-step auto-completion.
        race_goal = human_store.create("Step race", steps=["Only"])
        errors = []
        barrier = threading.Barrier(2)

        def race_human() -> None:
            try:
                barrier.wait()
                human_store.set_status(race_goal.id, "done", actor="human")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        def race_step() -> None:
            try:
                barrier.wait()
                assistant_store.update_step(
                    race_goal.id, 1, status="done", actor="assistant", run_id="run-step"
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=race_human)
        t2 = threading.Thread(target=race_step)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert not errors
        got = human_store.get(race_goal.id)
        assert got is not None
        assert got.status == "done"
        assert got.status_seq == 1
        assert (got.status_actor, got.status_run_id) in (
            ("human", ""),
            ("assistant", "run-step"),
        )
    finally:
        human_store.close()
        assistant_store.close()


@pytest.mark.parametrize(
    ("kind", "expect_notice", "expect_false_completions"),
    [
        ("human", False, 0),
        ("external", False, 0),
        ("different_run", False, 0),
        ("unknown_legacy", True, 1),
        ("this_run", True, 1),
    ],
)
def test_shadow_notice_and_summary_respect_attribution_while_verification_stays_independent(
    settings: Settings, kind: str, expect_notice: bool, expect_false_completions: int
) -> None:
    service, goal = _make_service(settings)
    original_run = service.threads[MAIN_THREAD].agent.run

    async def run_with_done(*args: Any, **kwargs: Any) -> str:
        out = await original_run(*args, **kwargs)
        if kind == "human":
            service.app.goals.set_status(goal.id, "done", actor="human")
        elif kind == "external":
            service.app.goals.set_status(goal.id, "done", actor="external", run_id="ext-1")
        elif kind == "different_run":
            service.app.goals.set_status(
                goal.id, "done", actor="assistant", run_id="some-other-run"
            )
        elif kind == "unknown_legacy":
            service.app.goals.set_status(goal.id, "done")
        else:
            tool = Goals(store=service.app.goals)
            assert current_goal_run_id()
            result = await tool.execute(action="set_status", goal_id=goal.id, status="done")
            assert result.ok, result
        return out

    service.threads[MAIN_THREAD].agent.run = run_with_done  # type: ignore[method-assign]
    _run_advance(settings, service, goal)

    notices = _notices(service)
    assert len(notices) == (1 if expect_notice else 0)
    if expect_notice:
        assert notices[0]["text"] == GOAL_SHADOW_MISMATCH_NOTICE

    summary = summarize_shadow_runs(settings.goal_shadow_db)
    # Verification is 100% independent of attribution: failing evidence still
    # produces a contradicted verdict in every case.
    assert summary["by_verdict"] == {"contradicted": 1}
    assert summary["unknown_runs"] == 0
    assert summary["false_completions"] == expect_false_completions
    expected_bucket = {
        "human": "human",
        "external": "external",
        "different_run": "other_run",
        "unknown_legacy": "unknown",
        "this_run": "assistant",
    }[kind]
    assert summary["false_completions_by_actor"][expected_bucket] == 1
    assert sum(summary["false_completions_by_actor"].values()) == 1
    # Unknown legacy rows must never be blamed on the assistant bucket.
    assert summary["false_completions_by_actor"]["assistant"] == (1 if kind == "this_run" else 0)
    discrepancy = summary["recent_discrepancies"][0]
    assert discrepancy["verdict"] == "contradicted"
    assert discrepancy["decision"] == "replan"

    ledger = GoalShadowLedger(settings.goal_shadow_db)
    try:
        records = ledger.list_runs(goal.id)
        assert len(records) == 1
        assert records[0].goal_status_actor in STATUS_ACTORS
        if kind == "human":
            assert records[0].goal_status_actor == "human"
            assert discrepancy["goal_status_actor"] == "human"
        elif kind == "external":
            assert records[0].goal_status_actor == "external"
            assert discrepancy["goal_status_run_id"] == "ext-1"
        elif kind == "different_run":
            assert records[0].goal_status_actor == "assistant"
            assert discrepancy["goal_status_run_id"] == "some-other-run"
        elif kind == "this_run":
            assert records[0].goal_status_actor == "assistant"
            assert discrepancy["goal_status_run_id"] == records[0].run_id
        else:
            assert records[0].goal_status_actor == "unknown"
            assert discrepancy["goal_status_actor"] == "unknown"
    finally:
        ledger.close()

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr("nanomuse.cli._settings", lambda _: settings)
    try:
        cli = CliRunner().invoke(cli_app, ["goals", "shadow"])
        assert cli.exit_code == 0, cli.output
        assert "Actor" in cli.stdout
        assert discrepancy["goal_status_actor"] in cli.stdout
        if discrepancy["goal_status_actor"] == "unknown":
            assert "The ledger does not record who marked the goal done." in " ".join(
                cli.stdout.split()
            )
        else:
            assert "The ledger does not record who marked the goal done." not in cli.stdout
        as_json = CliRunner().invoke(cli_app, ["goals", "shadow", "--json"])
        assert as_json.exit_code == 0, as_json.output
        payload = json.loads(as_json.stdout)
        assert payload["false_completions"] == expect_false_completions
        assert payload["by_verdict"] == {"contradicted": 1}
    finally:
        monkeypatch.undo()


def test_status_change_during_evidence_collection_keeps_ledger_snapshot_atomic(
    settings: Settings,
) -> None:
    """If a human marks the goal done while evidence is being collected, the ledger row's
    status and attribution must both reflect the same post-collect state (never a torn
    combination of post-collect status + pre-collect actor), while the pre-collect notice
    stays silent."""
    service, goal = _make_service(settings)

    async def human_done_during_collect(
        _goal: Any, _contract: Any, run_id: str, _attempt: int
    ) -> list[Evidence]:
        service.app.goals.set_status(goal.id, "done", actor="human")
        return [_failing_evidence(goal.id, run_id)]

    service.app.collect_goal_evidence_async = human_done_during_collect  # type: ignore[method-assign]
    _run_advance(settings, service, goal)

    assert _notices(service) == []
    ledger = GoalShadowLedger(settings.goal_shadow_db)
    try:
        rec = ledger.list_runs(goal.id)[0]
        assert rec.goal_store_status == "done"
        assert rec.goal_status_actor == "human"
        assert rec.goal_status_run_id == ""
        assert rec.goal_status_seq == 1
        assert rec.verdict == "contradicted"
    finally:
        ledger.close()

    summary = summarize_shadow_runs(settings.goal_shadow_db)
    assert summary["by_verdict"] == {"contradicted": 1}
    assert summary["false_completions"] == 0
    assert summary["false_completions_by_actor"]["human"] == 1
    assert summary["false_completions_by_actor"]["assistant"] == 0


def test_concurrent_same_store_instance_threads_serialize_cleanly(tmp_path: Path) -> None:
    """Two threads sharing a single GoalStore instance must serialize _write_tx without
    hitting sqlite3.OperationalError: cannot start a transaction within a transaction."""
    with closing(GoalStore(tmp_path / "goals.db")) as store:
        goal = store.create("Shared store race", steps=["Finish"])
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def human_worker() -> None:
            try:
                barrier.wait(timeout=5)
                for _ in range(15):
                    store.set_status(goal.id, "done", actor="human")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        def assistant_worker() -> None:
            try:
                barrier.wait(timeout=5)
                for _ in range(15):
                    store.update_step(
                        goal.id, 1, status="done", actor="assistant", run_id="run-shared"
                    )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=human_worker)
        t2 = threading.Thread(target=assistant_worker)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert not t1.is_alive() and not t2.is_alive()
        assert errors == []

        final = store.get(goal.id)
        assert final is not None
        assert final.status == "done"
        assert final.status_seq == 1
        assert final.status_actor in ("human", "assistant")
        if final.status_actor == "human":
            assert final.status_run_id == ""
        else:
            assert final.status_run_id == "run-shared"


def test_rollback_in_write_tx_cannot_be_prematurely_committed_by_append_note(
    tmp_path: Path,
) -> None:
    """Negative control: a concurrent append_note on the same GoalStore instance must wait
    for _write_tx to finish/roll back instead of committing the uncommitted status write."""
    db_path = tmp_path / "goals.db"
    with closing(GoalStore(db_path)) as store:
        goal = store.create("Rollback isolation")
        tx_entered = threading.Event()
        note_started = threading.Event()
        note_done = threading.Event()
        errors: list[BaseException] = []

        def tx_writer() -> None:
            try:
                with store._write_tx():
                    store._conn.execute(
                        "UPDATE goals SET status = 'done', status_actor = 'assistant', "
                        "status_run_id = 'r-test', status_seq = status_seq + 1 WHERE id = ?",
                        (goal.id,),
                    )
                    tx_entered.set()
                    assert note_started.wait(timeout=5)
                    # Give thread B a brief window to attempt append_note while lock is held.
                    time.sleep(0.05)
                    raise RuntimeError("abort tx")
            except RuntimeError:
                pass
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        def note_writer() -> None:
            try:
                assert tx_entered.wait(timeout=5)
                note_started.set()
                store.append_note(goal.id, "concurrent note")
                note_done.set()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=tx_writer)
        t2 = threading.Thread(target=note_writer)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        assert not t1.is_alive() and not t2.is_alive()
        assert errors == []
        assert note_done.is_set()

    with closing(GoalStore(db_path)) as reader:
        final = reader.get(goal.id)
        assert final is not None
        assert final.status == "active"
        assert final.status_actor == "unknown"
        assert final.status_run_id == ""
        assert final.status_seq == 0
        assert "concurrent note" in final.notes


def test_shadow_observer_validates_actor(settings: Settings) -> None:
    observer = service_observer(settings)
    with pytest.raises(ValueError, match="status actor"):
        observer.begin_run("r1", goal_id="g1", source="test", goal_status_actor="bogus")
    with pytest.raises(ValueError, match="status actor"):
        observer.finish_run("r1", 1, state="completed", goal_status_actor="bogus")


def service_observer(settings: Settings) -> Any:
    from nanomuse.goals.shadow import ShadowGoalObserver

    return ShadowGoalObserver(settings.goal_shadow_db, enabled=True)
