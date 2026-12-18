from __future__ import annotations

import json

import pytest


import mcp_server
import status_server


@pytest.fixture
def cycle_files(monkeypatch, tmp_path):
    proc = tmp_path / "proc"
    proc.mkdir()
    cycles = tmp_path / "cycles"
    cycles.mkdir()
    entries = []
    for pid, label, process_state in (
            (101, "live", "S"), (102, "zombie", "Z"),
            (103, "missing", None), (104, "finished", "Z")):
        stamp = f"20260908T00{pid:04d}"
        log = cycles / f"cycle_{stamp}_{label}.log"
        log.write_text("=== CYCLE START ===\nworking\n" + (
            "=== CYCLE END: success ===\n" if label == "finished" else ""))
        entries.append({"stamp": stamp, "label": label, "pid": pid,
                        "status": "running", "log": str(log)})
        if process_state:
            directory = proc / str(pid)
            directory.mkdir()
            # Linux comm may contain spaces and parentheses.
            (directory / "stat").write_text(
                f"{pid} (claude (worker)) {process_state} 1 0 0 0\n")
            (directory / "cmdline").write_bytes(b"claude\0-p\0prompt\0")
    registry = cycles / "cycles.json"
    registry.write_text(json.dumps(entries))
    original_registry = registry.read_bytes()
    monkeypatch.setattr(mcp_server, "PROC_ROOT", proc)
    monkeypatch.setattr(mcp_server, "CYCLE_REGISTRY", registry)
    monkeypatch.setattr(mcp_server, "WATCHER_LOG", tmp_path / "watcher.log")
    monkeypatch.setattr(mcp_server, "PAUSE_FLAG", tmp_path / "PAUSE")
    monkeypatch.setattr(mcp_server, "OPERATOR_KICK_FILE", tmp_path / "KICK")
    monkeypatch.setattr(mcp_server, "_ledger", lambda: [])
    monkeypatch.setattr(status_server, "CYCLE_DIR", cycles)
    return proc, cycles, registry, original_registry


def test_mcp_excludes_zombie_and_missing_cycles_without_rewriting_history(
        cycle_files):
    _, _, registry, original = cycle_files
    output = mcp_server.t_orchestrator_activity()
    assert "active cycles (1):" in output
    active, history = output.split("recently finished cycles", 1)
    assert "## live " in active
    assert "## zombie " not in active
    assert "## missing " not in active
    assert "## finished " not in active
    assert "_zombie: inactive (zombie)" in history
    assert "_missing: inactive (PID gone)" in history
    assert "_finished: inactive (zombie)" in history
    assert registry.read_bytes() == original


def test_dashboard_excludes_dead_cycles_and_preserves_known_completion(
        cycle_files):
    _, _, registry, original = cycle_files
    rows = {row["label"]: row for row in status_server.recent_cycle_logs()}
    assert rows["live"]["state"] == "running"
    assert rows["zombie"]["state"] == "inactive (zombie)"
    assert rows["missing"]["state"] == "inactive (PID gone)"
    assert rows["finished"]["state"] == "done"
    assert not rows["zombie"]["live_tail"]
    assert not rows["missing"]["live_tail"]
    assert registry.read_bytes() == original


def test_live_process_scan_does_not_count_zombies(cycle_files):
    assert [row["pid"] for row in status_server.live_cycles()] == [101]


def test_mcp_without_registry_filters_zombies_in_watcher_log(cycle_files):
    _, _, registry, _ = cycle_files
    registry.unlink()
    mcp_server.WATCHER_LOG.write_text("\n".join(
        f"[2026-09-08T00:00:00] cycle spawned pid={pid} model=test "
        f"for: {label} (log: /tmp/cycle_{label}.log)"
        for pid, label in ((101, "live"), (102, "zombie"), (103, "missing"))))
    output = mcp_server.t_orchestrator_activity()
    assert "active cycles (1, from watcher-log fallback" in output
    active, history = output.split("recently finished cycles", 1)
    assert "live (model test" in active
    assert "zombie (model test" not in active
    assert "missing (model test" not in active
    assert "zombie (model test" in history
    assert "missing (model test" in history


def test_unavailable_proc_does_not_invent_a_completion(cycle_files):
    proc, _, _, _ = cycle_files
    mcp_server.PROC_ROOT = proc / "unavailable"
    output = mcp_server.t_orchestrator_activity()
    assert "active cycles (4):" in output
    rows = {row["label"]: row for row in status_server.recent_cycle_logs()}
    assert rows["live"]["state"] == "running"
    assert rows["zombie"]["state"] == "running"
    assert rows["missing"]["state"] == "running"
    assert rows["finished"]["state"] == "done"


@pytest.mark.parametrize("stat_text", [None, "unreadable stat format"])
def test_missing_or_malformed_stat_is_not_a_missing_process(
        cycle_files, stat_text):
    proc, _, _, _ = cycle_files
    stat = proc / "101" / "stat"
    if stat_text is None:
        stat.unlink()
    else:
        stat.write_text(stat_text)
    output = mcp_server.t_orchestrator_activity()
    assert "active cycles (1):" in output
    assert "## live " in output


@pytest.mark.parametrize("auth", ["bearer", "api-key", "query", "dashboard"])
def test_authenticated_kick_uses_operator_file_only(tmp_path, monkeypatch, auth):
    kick = tmp_path / "KICK"
    legacy = tmp_path / "llm_kicks" / "kick_old.json"
    legacy.parent.mkdir()
    legacy.write_text('{"focus":"old request"}')
    monkeypatch.setenv("MCP_KICK_DIR", str(legacy.parent))
    monkeypatch.setattr(mcp_server, "OPERATOR_KICK_FILE", kick)
    monkeypatch.setattr(mcp_server, "AUTH_KEY", "test-mcp-key")
    monkeypatch.setattr(mcp_server, "_kick_state_note", lambda: "")
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "kick_orchestrator",
                                  "arguments": {"focus": "review yaw", "author": "operator"}}}).encode()
    kwargs = {
        "bearer": {"headers": {"Authorization": "Bearer test-mcp-key"}},
        "api-key": {"headers": {"X-Api-Key": "test-mcp-key"}},
        "query": {"query": "key=test-mcp-key"},
        "dashboard": {"operator": True},
    }[auth]
    for _ in range(2):
        status, _, response = mcp_server.handle_http("POST", body, **kwargs)
        assert status == 200
        assert not json.loads(response)["result"]["isError"]
    assert kick.read_text().count("review yaw") == 2
    assert "additional operator kick" in kick.read_text()
    assert legacy.read_text() == '{"focus":"old request"}'
    assert list(legacy.parent.iterdir()) == [legacy]


@pytest.mark.parametrize("configured,status", [(True, 401), (False, 503)])
def test_unauthenticated_kick_cannot_file_any_request(tmp_path, monkeypatch, configured, status):
    monkeypatch.setattr(mcp_server, "OPERATOR_KICK_FILE", tmp_path / "KICK")
    monkeypatch.setattr(mcp_server, "AUTH_KEY", "test-mcp-key" if configured else "")
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "kick_orchestrator", "arguments": {"focus": "review"}}}).encode()
    actual, _, _ = mcp_server.handle_http("POST", body, headers={"Authorization": "Bearer wrong"})
    assert actual == status
    result, error = mcp_server.call_tool("kick_orchestrator", {"focus": "review"})
    assert error and "authenticated operator access" in result
    assert list(tmp_path.iterdir()) == []


def test_pending_kicks_reports_only_operator_request(tmp_path, monkeypatch):
    kick = tmp_path / "KICK"
    kick.write_text("review yaw")
    monkeypatch.setattr(status_server, "KICK_FILE", kick)
    assert status_server.pending_kicks() == {"operator": "review yaw"}
