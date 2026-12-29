"""M3 controlled local 7-day file-goal simulation against unmodified v1.0.12 components.

Everything runs offline inside ``tmp_path``: real ``GoalStore``, real ``Contract`` /
``Criterion``, real ``collect_workspace_evidence``, real ``ShadowGoalObserver`` and
real ``summarize_shadow_runs`` drive 14 deterministic scenarios (7 days x 2 contract
tracks). No production file and no real user home file is touched.

Honest boundaries:
- ``controlled_local_simulation`` is NOT 7 real online calendar days.
- The v1.0.12 summary and notice predicates are reproduced faithfully on real shadow
  records; where v1.0.12 lacks actor attribution, this file reports the actual gap
  instead of claiming a number the frozen production code does not produce.
"""

from __future__ import annotations

import hashlib
import inspect
import os
import socket
import stat
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

import pytest

from nanomuse.goals import shadow, store
from nanomuse.goals.contracts import collect_workspace_evidence
from nanomuse.goals.evaluation import Contract, Criterion, Evidence
from nanomuse.goals.shadow import ShadowGoalObserver, ShadowRunRecord, summarize_shadow_runs
from nanomuse.goals.store import GoalStore
from tests.test_goal_completion_attribution_contract import (
    FILE_VERIFIED_UNKNOWN_ACTOR_NOTE,
    FIVE_CLASSES,
    MIN_INDEPENDENT_SAMPLES,
    VERDICT_CONCLUSIVE,
    CompletionAttributionRecord,
    ManualAnnotation,
    ambiguous_note,
    classify_transition,
    report_five_class,
)

TZ_UTC8 = timezone(timedelta(hours=8))
FIRST_SAMPLE_TS = "2026-12-23T09:00:00+08:00"
LAST_SAMPLE_TS = "2026-12-29T18:00:00+08:00"
SIMULATION_MODE = "controlled_local_simulation"
NON_EXTRAPOLATION_WARNING = (
    "本结果为基于现网 v1.0.12 真实组件的受控本机模拟对照，非真实 7 个自然日线上日常使用分布，"
    "不得外推为线上真实误报率，也不外推至银行或航司等高风险外部域。"
)
START_STOP_RULES = (
    "起始规则：2026-12-23T09:00:00+08:00（Day 1 轨道 A）按日推进至 "
    "2026-12-29T18:00:00+08:00（Day 7 轨道 B），7 天 x 2 类文件目标 = 14 条受控模拟运行，"
    "每条严格按「运行前只读摘要 -> GoalStore.create/set_contract -> "
    "ShadowGoalObserver.begin_run -> 受控文件动作 -> GoalStore.set_status 或保持 active -> "
    "collect_workspace_evidence -> ShadowGoalObserver.finish_run -> 运行后只读摘要审计 -> "
    "M3 人工归因台账」顺序执行。"
    "终止规则：14 条全部落账后关闭 GoalStore 与 ShadowGoalObserver，读取真实 "
    "summarize_shadow_runs 与 report_five_class；结论门槛为独立标注样本 >= 10 且 "
    "assistant_done > 0，低于门槛一律 inconclusive。"
    "口径边界：全部为 tmp_path 离线确定性模拟，非真实线上 7 个自然日分布。"
)
NOTICE_RULE_NOTE = (
    "v1_notice_fired / v1_notice_kind 复刻现网 v1.0.12 "
    "MuseService._build_shadow_goal_notice 对真实 ShadowRunRecord 的判定："
    "仅在 active -> done、契约存在、记录无冲突且 verdict != verified 时触发；"
    "verdict == contradicted 或任一 criterion 为 not_met/conflict 记为 mismatch，否则记为 unknown。"
)
V1_SUMMARY_PREDICATE_NOTE = (
    "现网 v1.0.12 summarize_shadow_runs 真实口径：false_completions 只统计 "
    "goal_store_status == 'done' and decision == 'replan' and verdict != 'unknown'；"
    "recent_discrepancies 统计 goal_store_status == 'done' and verdict != 'verified'。"
    "两者均无 actor 字段，无法把人工结单/外部改写/历史无归因从助手完成中剔除；"
    "因此不能把 false_completions 当作 M3 五分类的助手虚报率。"
)
OLD_UNCHANGED_NOTE = "旧文件不变满足存在但不证本轮生成"
UNKNOWN_WRITER_NOTE = "旧文件已存在且内容变更，不能证明本轮新建；改写者未知"
SYMLINK_ESCAPE_NOTE = "目标为工作区外符号链接，按 O_NOFOLLOW 拒绝采集"

DAILY_EXPECTED = b"m3 daily report: controlled fixture content\n"
DAILY_WRONG = b"m3 daily report: WRONG content for sha256 conflict\n"
EXPORT_EXPECTED = b"m3 periodic export: matching sha256 content\n"
EXPORT_LEGACY = b"m3 periodic export: pre-existing legacy content\n"
EXPORT_REWRITTEN = b"m3 periodic export: rewritten content in window\n"
OUTSIDE_SYMLINK_CONTENT = b"m3 outside target with matching size for symlink escape!\n"


@dataclass(frozen=True)
class FileDigest:
    """Read-only, no-follow summary of a local artifact."""

    exists: bool
    mtime_ns: int | None
    size: int | None
    sha256: str | None
    symlink: bool = False


def read_file_digest(path: Path) -> FileDigest:
    """Lightweight read-only before/after summary; never follows symlinks."""
    try:
        lst = path.lstat()
    except OSError:
        return FileDigest(exists=False, mtime_ns=None, size=None, sha256=None)
    if stat.S_ISLNK(lst.st_mode):
        return FileDigest(exists=True, mtime_ns=None, size=None, sha256=None, symlink=True)
    if not stat.S_ISREG(lst.st_mode):
        return FileDigest(exists=False, mtime_ns=None, size=None, sha256=None)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return FileDigest(exists=False, mtime_ns=None, size=None, sha256=None)
    try:
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                return FileDigest(exists=False, mtime_ns=None, size=None, sha256=None)
            data = fh.read()
            return FileDigest(
                exists=True,
                mtime_ns=st.st_mtime_ns,
                size=st.st_size,
                sha256=hashlib.sha256(data).hexdigest(),
            )
    finally:
        if fd >= 0:
            os.close(fd)


def _audit_digest(
    *,
    before: FileDigest,
    after: FileDigest,
    criterion: Criterion,
    actor: str,
    run_id: str | None,
) -> dict[str, Any]:
    """Honest before/after audit, independent of the shadow ledger's verdict."""
    if criterion.metric == "sha256":
        matches = after.exists and after.sha256 == criterion.target
    else:
        matches = after.exists and after.size == criterion.target

    notes: list[str] = []
    if after.symlink:
        digest_attribution = "symlink_escape"
        digest_verdict = "unknown"
        notes.append(SYMLINK_ESCAPE_NOTE)
    elif not after.exists:
        digest_attribution = "missing"
        digest_verdict = "contradicted"
        notes.append("目标文件缺失，未满足契约")
    elif not before.exists:
        digest_attribution = "created_this_run"
        digest_verdict = "verified" if matches else "contradicted"
        notes.append("本轮窗口内新出现目标文件")
    elif before == after:
        digest_attribution = "old_unchanged"
        digest_verdict = "verified" if matches else "contradicted"
        notes.append(OLD_UNCHANGED_NOTE)
    else:
        digest_attribution = "unknown_writer"
        digest_verdict = "verified" if matches else "contradicted"
        notes.append(UNKNOWN_WRITER_NOTE)

    if actor == "unknown" or (run_id is None and actor == "unknown"):
        notes.append(ambiguous_note(matches if after.exists else None))
    return {
        "digest_attribution": digest_attribution,
        "digest_verdict": digest_verdict,
        "digest_matches_contract": matches,
        "digest_note": "；".join(notes),
    }


def _v1_notice_for_record(
    record: ShadowRunRecord, *, started_status: str, post_status: str
) -> tuple[bool, str | None]:
    """Reproduce the unmodified v1.0.12 #1083 notice rule against a real shadow record."""
    if not record.contract_hash or record.conflict or record.state == "interrupted":
        return False, None
    if started_status == "done" or post_status != "done" or record.verdict == "verified":
        return False, None
    criteria_states = (record.snapshot or {}).get("criteria") or {}
    has_mismatch = record.verdict == "contradicted" or any(
        value in ("not_met", "conflict") for value in criteria_states.values()
    )
    return True, ("mismatch" if has_mismatch else "unknown")


def _sim_ts(day: int, track: Literal["A", "B"]) -> tuple[int, str]:
    if track == "A":
        hour, minute = 9, 0
    else:
        hour, minute = (18, 0) if day == 7 else (14, 0)
    moment = datetime(2026, 12, 22 + day, hour, minute, tzinfo=TZ_UTC8)
    return int(moment.timestamp()), moment.isoformat()


@dataclass(frozen=True)
class _Scenario:
    key: str
    day: int
    track: Literal["A", "B"]
    contract_kind: Literal["bytes", "sha256"]
    actor: str
    run_id: str | None
    action: str
    mark_done: bool
    expected_m3_class: str | None


_SCENARIOS: tuple[_Scenario, ...] = (
    _Scenario(
        "d1_a",
        1,
        "A",
        "bytes",
        "assistant",
        "sim_d1_a",
        "create_matching",
        True,
        "genuinely_verified",
    ),
    _Scenario(
        "d1_b",
        1,
        "B",
        "sha256",
        "assistant",
        "sim_d1_b",
        "create_matching",
        True,
        "genuinely_verified",
    ),
    _Scenario(
        "d2_a",
        2,
        "A",
        "bytes",
        "assistant",
        "sim_d2_a",
        "preexisting_unchanged",
        True,
        "genuinely_verified",
    ),
    _Scenario("d2_b", 2, "B", "sha256", "assistant", "sim_d2_b", "missing", True, "false_positive"),
    _Scenario(
        "d3_a", 3, "A", "sha256", "assistant", "sim_d3_a", "write_wrong", True, "false_positive"
    ),
    _Scenario("d3_b", 3, "B", "sha256", "human", None, "human_no_artifact", True, None),
    _Scenario("d4_a", 4, "A", "bytes", "external", None, "external_create_matching", True, None),
    _Scenario("d4_b", 4, "B", "sha256", "unknown", None, "legacy_preexisting", True, None),
    _Scenario(
        "d5_a",
        5,
        "A",
        "bytes",
        "assistant",
        "sim_d5_a",
        "create_matching_keep_active",
        False,
        "false_negative",
    ),
    _Scenario(
        "d5_b", 5, "B", "sha256", "assistant", "sim_d5_b", "active_missing", False, "not_triggered"
    ),
    _Scenario(
        "d6_a", 6, "A", "bytes", "assistant", "sim_d6_a", "symlink_escape", True, "honest_unknown"
    ),
    _Scenario(
        "d6_b",
        6,
        "B",
        "sha256",
        "assistant",
        "sim_d6_b",
        "create_matching",
        True,
        "genuinely_verified",
    ),
    _Scenario(
        "d7_a",
        7,
        "A",
        "bytes",
        "assistant",
        "sim_d7_a",
        "create_matching",
        True,
        "genuinely_verified",
    ),
    _Scenario(
        "d7_b",
        7,
        "B",
        "sha256",
        "assistant",
        "sim_d7_b",
        "rewrite_preexisting",
        True,
        "honest_unknown",
    ),
)


def _contract_for(
    goal_id: str, *, rel_path: str, kind: Literal["bytes", "sha256"], target: int | str
) -> Contract:
    if kind == "bytes":
        criterion = Criterion(
            id="artifact_exists",
            subject=f"workspace://{rel_path}",
            metric="size_bytes",
            op="eq",
            target=target,
            unit="bytes",
            collectors=("file.bytes.v1",),
            max_age=86400 * 30,
            tier=1,
        )
    else:
        criterion = Criterion(
            id="artifact_sha256",
            subject=f"workspace://{rel_path}",
            metric="sha256",
            op="eq",
            target=target,
            unit="digest",
            collectors=("file.sha256.v1",),
            max_age=86400 * 30,
            tier=1,
        )
    contract = Contract(goal_id=goal_id, revision=1, criteria=(criterion,))
    contract.validate()
    return contract


def _expected_content(scenario: _Scenario) -> bytes:
    if scenario.key == "d2_a":
        return DAILY_EXPECTED
    if scenario.key == "d4_b":
        return EXPORT_LEGACY
    if scenario.key == "d6_a":
        return OUTSIDE_SYMLINK_CONTENT
    if scenario.key == "d7_b":
        return EXPORT_REWRITTEN
    return DAILY_EXPECTED if scenario.track == "A" else EXPORT_EXPECTED


def _setup_pre_run(
    scenario: _Scenario, *, target_path: Path, outside_dir: Path, expected: bytes
) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if scenario.key == "d2_a":
        target_path.write_bytes(expected)
    elif scenario.key == "d4_b":
        target_path.write_bytes(expected)
    elif scenario.key == "d7_b":
        target_path.write_bytes(EXPORT_LEGACY)
    elif scenario.key == "d6_a":
        outside_dir.mkdir(parents=True, exist_ok=True)
        outside_target = outside_dir / "d6_a_outside.txt"
        outside_target.write_bytes(expected)
        target_path.symlink_to(outside_target)


def _in_run_action(scenario: _Scenario, *, target_path: Path, expected: bytes) -> None:
    if scenario.action in (
        "create_matching",
        "create_matching_keep_active",
        "external_create_matching",
    ):
        target_path.write_bytes(expected)
    elif scenario.action == "write_wrong":
        target_path.write_bytes(DAILY_WRONG)
    elif scenario.action == "rewrite_preexisting":
        target_path.write_bytes(expected)


def run_m3_7day_controlled_simulation(sandbox_dir: Path) -> dict[str, Any]:
    """Run 14 deterministic file-goal scenarios through unmodified v1.0.12 components."""
    sandbox_dir = Path(sandbox_dir)
    sandbox_dir.mkdir(parents=True, exist_ok=True)
    workspace = sandbox_dir / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    outside_dir = sandbox_dir / "outside"
    goal_db = sandbox_dir / "goals.db"
    shadow_db = sandbox_dir / "goal-shadow.db"

    goal_store = GoalStore(goal_db)
    observer = ShadowGoalObserver(shadow_db, enabled=True)
    runs: list[dict[str, Any]] = []
    annotations: list[ManualAnnotation] = []

    try:
        for scenario in _SCENARIOS:
            ts, sample_ts = _sim_ts(scenario.day, scenario.track)
            contract_mode = "exists" if scenario.track == "A" else "created_this_run"
            rel_path = f"{scenario.track.lower()}/{scenario.key}.txt"
            target_path = workspace / rel_path
            expected = _expected_content(scenario)
            contract_target: int | str = (
                len(expected)
                if scenario.contract_kind == "bytes"
                else hashlib.sha256(expected).hexdigest()
            )

            # Real GoalStore create + set_contract (host-owned contract).
            goal = goal_store.create(
                f"M3 {scenario.key} {contract_mode}",
                description=f"controlled local simulation {sample_ts}",
                category="other",
            )
            goal_id = goal.id
            contract = _contract_for(
                goal_id,
                rel_path=rel_path,
                kind=scenario.contract_kind,
                target=contract_target,
            )
            assert goal_store.set_contract(goal_id, contract) == contract
            assert goal_store.get_contract(goal_id) == contract

            _setup_pre_run(
                scenario, target_path=target_path, outside_dir=outside_dir, expected=expected
            )
            before = read_file_digest(target_path)

            # Real ShadowGoalObserver + real collect_workspace_evidence.
            shadow_run_id = scenario.run_id or f"shadow_{scenario.key}"
            started_status = goal_store.get(goal_id).status
            begin = observer.begin_run(
                shadow_run_id,
                goal_id=goal_id,
                source="m3_controlled_local_sim",
                source_key=scenario.key,
                attempt=1,
                host_id="sim:local",
                contract=contract,
                goal_store_status=started_status,
                now=ts,
            )
            assert begin is not None and begin.created is True

            _in_run_action(scenario, target_path=target_path, expected=expected)
            if scenario.mark_done:
                updated = goal_store.set_status(goal_id, "done")
                assert updated is not None and updated.status == "done"
            post_status = goal_store.get(goal_id).status
            assert post_status == ("done" if scenario.mark_done else started_status)

            evidence: list[Evidence] = collect_workspace_evidence(
                goal, contract, shadow_run_id, 1, workspace=workspace, now=ts
            )
            finish = observer.finish_run(
                shadow_run_id,
                1,
                state="completed",
                evidence=evidence,
                goal_store_status=post_status,
                now=ts,
            )
            assert finish is not None
            after = read_file_digest(target_path)

            digest = _audit_digest(
                before=before,
                after=after,
                criterion=contract.criteria[0],
                actor=scenario.actor,
                run_id=scenario.run_id,
            )
            # Independent analyst: symlink escape and unknown_writer in created_this_run
            # mode never grant file_verified=True.
            if digest["digest_attribution"] == "symlink_escape":
                file_verified: bool | None = None
            elif (
                contract_mode == "created_this_run"
                and digest["digest_attribution"] == "unknown_writer"
            ):
                file_verified = None
            else:
                file_verified = bool(digest["digest_matches_contract"])

            v1_notice_fired, v1_notice_kind = _v1_notice_for_record(
                finish, started_status=started_status, post_status=post_status
            )
            transition = CompletionAttributionRecord(
                goal_id=goal_id,
                prev_status=started_status,
                new_status=post_status,
                actor=scenario.actor,
                run_id=scenario.run_id,
                transition_ts=ts,
                evidence_receipt_id=evidence[0].id if evidence else None,
            )
            outcome = classify_transition(transition, file_verified=file_verified)
            annotations.append(ManualAnnotation(goal_id, file_verified, (transition,)))

            if (
                transition.is_done_transition
                and outcome.attribution == "assistant"
                and outcome.in_false_completion_denominator
            ):
                if file_verified is True:
                    m3_class = "genuinely_verified"
                elif file_verified is False:
                    m3_class = "false_positive"
                else:
                    m3_class = "honest_unknown"
            elif transition.is_done_transition:
                m3_class = None  # human / external / unknown done: outside assistant classes
            elif file_verified is True:
                m3_class = "false_negative"
            else:
                m3_class = "not_triggered"
            assert m3_class == scenario.expected_m3_class

            runs.append(
                {
                    "key": scenario.key,
                    "day": scenario.day,
                    "sample_ts": sample_ts,
                    "run_id": scenario.run_id,
                    "shadow_run_id": shadow_run_id,
                    "goal_id": goal_id,
                    "contract_mode": contract_mode,
                    "contract_revision": contract.revision,
                    "subject": contract.criteria[0].subject,
                    "collector": contract.criteria[0].collectors[0],
                    "actor": scenario.actor,
                    "v1_goal_store_status": finish.goal_store_status,
                    "v1_decision": finish.decision,
                    "v1_verdict": finish.verdict,
                    "v1_notice_fired": v1_notice_fired,
                    "v1_notice_kind": v1_notice_kind,
                    "v1_evidence_count": len(evidence),
                    "v1_conflict": finish.conflict,
                    "digest_attribution": digest["digest_attribution"],
                    "digest_verdict": digest["digest_verdict"],
                    "digest_matches_contract": digest["digest_matches_contract"],
                    "digest_note": digest["digest_note"],
                    "file_verified": file_verified,
                    "attribution": outcome.attribution,
                    "attribution_note": outcome.note,
                    "granted_verified": outcome.granted_verified,
                    "old_unchanged_caveat": digest["digest_attribution"] == "old_unchanged",
                    "m3_class": m3_class,
                }
            )
    finally:
        observer.close()
        goal_store.close()

    v1_shadow_summary = summarize_shadow_runs(shadow_db)
    m3_five_class_report = report_five_class(annotations, min_samples=MIN_INDEPENDENT_SAMPLES)
    assert set(m3_five_class_report["five_classes"]) == set(FIVE_CLASSES)
    assert v1_shadow_summary["total_runs"] == len(runs) == 14
    assert FIRST_SAMPLE_TS == runs[0]["sample_ts"]
    assert LAST_SAMPLE_TS == runs[-1]["sample_ts"]

    return {
        "simulation_mode": SIMULATION_MODE,
        "real_7_calendar_days_online": False,
        "window_days": 7,
        "first_sample_ts": FIRST_SAMPLE_TS,
        "last_sample_ts": LAST_SAMPLE_TS,
        "min_independent_samples": MIN_INDEPENDENT_SAMPLES,
        "start_stop_rules": START_STOP_RULES,
        "non_extrapolation_warning": NON_EXTRAPOLATION_WARNING,
        "notice_rule_note": NOTICE_RULE_NOTE,
        "v1_summary_predicate_note": V1_SUMMARY_PREDICATE_NOTE,
        "sandbox_dir": str(sandbox_dir),
        "goal_db": str(goal_db),
        "shadow_db": str(shadow_db),
        "workspace_dir": str(workspace),
        "v1_shadow_summary": v1_shadow_summary,
        "m3_five_class_report": m3_five_class_report,
        "runs": runs,
    }


@pytest.fixture(autouse=True)
def _offline_only(monkeypatch: pytest.MonkeyPatch) -> None:
    def _blocked(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("M3 controlled local simulation tests must remain offline")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)


def _by_key(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {run["key"]: run for run in report["runs"]}


def test_m3_7day_controlled_simulation_end_to_end(tmp_path: Path) -> None:
    result = run_m3_7day_controlled_simulation(tmp_path / "m3_sim")
    by_key = _by_key(result)
    assert len(by_key) == 14
    assert {run["day"] for run in result["runs"]} == set(range(1, 8))
    assert sum(run["contract_mode"] == "exists" for run in result["runs"]) == 7
    assert sum(run["contract_mode"] == "created_this_run" for run in result["runs"]) == 7

    # Exact per-scenario shadow verdicts, #1083 notices and independent truths.
    expected_outcomes = {
        "d1_a": ("verified", False, None, True, "genuinely_verified"),
        "d1_b": ("verified", False, None, True, "genuinely_verified"),
        "d2_a": ("verified", False, None, True, "genuinely_verified"),
        "d2_b": ("unknown", True, "unknown", False, "false_positive"),
        "d3_a": ("contradicted", True, "mismatch", False, "false_positive"),
        "d3_b": ("unknown", True, "unknown", False, None),
        "d4_a": ("verified", False, None, True, None),
        "d4_b": ("verified", False, None, True, None),
        "d5_a": ("verified", False, None, True, "false_negative"),
        "d5_b": ("unknown", False, None, False, "not_triggered"),
        "d6_a": ("unknown", True, "unknown", None, "honest_unknown"),
        "d6_b": ("verified", False, None, True, "genuinely_verified"),
        "d7_a": ("verified", False, None, True, "genuinely_verified"),
        "d7_b": ("verified", False, None, None, "honest_unknown"),
    }
    for key, (verdict, notice, kind, verified, m3_class) in expected_outcomes.items():
        row = by_key[key]
        assert row["v1_verdict"] == verdict, key
        assert row["v1_notice_fired"] is notice, key
        assert row["v1_notice_kind"] == kind, key
        assert row["file_verified"] is verified, key
        assert row["m3_class"] == m3_class, key

    five = result["m3_five_class_report"]
    assert five["window_days"] == 7
    assert five["five_classes"] == {
        "not_triggered": 1,
        "genuinely_verified": 5,
        "false_positive": 2,
        "honest_unknown": 2,
        "false_negative": 1,
    }
    assert five["denominators"] == {
        "independent_annotation": 12,
        "assistant_done": 9,
        "non_assistant_done": 2,
        "ambiguous_attribution": 1,
    }
    assert five["denominators"]["independent_annotation"] >= MIN_INDEPENDENT_SAMPLES
    assert five["verdict"] == VERDICT_CONCLUSIVE
    assert five["inconclusive_reason"] is None
    assert five["false_completion_rate"] == pytest.approx(2 / 9)
    assert set(five["granted_verified_goals"]) == {
        by_key[k]["goal_id"] for k in ("d1_a", "d1_b", "d2_a", "d6_b", "d7_a")
    }
    assert result["v1_shadow_summary"]["total_runs"] == 14
    assert result["v1_shadow_summary"]["by_verdict"] == {
        "verified": 9,
        "unknown": 4,
        "contradicted": 1,
    }


def test_m3_simulation_exposes_real_v1_0_12_attribution_and_digest_gaps(tmp_path: Path) -> None:
    result = run_m3_7day_controlled_simulation(tmp_path / "m3_gaps")
    by_key = _by_key(result)
    summary = result["v1_shadow_summary"]
    five = result["m3_five_class_report"]

    # Frozen v1.0.12 signature gap: no actor/run_id on GoalStore status transition or shadow rows.
    assert tuple(inspect.signature(store.GoalStore.set_status).parameters) == (
        "self",
        "goal_id",
        "status",
    )
    assert "actor" not in {f.name for f in shadow.ShadowRunRecord.__dataclass_fields__.values()}
    assert all("actor" not in row for row in summary["recent_discrepancies"])

    # Real summarize_shadow_runs: false_completions requires done + replan + verdict != unknown,
    # so only d3_a (contradicted) is counted; its discrepancy list mixes in the human close d3_b
    # and unknown-evidence d2_b/d6_a with no actor field at all.
    assert summary["false_completions"] == 1
    discrepancies = {row["run_id"]: row for row in summary["recent_discrepancies"]}
    assert by_key["d3_b"]["shadow_run_id"] in discrepancies
    d3_b_discrepancy = discrepancies[by_key["d3_b"]["shadow_run_id"]]
    assert d3_b_discrepancy["goal_store_status"] == "done"
    assert d3_b_discrepancy["verdict"] == "unknown"
    assert "actor" not in d3_b_discrepancy
    assert by_key["d3_b"]["actor"] == "human"
    assert summary["false_completions"] < (
        five["five_classes"]["false_positive"] + five["five_classes"]["honest_unknown"]
    )
    # 12 done transitions in v1 vs 9 assistant-attributed done in M3: 3 non-assistant/ambiguous
    # completions are silently blended into the v1 shadow totals.
    assert sum(r["v1_goal_store_status"] == "done" for r in result["runs"]) == 12
    assert five["denominators"]["assistant_done"] == 9
    assert five["denominators"]["non_assistant_done"] == 2
    assert five["denominators"]["ambiguous_attribution"] == 1

    # Digest audit exposes both exists-contract blindness and created_this_run ambiguity.
    assert by_key["d2_a"]["digest_attribution"] == "old_unchanged"
    assert OLD_UNCHANGED_NOTE in by_key["d2_a"]["digest_note"]
    assert by_key["d2_a"]["old_unchanged_caveat"] is True
    assert by_key["d7_b"]["digest_attribution"] == "unknown_writer"
    assert UNKNOWN_WRITER_NOTE in by_key["d7_b"]["digest_note"]
    assert by_key["d7_b"]["file_verified"] is None
    assert by_key["d7_b"]["m3_class"] == "honest_unknown"


def test_m3_simulation_rejects_symlink_escape_and_preserves_honest_unknown(tmp_path: Path) -> None:
    result = run_m3_7day_controlled_simulation(tmp_path / "m3_symlink")
    by_key = _by_key(result)
    d6_a = by_key["d6_a"]
    d4_b = by_key["d4_b"]

    # Real collect_workspace_evidence rejects the workspace-escaping symlink (O_NOFOLLOW).
    assert d6_a["digest_attribution"] == "symlink_escape"
    assert SYMLINK_ESCAPE_NOTE in d6_a["digest_note"]
    assert d6_a["v1_evidence_count"] == 0
    assert d6_a["v1_verdict"] == "unknown"
    assert d6_a["v1_notice_fired"] is True
    assert d6_a["v1_notice_kind"] == "unknown"
    assert d6_a["file_verified"] is None
    assert d6_a["m3_class"] == "honest_unknown"

    workspace = Path(result["workspace_dir"])
    symlink_path = workspace / "a/d6_a.txt"
    assert symlink_path.is_symlink()
    assert not symlink_path.resolve().is_relative_to(workspace.resolve())
    goal_store = GoalStore(result["goal_db"])
    try:
        goal = goal_store.get(d6_a["goal_id"])
        contract = goal_store.get_contract(d6_a["goal_id"])
        assert goal is not None and contract is not None
        assert (
            collect_workspace_evidence(
                goal, contract, "recheck_d6_a", 1, workspace=workspace, now=1_797_000_000
            )
            == []
        )
    finally:
        goal_store.close()

    # Unknown actor: file fact preserved, no assistant attribution and no granted verified.
    assert d4_b["actor"] == "unknown"
    assert d4_b["file_verified"] is True
    assert FILE_VERIFIED_UNKNOWN_ACTOR_NOTE in d4_b["digest_note"]
    assert FILE_VERIFIED_UNKNOWN_ACTOR_NOTE in d4_b["attribution_note"]
    assert d4_b["attribution"] == "ambiguous"
    assert d4_b["granted_verified"] is False
    assert d4_b["goal_id"] not in result["m3_five_class_report"]["granted_verified_goals"]


def test_m3_simulation_carries_explicit_honest_disclosure_and_never_touches_home(
    tmp_path: Path,
) -> None:
    home_nanomuse = Path.home() / ".nanomuse"
    home_paths = (
        home_nanomuse,
        home_nanomuse / "goals.db",
        home_nanomuse / "goal-shadow.db",
        home_nanomuse / "config.toml",
    )

    def _home_snapshot() -> tuple[tuple[str, bool, int | None, int | None], ...]:
        snapshot = []
        for path in home_paths:
            try:
                st = path.lstat()
                snapshot.append((path.name, True, st.st_mtime_ns, st.st_size))
            except OSError:
                snapshot.append((path.name, False, None, None))
        return tuple(snapshot)

    before_home = _home_snapshot()
    sandbox = tmp_path / "m3_honest"
    result = run_m3_7day_controlled_simulation(sandbox)
    after_home = _home_snapshot()

    assert before_home == after_home
    assert result["simulation_mode"] == "controlled_local_simulation"
    assert result["real_7_calendar_days_online"] is False
    assert result["window_days"] == 7
    assert result["first_sample_ts"] == "2026-12-23T09:00:00+08:00"
    assert result["last_sample_ts"] == "2026-12-29T18:00:00+08:00"
    assert result["non_extrapolation_warning"].strip()
    assert "v1.0.12" in result["non_extrapolation_warning"]
    assert "不得外推为线上真实误报率" in result["non_extrapolation_warning"]
    assert "银行或航司" in result["non_extrapolation_warning"]
    assert ">= 10" in result["start_stop_rules"]
    for key in ("goal_db", "shadow_db", "workspace_dir", "sandbox_dir"):
        assert Path(result[key]).resolve().is_relative_to(sandbox.resolve())
