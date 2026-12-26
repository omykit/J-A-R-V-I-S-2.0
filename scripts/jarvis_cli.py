"""JARVIS CLI launcher: start / stop / status.

Orchestrates the Docker Compose backend, the frontend dev server, and the
voice client. Does not modify any of them -- this is a thin layer on top of
what already exists.

Governing rule (JHIT session 2, 2026-08-31): Ollama was not running, the
client started anyway, and it produced thirteen consecutive canned apologies
over four minutes before anyone noticed. The defect was not the outage; it
was that the system started in a broken state and hid it. So here: a
degraded AI service (or an unreachable gateway) blocks startup outright. A
degraded memory service does not -- that matches the voice client's own
existing, tested tolerance for best-effort memory (see
client/tests/test_preflight.py) -- but it is never silent either; see
_evaluate_service_health.

Windows-only. This project runs exclusively on Windows (see scripts/*.ps1).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = REPO_ROOT / ".jarvis"
STATE_FILE = STATE_DIR / "state.json"
CLIENT_LOCK_FILE = STATE_DIR / "client.pid"
LOGS_DIR = REPO_ROOT / "logs"
FRONTEND_DIR = REPO_ROOT / "frontend"
FRONTEND_LOG_FILE = LOGS_DIR / "frontend.log"

# Bounded waits for things that need a moment to come up. `docker compose
# up -d` itself is never time-boxed -- a first-run image build can
# legitimately take minutes, and that is not a hang.
DOCKER_WAIT_CEILING_SECONDS = 45
DOCKER_POLL_INTERVAL_SECONDS = 2
GATEWAY_WAIT_CEILING_SECONDS = 30
GATEWAY_POLL_INTERVAL_SECONDS = 2
FRONTEND_WAIT_CEILING_SECONDS = 20
FRONTEND_POLL_INTERVAL_SECONDS = 1
CLIENT_EXIT_WAIT_SECONDS = 10

FRONTEND_PORT = 3000

# Separate from JARVIS_AI_OLLAMA_BASE_URL on purpose: that variable is what
# the *container* uses (often host.docker.internal), not what this
# host-side script should use (localhost). JARVIS_AI_MODEL has no such
# host/container split -- it is just a model name -- so it is read directly,
# matching the existing convention in client/api_client.py of reading real
# environment variables rather than parsing .env.
OLLAMA_URL_ENV_VAR = "JARVIS_CLI_OLLAMA_URL"
OLLAMA_URL_DEFAULT = "http://localhost:11434"
MODEL_ENV_VAR = "JARVIS_AI_MODEL"
MODEL_DEFAULT = "jarvis"
GATEWAY_URL_DEFAULT = "http://localhost:8080"


# ── Docker daemon ──

def _daemon_reachable() -> bool:
    try:
        result = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return result.returncode == 0 and bool(result.stdout.strip())
    except Exception:
        return False


def _wait_for_docker_daemon() -> bool:
    if _daemon_reachable():
        return True
    print("Docker Desktop is not running. Start it -- this will continue automatically once it is up.")
    deadline = time.monotonic() + DOCKER_WAIT_CEILING_SECONDS
    print("Waiting", end="", flush=True)
    while time.monotonic() < deadline:
        time.sleep(DOCKER_POLL_INTERVAL_SECONDS)
        print(".", end="", flush=True)
        if _daemon_reachable():
            print(" up.")
            return True
    print()
    return False


# ── Ollama ──

def _check_ollama() -> tuple[bool, str]:
    base_url = os.environ.get(OLLAMA_URL_ENV_VAR, OLLAMA_URL_DEFAULT).rstrip("/")
    model = os.environ.get(MODEL_ENV_VAR, MODEL_DEFAULT)
    try:
        request = urllib.request.Request(
            f"{base_url}/api/tags", headers={"Accept": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            data = json.loads(response.read().decode("utf-8"))
    except Exception:
        return False, (
            f"JARVIS cannot start: Ollama is not reachable at {base_url}.\n"
            "  Start Ollama, then re-run this command."
        )

    names: set[str] = set()
    for entry in data.get("models", []) or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or entry.get("model") or "").strip()
        if name:
            names.add(name)
            names.add(name.split(":", 1)[0])

    if model not in names:
        return False, (
            f"JARVIS cannot start: Ollama is running but the model '{model}' is missing.\n"
            f"  available: {', '.join(sorted(names)) or '(none)'}\n"
            "  Run: ollama create jarvis -f ollama/jarvis.modelfile\n"
            "  Then re-run this command."
        )
    return True, ""


# ── Docker Compose ──

def _compose_up() -> tuple[bool, str]:
    result = subprocess.run(
        ["docker", "compose", "up", "-d"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        tail = "\n".join(result.stderr.strip().splitlines()[-10:])
        return False, (
            "JARVIS cannot start: 'docker compose up -d' failed.\n"
            f"{tail}\n"
            "  Check the error above, fix it, then re-run this command."
        )
    return True, ""


def _compose_down() -> bool:
    result = subprocess.run(["docker", "compose", "down"], cwd=str(REPO_ROOT))
    return result.returncode == 0


def _capture_logs() -> Path:
    """Same `docker compose logs` invocation as scripts/capture-logs.ps1,
    done natively here so `stop` never depends on a human remembering to
    run it first -- that is exactly how the 2026-08-31 outage lost its own
    diagnostic evidence.
    """
    LOGS_DIR.mkdir(exist_ok=True)
    timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    out_path = LOGS_DIR / f"{timestamp}.log"
    result = subprocess.run(
        ["docker", "compose", "logs", "--no-color", "--timestamps"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    out_path.write_text(result.stdout + result.stderr, encoding="utf-8")
    return out_path


# ── Gateway health ──

def _fetch_gateway_health() -> dict | None:
    url = os.environ.get("GATEWAY_URL", GATEWAY_URL_DEFAULT).rstrip("/") + "/health"
    try:
        request = urllib.request.Request(url, headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception:
        return None


def _wait_for_gateway_health() -> dict | None:
    deadline = time.monotonic() + GATEWAY_WAIT_CEILING_SECONDS
    while time.monotonic() < deadline:
        health = _fetch_gateway_health()
        if health is not None:
            return health
        time.sleep(GATEWAY_POLL_INTERVAL_SECONDS)
    return None


def _evaluate_service_health(services: dict) -> tuple[list[str], list[str]]:
    """Apply the startup health policy to the gateway's per-service breakdown.

    Policy (decided explicitly, not the default "block on anything"):
      - memory degraded -> warn loudly, do not block. Matches the voice
        client's own existing, tested tolerance for best-effort memory.
      - ai degraded -> block. This is the exact D5 failure mode: a system
        that starts anyway and apologises through an outage instead of
        naming it.
      - command degraded -> block. In practice this branch is currently
        unreachable: command-service's own /health returns a hardcoded
        "ok" with no real readiness check, so the gateway's aggregate can
        report it healthy while it is internally broken. Noted, not fixed
        here -- out of scope for the launcher.

    Returns (blocking_messages, warning_messages).
    """
    blocking: list[str] = []
    warnings: list[str] = []

    memory = services.get("memory", {})
    if memory.get("status") != "ok":
        warnings.append(
            f"memory service is degraded ({memory.get('detail', 'no detail reported')}). "
            "Continuing -- memory/reminders may not work, but voice and AI chat will."
        )

    ai = services.get("ai", {})
    if ai.get("status") != "ok":
        blocking.append(
            "JARVIS cannot start: the AI service is degraded "
            f"({ai.get('detail', 'no detail reported')}).\n"
            "  This is the exact failure mode that caused silent apologies in a past "
            "outage -- refusing to start rather than hiding it.\n"
            "  Fix Ollama (see detail above), then re-run this command."
        )

    command = services.get("command", {})
    if command.get("status") != "ok":
        blocking.append(
            "JARVIS cannot start: the command service is degraded "
            f"({command.get('detail', 'no detail reported')}).\n"
            "  Run 'docker compose logs command-service' to see why, then re-run this command."
        )

    return blocking, warnings


# ── Frontend ──

def _frontend_deps_present() -> bool:
    return (FRONTEND_DIR / "node_modules").is_dir()


def _port_reachable(port: int, host: str = "localhost", timeout: float = 1.0) -> bool:
    try:
        with urllib.request.urlopen(f"http://{host}:{port}", timeout=timeout):
            return True
    except urllib.error.HTTPError:
        # Any HTTP response -- even an error status -- means something is
        # listening and answering. That is all this check needs to know.
        return True
    except Exception:
        return False


def _start_frontend() -> subprocess.Popen:
    LOGS_DIR.mkdir(exist_ok=True)
    log_file = open(FRONTEND_LOG_FILE, "ab")
    try:
        return subprocess.Popen(
            ["cmd", "/c", "npm", "run", "dev"],
            cwd=str(FRONTEND_DIR),
            stdout=log_file,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
        )
    finally:
        log_file.close()


def _kill_process_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)


def _wait_for_frontend() -> bool:
    deadline = time.monotonic() + FRONTEND_WAIT_CEILING_SECONDS
    while time.monotonic() < deadline:
        if _port_reachable(FRONTEND_PORT):
            return True
        time.sleep(FRONTEND_POLL_INTERVAL_SECONDS)
    return False


# ── State / lock files ──

def _read_state() -> dict:
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _write_state(state: dict) -> None:
    STATE_DIR.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _pid_is_alive(pid: int) -> bool:
    try:
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except Exception:
        return False
    return str(pid) in result.stdout


def _check_and_clear_stale_client_lock() -> int | None:
    """Return the PID of a still-running client, or None if no client is
    running (clearing a stale lock file automatically along the way).

    Must run before any other preflight step (Docker, Ollama, frontend) --
    a duplicate `start` needs to be refused before touching any of that,
    both because it is the cheapest check available and because starting a
    second frontend probe/spawn ahead of this check can overwrite state.json
    with the wrong PID (see the frontend-probe-before-spawn note below).
    """
    if not CLIENT_LOCK_FILE.exists():
        return None
    try:
        pid = int(CLIENT_LOCK_FILE.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        CLIENT_LOCK_FILE.unlink(missing_ok=True)
        return None
    if _pid_is_alive(pid):
        return pid
    CLIENT_LOCK_FILE.unlink(missing_ok=True)
    return None


def _write_client_lock(pid: int) -> None:
    STATE_DIR.mkdir(exist_ok=True)
    CLIENT_LOCK_FILE.write_text(str(pid), encoding="utf-8")


def _release_client_lock() -> None:
    CLIENT_LOCK_FILE.unlink(missing_ok=True)


def _wait_for_client_exit(process: subprocess.Popen) -> bool:
    """Wait for the client; return False if it outlives a Ctrl+C.

    Ctrl+C reaches the client too (same console), and it shuts itself down,
    so give it a moment to finish instead of dying with a traceback.
    """
    try:
        process.wait()
        return True
    except KeyboardInterrupt:
        pass
    try:
        process.wait(timeout=CLIENT_EXIT_WAIT_SECONDS)
        return True
    except (KeyboardInterrupt, subprocess.TimeoutExpired):
        return False


# ── Commands ──

def cmd_start(_args: argparse.Namespace) -> int:
    # Cheapest check first, and must come before anything else touches
    # Docker/Ollama/the frontend -- see _check_and_clear_stale_client_lock.
    running_pid = _check_and_clear_stale_client_lock()
    if running_pid is not None:
        print(f"JARVIS cannot start: a voice client is already running (pid {running_pid}).")
        print("  Stop it with Ctrl+C in its own terminal first.")
        return 1

    if not _wait_for_docker_daemon():
        print(
            "JARVIS cannot start: Docker Desktop did not become reachable within "
            f"{DOCKER_WAIT_CEILING_SECONDS}s.\n"
            "  Start Docker Desktop manually, wait for it to finish starting, then "
            "re-run 'python scripts/jarvis_cli.py start'."
        )
        return 1

    ok, message = _check_ollama()
    if not ok:
        print(message)
        return 1

    ok, message = _compose_up()
    if not ok:
        print(message)
        return 1

    services_health = _wait_for_gateway_health()
    if services_health is None:
        gateway_url = os.environ.get("GATEWAY_URL", GATEWAY_URL_DEFAULT)
        print(
            "JARVIS cannot start: the gateway did not become reachable at "
            f"{gateway_url} within {GATEWAY_WAIT_CEILING_SECONDS}s.\n"
            "  Run 'docker compose logs gateway' to see why, then re-run this command."
        )
        return 1

    blocking, warnings = _evaluate_service_health(services_health.get("services", {}))
    for warning in warnings:
        print(f"WARNING: {warning}")
    if blocking:
        for message in blocking:
            print(message)
        return 1

    if not _frontend_deps_present():
        print(
            "JARVIS cannot start: frontend dependencies are not installed.\n"
            "  Run: cd frontend && npm install\n"
            "  Then re-run this command."
        )
        return 1

    # C2: probe before spawning. If port 3000 already answers, something
    # else is serving it (very possibly a frontend from a previous `start`
    # whose PID we already have on file) -- spawning another `npm run dev`
    # would just die immediately against strictPort, while the reachability
    # poll afterward would still succeed because the FIRST instance answers
    # it. That combination is what silently loses track of the real PID.
    if _port_reachable(FRONTEND_PORT):
        print(f"Frontend already reachable on port {FRONTEND_PORT} -- not starting another instance.")
        # The client can exit and be started again while the frontend keeps
        # running. If that frontend is ours, keep its PID on file; otherwise
        # `stop` would treat it as someone else's and leave it running.
        previous = _read_state()
        previous_pid = previous.get("frontend_pid")
        frontend_started_by_us = bool(
            previous.get("frontend_started_by_us") and previous_pid and _pid_is_alive(previous_pid)
        )
        frontend_pid = previous_pid if frontend_started_by_us else None
    else:
        frontend_process = _start_frontend()
        if not _wait_for_frontend():
            # Not recorded in state.json yet, so nothing else would stop it.
            _kill_process_tree(frontend_process.pid)
            print(
                "JARVIS cannot start: the frontend dev server did not become reachable "
                f"at http://localhost:{FRONTEND_PORT} within {FRONTEND_WAIT_CEILING_SECONDS}s.\n"
                "  Try 'npm run dev' manually inside frontend/ to see the error, then "
                "re-run this command."
            )
            return 1
        frontend_pid = frontend_process.pid
        frontend_started_by_us = True

    _write_state(
        {
            "frontend_pid": frontend_pid,
            "frontend_started_by_us": frontend_started_by_us,
            "started_at": datetime.now().isoformat(timespec="seconds"),
        }
    )

    # Preflight verifies the model is PRESENT, not LOADED. The AI service's
    # own warm-up inference (ai_service/main.py: _warm_up_model, run from
    # its lifespan) already exists and runs in the background as soon as
    # the container starts -- but there is no guarantee it has finished by
    # the time this reaches here, so the message below deliberately does
    # not promise the system is warm.
    print("Preflight checks passed. Starting voice client -- the first response may be slow if the model is still loading.")

    client_process = subprocess.Popen(
        [sys.executable, str(REPO_ROOT / "client" / "desktop_app.py")],
        cwd=str(REPO_ROOT),
    )
    _write_client_lock(client_process.pid)
    if not _wait_for_client_exit(client_process):
        # Keep the lock: it is what stops a second client being started.
        print(f"Voice client (pid {client_process.pid}) has not exited yet -- close it before starting again.")
        return 1
    _release_client_lock()

    print("Voice client stopped. Backend and frontend are still running -- use 'python scripts/jarvis_cli.py stop' to tear them down.")
    return 0


def cmd_stop(_args: argparse.Namespace) -> int:
    log_path = _capture_logs()
    print(f"Logs captured to {log_path}")

    state = _read_state()
    if not state:
        print("No launcher state found -- the stack may have been started outside this tool.")
        print("Not touching any frontend process: none is tracked.")
    elif state.get("frontend_started_by_us"):
        pid = state.get("frontend_pid")
        if pid and _pid_is_alive(pid):
            _kill_process_tree(pid)
            print(f"Stopped frontend dev server (pid {pid}).")
        else:
            print("Frontend dev server was already stopped.")
    else:
        print("Frontend was already running before this launcher started it -- leaving it alone.")

    compose_ok = _compose_down()
    if compose_ok:
        print("Containers stopped. Ollama was left running.")
    else:
        print("'docker compose down' reported an error -- check the output above.")

    if CLIENT_LOCK_FILE.exists():
        pid_text = CLIENT_LOCK_FILE.read_text(encoding="utf-8").strip()
        if pid_text.isdigit() and _pid_is_alive(int(pid_text)):
            print(f"Voice client is still running (pid {pid_text}) -- stop it with Ctrl+C in its own terminal.")

    STATE_FILE.unlink(missing_ok=True)
    return 0 if compose_ok else 1


def cmd_status(_args: argparse.Namespace) -> int:
    daemon_up = _daemon_reachable()
    print(f"Docker daemon: {'up' if daemon_up else 'down'}")
    if not daemon_up:
        return 0

    compose_ps = subprocess.run(
        ["docker", "compose", "ps", "--format", "json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    print("Compose containers:")
    for entry in _parse_compose_ps(compose_ps.stdout):
        name = entry.get("Service") or entry.get("Name") or "?"
        state = entry.get("State") or entry.get("Status") or "unknown"
        print(f"  {name}: {state}")

    health = _fetch_gateway_health()
    if health is None:
        print("Gateway health: unreachable")
    else:
        print(f"Gateway health: {health.get('status')}")
        for name, info in health.get("services", {}).items():
            print(f"  {name}: {info.get('status', 'unknown')}")

    print(f"Frontend (port {FRONTEND_PORT}): {'reachable' if _port_reachable(FRONTEND_PORT) else 'unreachable'}")

    if CLIENT_LOCK_FILE.exists():
        pid_text = CLIENT_LOCK_FILE.read_text(encoding="utf-8").strip()
        if pid_text.isdigit() and _pid_is_alive(int(pid_text)):
            print(f"Voice client: running (pid {pid_text})")
        else:
            print("Voice client: not running (stale lock will clear on next start)")
    else:
        print("Voice client: not running")
    return 0


def _parse_compose_ps(raw: str) -> list[dict]:
    """`docker compose ps --format json` emits either a JSON array or one
    JSON object per line depending on Compose version. Best-effort only --
    this is Docker glue, deliberately not unit-tested (see the test file).
    """
    raw = raw.strip()
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else [parsed]
    except json.JSONDecodeError:
        pass
    entries = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return entries


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jarvis_cli.py", description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("start", help="Bring up the backend, frontend, and voice client.")
    subparsers.add_parser("stop", help="Capture logs, tear down containers, stop the frontend. Leaves Ollama running.")
    subparsers.add_parser("status", help="Report current state without changing anything.")

    args = parser.parse_args(argv)
    if args.command == "start":
        return cmd_start(args)
    if args.command == "stop":
        return cmd_stop(args)
    if args.command == "status":
        return cmd_status(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
