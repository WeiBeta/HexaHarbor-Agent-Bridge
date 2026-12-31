"""Offline result-integrity and manual recovery regressions."""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from agent_bridge.adapters.codex import CodexAdapter
from agent_bridge.adapters.fake import FakeAdapter
from agent_bridge.empty_turn_recovery import empty_turn_recovery_blocks
from agent_bridge.models import TurnResult
from agent_bridge.paths import receipt_path, result_path, state_path
from agent_bridge.registry import Registry

THREAD = "12345678-9abc-7def-8123-010000000000"


@pytest.mark.parametrize("text,error", [("", None), ("汉🙂\r\nwith CR\r" * 820, "fixture failure")])
async def test_result_bytes_identity_pages_receipt_and_reopen(bridge_home, tmp_path, monkeypatch, text, error):
    async def fake_turn(*_):
        return TurnResult(text=text, error=error)

    monkeypatch.setattr(FakeAdapter, "run_turn", fake_turn)
    reg = Registry.create(bridge_home)
    await reg.start()
    try:
        request_id = str(uuid4())
        dispatched = await reg.dispatch_ticket("fake", "fixture", str(tmp_path), request_id=request_id, max_chars=781)
        task_id = dispatched["task_id"]
        raw = text.encode("utf-8")
        expected = (len(raw), hashlib.sha256(raw).hexdigest())
        assert dispatched["status"] == ("failed" if error else "completed")
        assert dispatched["persisted"] and dispatched["result_complete"]
        assert dispatched["result_integrity"] == "verified"
        assert result_path(task_id, bridge_home).read_bytes() == raw
        receipt = json.loads(receipt_path(task_id, bridge_home).read_bytes())
        assert (receipt["result_bytes"], receipt["result_sha256"]) == expected

        page = dispatched
        pieces = []
        while True:
            assert (page["result_bytes"], page["result_sha256"]) == expected
            pieces.append(page["result_text"])
            if not page["has_more"]:
                break
            page = await reg.get_result(task_id, cursor=page["next_cursor"], max_chars=781)
        assert "".join(pieces).encode("utf-8") == raw
        reused = await reg.dispatch_task("fake", "fixture", str(tmp_path), request_id=request_id)
        assert reused["reused"] and reused["task_id"] == task_id
        await reg.ack_task(task_id)
    finally:
        await reg.stop()

    reopened = Registry.create(bridge_home)
    await reopened.start()
    try:
        retained = await reopened.get_result(task_id)
        assert retained["acked"] and retained["result_integrity"] == "verified"
        assert (retained["result_bytes"], retained["result_sha256"]) == expected
    finally:
        await reopened.stop()


@pytest.mark.parametrize(
    "damage,expected",
    [("truncated", "mismatch"), ("swapped", "mismatch"), ("missing", "missing"), ("legacy", "legacy_unverified")],
)
async def test_result_integrity_refuses_unbound_rewritten_artifact(
    bridge_home, tmp_path, monkeypatch, damage, expected
):
    async def fake_turn(_, session, task):
        return TurnResult(text=task.message)

    monkeypatch.setattr(FakeAdapter, "run_turn", fake_turn)
    reg = Registry.create(bridge_home)
    await reg.start()
    own = "first"
    foreign = "other"
    try:
        first = await reg.dispatch_ticket("fake", own, str(tmp_path))
        second = await reg.dispatch_ticket("fake", foreign, str(tmp_path))
    finally:
        await reg.stop()

    path = result_path(first["task_id"], bridge_home)
    if damage == "missing":
        path.unlink()
    elif damage == "truncated":
        path.write_bytes(own.encode()[:-1])
    elif damage == "swapped":
        path.write_bytes(result_path(second["task_id"], bridge_home).read_bytes())
    else:
        state = state_path(bridge_home)
        content = json.loads(state.read_bytes())
        for row in content["tasks"]:
            if row["task_id"] == first["task_id"]:
                for key in ("result_bytes", "result_sha256", "result_stored"):
                    del row[key]
        state.write_text(json.dumps(content), encoding="utf-8")

    reopened = Registry.create(bridge_home)
    await reopened.start()
    try:
        view = await reopened.get_result(first["task_id"])
        assert view["result_integrity"] == expected
        assert not view["result_complete"] and view["result_text"] == own
        assert view["result_sha256"] == (None if damage == "legacy" else first["result_sha256"])
        assert view["result_bytes"] == (None if damage == "legacy" else len(own))
        assert view["result_source"] == ("artifact" if damage == "legacy" else "legacy_state")
        if damage != "legacy":
            later = await reopened.get_result(first["task_id"], cursor=2)
            assert later["result_integrity"] == expected and later["result_text"] == ""
            assert not later["has_more"] and later["result_sha256"] == first["result_sha256"]
        assert (await reopened.get_result(second["task_id"]))["result_text"] == foreign
    finally:
        await reopened.stop()


def install_worker(path, monkeypatch, *, frames=(), exit_code=1, stderr="", include_thread=True, body=""):
    stream = [
        *([{"type": "thread.started", "thread_id": THREAD}] if include_thread else []),
        {"type": "turn.started"},
        *frames,
        # The text is deliberately ambiguous. Only the independent provider
        # record below, never this text, can identify a transient 429.
        {"type": "turn.failed", "error": {"message": "ambiguous error 429 / quota / approval"}},
    ]
    script = (
        "import sys\nsys.stdin.read()\n"
        + body
        + "".join(f"print({(row if isinstance(row, str) else json.dumps(row))!r}, flush=True)\n" for row in stream)
        + f"sys.stderr.write({stderr!r})\nsys.exit({exit_code})\n"
    )
    path.write_text(script, encoding="utf-8")
    monkeypatch.setattr(CodexAdapter, "_build_cmd", lambda *args: [sys.executable, "-I", "-B", str(path)])


def trusted_host_sample(result):
    bridge = result["retry_evidence"]
    bound = {key: bridge[key] for key in ("task_id", "session_id", "native_session_id")}
    route = {key: bridge[key] for key in ("agent", "cwd", "requested_permission_mode", "readonly", "model", "effort")}
    now = datetime.fromisoformat(result["finished_at"]) + timedelta(seconds=10)
    host = {
        "provider": {
            **bound,
            "evidence_ref": "fixture-provider",
            "source": "upstream_response",
            "http_status": 429,
            "classification": "transient_rate_limit",
            "retry_not_before": (now - timedelta(seconds=1)).isoformat(),
        },
        "activity": {
            **bound,
            "evidence_ref": "fixture-audit",
            "source": "complete_host_activity_audit",
            "tool_starts": 0,
            "deliveries": 0,
            "writes": 0,
        },
        "route": {
            **bound,
            **route,
            "evidence_ref": "fixture-routing",
            "source": "live_host_binding",
            "owner_and_native_thread": "same_and_resumable",
        },
        "debit": {
            **bound,
            "evidence_ref": "fixture-durable-predebit",
            "state": "durably_reserved",
            "deadline": (now + timedelta(minutes=2)).isoformat(),
            "minimum_window_sec": 60,
            "attempts_before": 0,
            "attempts_after": 1,
            "attempt_limit": 1,
            "new_request_id": str(uuid4()),
        },
    }
    return host, now


async def test_bridge_429_evidence_and_five_gates(bridge_home, tmp_path, monkeypatch):
    install_worker(tmp_path / "worker.py", monkeypatch)
    reg = Registry.create(bridge_home)
    await reg.start()
    try:
        request_id = str(uuid4())
        failed = await reg.dispatch_ticket("codex", "fixture", str(tmp_path), readonly=True, request_id=request_id)
        evidence = failed["retry_evidence"]
        assert evidence["native_session_id"] == THREAD and evidence["original_request_id"] == request_id
        assert evidence["worker_exit_code"] == 1
        assert failed["status"] == "failed" and failed["result_bytes"] == 0
        assert not reg._adapters[failed["session_id"]]._procs

        trusted, now = trusted_host_sample(failed)
        assert empty_turn_recovery_blocks(failed, trusted, now=now) == ()
        assert empty_turn_recovery_blocks(failed, {}, now=now) == (
            "upstream_transient_429",
            "independent_no_side_effects",
            "same_live_route",
            "durable_budget_and_cooldown",
        )
        for section, key, value, gate in [
            ("provider", "classification", "quota_exhausted", "upstream_transient_429"),
            ("provider", "classification", "approval_rejected", "upstream_transient_429"),
            ("provider", "classification", "authentication_rejected", "upstream_transient_429"),
            ("provider", "classification", "tool_failure", "upstream_transient_429"),
            ("provider", "classification", "unknown", "upstream_transient_429"),
            ("provider", "source", "message_text", "upstream_transient_429"),
            ("provider", "http_status", "429", "upstream_transient_429"),
            ("provider", "retry_not_before", (now + timedelta(seconds=1)).isoformat(), "durable_budget_and_cooldown"),
            ("activity", "tool_starts", 1, "independent_no_side_effects"),
            ("activity", "deliveries", None, "independent_no_side_effects"),
            ("activity", "writes", 1, "independent_no_side_effects"),
            ("activity", "source", "caller_checkbox", "independent_no_side_effects"),
            ("route", "owner_and_native_thread", "unknown", "same_live_route"),
            ("route", "cwd", "different-workspace", "same_live_route"),
            ("route", "requested_permission_mode", "yolo", "same_live_route"),
            ("route", "native_session_id", str(uuid4()), "same_live_route"),
            ("debit", "state", "not_yet_reserved", "durable_budget_and_cooldown"),
            ("debit", "attempt_limit", 0, "durable_budget_and_cooldown"),
            ("debit", "deadline", now.isoformat(), "durable_budget_and_cooldown"),
            ("debit", "new_request_id", request_id, "durable_budget_and_cooldown"),
        ]:
            invalid = {**trusted, section: {**trusted[section], key: value}}
            assert empty_turn_recovery_blocks(failed, invalid, now=now) == (gate,)
        assert empty_turn_recovery_blocks({**failed, "persisted": False}, trusted, now=now) == (
            "durable_failure_and_worker_exit",
        )

        reused = await reg.dispatch_task("codex", "fixture", str(tmp_path), readonly=True, request_id=request_id)
        assert reused["reused"] and failed["task_id"] == reused["task_id"]
        assert len(reg.tasks) == 1
        assert not (await reg.get_result(failed["task_id"]))["acked"]
        path = receipt_path(failed["task_id"], bridge_home)
        original = path.read_bytes()
        conflicting = json.loads(original)
        path.write_text(json.dumps({**conflicting, "session_id": "different"}), encoding="utf-8")
        try:
            assert "retry_evidence" not in await reg.get_result(failed["task_id"])
        finally:
            path.write_bytes(original)
        second = await reg.dispatch_ticket(
            "codex", "fixture", str(tmp_path), readonly=True, session_id=failed["session_id"], request_id=str(uuid4())
        )
        assert second["task_id"] != failed["task_id"]
        assert "retry_evidence" not in await reg.get_result(failed["task_id"])
    finally:
        await reg.stop()

    reopened = Registry.create(bridge_home)
    await reopened.start()
    try:
        assert "retry_evidence" not in await reopened.get_result(second["task_id"])
    finally:
        await reopened.stop()


@pytest.mark.parametrize(
    "case",
    [
        {"include_thread": False},
        {"frames": [{"type": "item.started", "item": {"type": "command_execution", "id": "work"}}]},
        {"frames": [{"type": "item.completed", "item": {"type": "agent_message", "text": "partial", "id": "m"}}]},
        {"frames": ['{"type":"error","message":"cut']},
        {"exit_code": 0},
        {"stderr": "unclassified diagnostics"},
    ],
)
async def test_unproven_empty_failure_does_not_produce_retry_evidence(bridge_home, tmp_path, monkeypatch, case):
    install_worker(tmp_path / "worker.py", monkeypatch, **case)
    reg = Registry.create(bridge_home)
    await reg.start()
    try:
        observed = await reg.dispatch_ticket("codex", "fixture", str(tmp_path), readonly=True)
        assert observed["status"] == "failed" and "retry_evidence" not in observed
    finally:
        await reg.stop()


async def test_empty_stream_with_workspace_write_has_no_retry_evidence(bridge_home, tmp_path, monkeypatch):
    install_worker(
        tmp_path / "worker.py",
        monkeypatch,
        body="from pathlib import Path\nPath('unreported.txt').write_text('fixture', encoding='utf-8')\n",
    )
    reg = Registry.create(bridge_home)
    await reg.start()
    try:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        observed = await reg.dispatch_ticket("codex", "fixture", str(workspace), readonly=False)
        assert observed["status"] == "failed" and observed["result_bytes"] == 0
        assert observed["files_changed"] == ["unreported.txt"]
        assert "retry_evidence" not in observed
    finally:
        await reg.stop()


async def test_legacy_codex_locator_still_verifies_old_text_mode_artifact(bridge_home, tmp_path):
    from agent_bridge.models import CodexFinalAnswer, Task, TaskStatus

    reg = Registry.create(bridge_home)
    body = "progress\n独立结果\nlast"
    final_text = "独立结果\nlast"
    task = Task(
        task_id="task_legacy",
        session_id="sess_legacy",
        agent="codex",
        cwd=str(tmp_path),
        message="synthetic legacy record",
        status=TaskStatus.failed,
        inbox_home=reg._inbox_home,
        result_stored=True,
        result_text=body,
        codex_final=CodexFinalAnswer(
            task_id="task_legacy",
            session_id="sess_legacy",
            event_index=4,
            item_id="legacy_answer",
            result_offset=len("progress\n"),
            chars=len(final_text),
            result_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
            sha256=hashlib.sha256(final_text.encode("utf-8")).hexdigest(),
        ),
    )
    path = result_path(task.task_id, bridge_home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body.replace("\n", "\r\n").encode("utf-8"))
    reg.tasks[task.task_id] = task
    result = await reg.get_result(task.task_id)
    assert result["result_complete"] and result["result_sha256"] is None
    assert result["result_text"] == body and result["final_answer"]["item_id"] == "legacy_answer"


async def test_disk_write_failure_cannot_certify_even_if_a_file_appears(bridge_home, tmp_path, monkeypatch):
    async def fake_turn(*_):
        return TurnResult(text="retained state", error="fixture failure")

    def fail_write(*_args, **_kwargs):
        raise OSError("synthetic storage failure")

    monkeypatch.setattr(FakeAdapter, "run_turn", fake_turn)
    monkeypatch.setattr("agent_bridge.registry.atomic_write_text", fail_write)
    reg = Registry.create(bridge_home)
    await reg.start()
    try:
        result = await reg.dispatch_ticket("fake", "fixture", str(tmp_path))
        receipt = json.loads(receipt_path(result["task_id"], bridge_home).read_bytes())
        assert receipt["result_sha256"] is None and receipt["result_file"] is None
        assert result["result_bytes"] is None and result["result_integrity"] == "unavailable"
        path = result_path(result["task_id"], bridge_home)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"unbound newer file")
        result = await reg.get_result(result["task_id"])
        assert result["result_text"] == "retained state" and result["result_integrity"] == "unavailable"
    finally:
        await reg.stop()


@pytest.mark.parametrize("explicit_selection", [False, True])
async def test_429_retry_requires_exact_formal_route_evidence(bridge_home, tmp_path, monkeypatch, explicit_selection):
    install_worker(tmp_path / "worker.py", monkeypatch)
    reg = Registry.create(bridge_home)
    await reg.start()
    try:
        original = await reg.dispatch_ticket(
            "codex",
            "fixture",
            str(tmp_path),
            readonly=True,
            model="fixture-model" if explicit_selection else None,
            effort="high" if explicit_selection else None,
        )
        host, now = trusted_host_sample(original)
        assert empty_turn_recovery_blocks(original, host, now=now) == ()
        path = receipt_path(original["task_id"], bridge_home)
        original_bytes = path.read_bytes()
        formal = json.loads(original_bytes)
        assert "observed_permission_mode" in formal and formal["observed_permission_mode"] is None
        if not explicit_selection:
            assert "model" in formal and formal["model"] is None
            assert "effort" in formal and formal["effort"] is None
        conflicts = [
            {"readonly": False, "requested_permission_mode": "approve_for_me"},
            {"readonly": 1},
            {"readonly": "true"},
            {"requested_permission_mode": None},
            {"observed_permission_mode": "yolo"},
            {"cwd": str(tmp_path / "other")},
            {"agent": "fake"},
            {"model": "different"},
            {"effort": ["low"]},
            {"observed_model": "different"},
            {"observed_effort": "different"},
            {"result_bytes": False},
            {"result_bytes": 0.0},
            {"files_changed_total": 1},
            {"files_outside_cwd_total": 1},
            {"files_changed": ["other.txt"]},
            {"result_file": str(tmp_path / "other.txt")},
        ]
        missing_fields = [
            "readonly",
            "cwd",
            "requested_permission_mode",
            "model",
            "effort",
            "observed_model",
            "observed_effort",
            "observed_permission_mode",
            "result_bytes",
            "result_file",
        ]
        conflicting_records = [
            *(json.dumps({**formal, **change}) for change in conflicts),
            *(json.dumps({key: value for key, value in formal.items() if key != omit}) for omit in missing_fields),
            '{"readonly": false, ' + json.dumps(formal)[1:],
        ]
        try:
            for record in conflicting_records:
                path.write_text(record, encoding="utf-8")
                view = await reg.get_result(original["task_id"])
                assert "retry_evidence" not in view
                assert empty_turn_recovery_blocks(view, host, now=now)
                assert view["status"] == "failed" and view["result_integrity"] == "verified"
                assert view["result_text"] == "" and view["result_sha256"] == original["result_sha256"]
                assert view["persisted"] and not view["acked"]
        finally:
            path.write_bytes(original_bytes)
        recovered = await reg.get_result(original["task_id"])
        assert empty_turn_recovery_blocks(recovered, host, now=now) == ()
        assert len(reg.tasks) == 1
    finally:
        await reg.stop()
