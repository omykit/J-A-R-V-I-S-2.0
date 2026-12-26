"""jarvis_cli.py: the health policy, lock handling, and the C1/C2 ordering
bugs caught during design review. Deliberately does NOT mock Docker/Ollama/
HTTP -- that glue is exercised live (Stage 3), per the standard already set
for this project: a passing unit test is not sufficient evidence there.
"""
import json
import subprocess

import pytest

import jarvis_cli


# ── _evaluate_service_health: the one place the health policy lives in code ──

def _services(memory="ok", ai="ok", command="ok"):
    return {
        "memory": {"status": memory, "detail": "memory detail"},
        "ai": {"status": ai, "detail": "ai detail"},
        "command": {"status": command, "detail": "command detail"},
    }


def test_all_ok_is_a_clean_pass():
    blocking, warnings = jarvis_cli._evaluate_service_health(_services())
    assert blocking == []
    assert warnings == []


def test_memory_degraded_warns_but_does_not_block():
    blocking, warnings = jarvis_cli._evaluate_service_health(_services(memory="degraded"))
    assert blocking == []
    assert len(warnings) == 1
    assert "memory service is degraded" in warnings[0]
    assert "memory detail" in warnings[0]


def test_ai_degraded_blocks():
    blocking, warnings = jarvis_cli._evaluate_service_health(_services(ai="degraded"))
    assert warnings == []
    assert len(blocking) == 1
    assert "AI service is degraded" in blocking[0]
    assert "ai detail" in blocking[0]
    assert "refusing to start rather than hiding it" in blocking[0]


def test_command_degraded_blocks():
    blocking, warnings = jarvis_cli._evaluate_service_health(_services(command="degraded"))
    assert warnings == []
    assert len(blocking) == 1
    assert "command service is degraded" in blocking[0]
    assert "command detail" in blocking[0]


def test_ai_and_command_degraded_both_reported():
    blocking, warnings = jarvis_cli._evaluate_service_health(_services(ai="degraded", command="degraded"))
    assert len(blocking) == 2


def test_missing_service_entry_is_treated_as_not_ok():
    # A gateway payload missing a key entirely (not just marked degraded)
    # must not be read as "ok" by omission.
    blocking, warnings = jarvis_cli._evaluate_service_health({})
    assert any("memory" in w for w in warnings)
    assert any("AI service" in b for b in blocking)
    assert any("command service" in b for b in blocking)


# ── Stale lock detection ──

def test_no_lock_file_means_no_running_client(tmp_path, monkeypatch):
    monkeypatch.setattr(jarvis_cli, "CLIENT_LOCK_FILE", tmp_path / "client.pid")
    assert jarvis_cli._check_and_clear_stale_client_lock() is None


def test_stale_lock_is_cleared_automatically(tmp_path, monkeypatch):
    lock_file = tmp_path / "client.pid"
    lock_file.write_text("99999")
    monkeypatch.setattr(jarvis_cli, "CLIENT_LOCK_FILE", lock_file)
    monkeypatch.setattr(jarvis_cli, "_pid_is_alive", lambda pid: False)

    result = jarvis_cli._check_and_clear_stale_client_lock()

    assert result is None
    assert not lock_file.exists()


def test_live_lock_is_reported_and_left_in_place(tmp_path, monkeypatch):
    lock_file = tmp_path / "client.pid"
    lock_file.write_text("12345")
    monkeypatch.setattr(jarvis_cli, "CLIENT_LOCK_FILE", lock_file)
    monkeypatch.setattr(jarvis_cli, "_pid_is_alive", lambda pid: pid == 12345)

    result = jarvis_cli._check_and_clear_stale_client_lock()

    assert result == 12345
    assert lock_file.exists()


def test_corrupt_lock_file_is_treated_as_stale(tmp_path, monkeypatch):
    lock_file = tmp_path / "client.pid"
    lock_file.write_text("not-a-pid")
    monkeypatch.setattr(jarvis_cli, "CLIENT_LOCK_FILE", lock_file)

    result = jarvis_cli._check_and_clear_stale_client_lock()

    assert result is None
    assert not lock_file.exists()


def test_pid_is_alive_reads_tasklist_output(monkeypatch):
    class FakeResult:
        stdout = 'python.exe                   12345 Console                    1     12,345 K'

    monkeypatch.setattr(
        jarvis_cli.subprocess, "run", lambda *a, **k: FakeResult()
    )
    assert jarvis_cli._pid_is_alive(12345) is True


def test_pid_is_alive_false_when_tasklist_reports_nothing(monkeypatch):
    class FakeResult:
        stdout = "INFO: No tasks are running which match the specified criteria."

    monkeypatch.setattr(
        jarvis_cli.subprocess, "run", lambda *a, **k: FakeResult()
    )
    assert jarvis_cli._pid_is_alive(12345) is False


# ── C1: the lock check must run before any other preflight step ──

def test_duplicate_start_refuses_before_touching_docker_or_ollama_or_frontend(monkeypatch):
    monkeypatch.setattr(jarvis_cli, "_check_and_clear_stale_client_lock", lambda: 4242)

    def _fail(*a, **k):
        raise AssertionError("preflight step ran despite an existing client lock")

    monkeypatch.setattr(jarvis_cli, "_wait_for_docker_daemon", _fail)
    monkeypatch.setattr(jarvis_cli, "_check_ollama", _fail)
    monkeypatch.setattr(jarvis_cli, "_compose_up", _fail)
    monkeypatch.setattr(jarvis_cli, "_wait_for_gateway_health", _fail)
    monkeypatch.setattr(jarvis_cli, "_frontend_deps_present", _fail)
    monkeypatch.setattr(jarvis_cli, "_start_frontend", _fail)

    result = jarvis_cli.cmd_start(None)

    assert result == 1


# ── C2: an already-reachable frontend must not be spawned again ──

def test_frontend_already_reachable_is_not_spawned_and_state_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(jarvis_cli, "_check_and_clear_stale_client_lock", lambda: None)
    monkeypatch.setattr(jarvis_cli, "_wait_for_docker_daemon", lambda: True)
    monkeypatch.setattr(jarvis_cli, "_check_ollama", lambda: (True, ""))
    monkeypatch.setattr(jarvis_cli, "_compose_up", lambda: (True, ""))
    monkeypatch.setattr(
        jarvis_cli,
        "_wait_for_gateway_health",
        lambda: {"status": "ok", "services": {
            "memory": {"status": "ok"}, "ai": {"status": "ok"}, "command": {"status": "ok"},
        }},
    )
    monkeypatch.setattr(jarvis_cli, "_frontend_deps_present", lambda: True)
    monkeypatch.setattr(jarvis_cli, "_port_reachable", lambda *a, **k: True)

    def _fail(*a, **k):
        raise AssertionError("a second frontend instance was spawned despite one already answering")

    monkeypatch.setattr(jarvis_cli, "_start_frontend", _fail)
    monkeypatch.setattr(jarvis_cli, "_wait_for_frontend", _fail)

    state_file = tmp_path / "state.json"
    monkeypatch.setattr(jarvis_cli, "STATE_DIR", tmp_path)
    monkeypatch.setattr(jarvis_cli, "STATE_FILE", state_file)
    client_lock = tmp_path / "client.pid"
    monkeypatch.setattr(jarvis_cli, "CLIENT_LOCK_FILE", client_lock)

    class FakeClientProcess:
        pid = 55555

        def wait(self):
            return 0

    monkeypatch.setattr(
        jarvis_cli.subprocess, "Popen", lambda *a, **k: FakeClientProcess()
    )

    result = jarvis_cli.cmd_start(None)

    assert result == 0
    written = json.loads(state_file.read_text())
    assert written["frontend_started_by_us"] is False
    assert written["frontend_pid"] is None
    assert not client_lock.exists()  # released after the (fake) client exits


# ── Restart, failed frontend start, and Ctrl+C ──

class _FakeProcess:
    pid = 777

    def __init__(self, waits=(0,)):
        self._waits = list(waits)

    def wait(self, timeout=None):
        outcome = self._waits.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def ready_to_start(tmp_path, monkeypatch):
    """Every preflight step passes; state and lock files live in tmp_path."""
    ok = {"status": "ok"}
    monkeypatch.setattr(jarvis_cli, "STATE_DIR", tmp_path)
    monkeypatch.setattr(jarvis_cli, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(jarvis_cli, "CLIENT_LOCK_FILE", tmp_path / "client.pid")
    monkeypatch.setattr(jarvis_cli, "_wait_for_docker_daemon", lambda: True)
    monkeypatch.setattr(jarvis_cli, "_check_ollama", lambda: (True, ""))
    monkeypatch.setattr(jarvis_cli, "_compose_up", lambda: (True, ""))
    monkeypatch.setattr(
        jarvis_cli, "_wait_for_gateway_health",
        lambda: {"services": {"memory": ok, "ai": ok, "command": ok}},
    )
    monkeypatch.setattr(jarvis_cli, "_frontend_deps_present", lambda: True)
    monkeypatch.setattr(jarvis_cli, "_port_reachable", lambda *a, **k: True)
    monkeypatch.setattr(jarvis_cli.subprocess, "Popen", lambda *a, **k: _FakeProcess())
    return tmp_path


@pytest.mark.parametrize(("alive", "expected_pid"), [(True, 777), (False, None)])
def test_restart_keeps_tracking_our_own_frontend(ready_to_start, monkeypatch, alive, expected_pid):
    jarvis_cli._write_state({"frontend_pid": 777, "frontend_started_by_us": True})
    monkeypatch.setattr(jarvis_cli, "_pid_is_alive", lambda pid: alive)

    assert jarvis_cli.cmd_start(None) == 0

    state = jarvis_cli._read_state()
    assert state["frontend_pid"] == expected_pid
    assert state["frontend_started_by_us"] is alive


def test_frontend_that_never_comes_up_is_stopped(ready_to_start, monkeypatch):
    killed = []
    monkeypatch.setattr(jarvis_cli, "_port_reachable", lambda *a, **k: False)
    monkeypatch.setattr(jarvis_cli, "_start_frontend", lambda: _FakeProcess())
    monkeypatch.setattr(jarvis_cli, "_wait_for_frontend", lambda: False)
    monkeypatch.setattr(jarvis_cli, "_kill_process_tree", killed.append)

    assert jarvis_cli.cmd_start(None) == 1
    assert killed == [777]


def test_ctrl_c_exits_cleanly_and_releases_the_lock(ready_to_start, monkeypatch):
    monkeypatch.setattr(
        jarvis_cli.subprocess, "Popen", lambda *a, **k: _FakeProcess([KeyboardInterrupt(), 0])
    )
    assert jarvis_cli.cmd_start(None) == 0
    assert not (ready_to_start / "client.pid").exists()


def test_lock_is_kept_if_the_client_outlives_ctrl_c(ready_to_start, monkeypatch):
    hung = [KeyboardInterrupt(), subprocess.TimeoutExpired("client", 10)]
    monkeypatch.setattr(jarvis_cli.subprocess, "Popen", lambda *a, **k: _FakeProcess(hung))
    assert jarvis_cli.cmd_start(None) == 1
    assert (ready_to_start / "client.pid").read_text() == "777"
