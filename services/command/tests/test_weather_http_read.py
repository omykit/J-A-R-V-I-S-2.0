"""_read_json against a real HTTP server bound to 127.0.0.1 (no external network).

Covers the cases a mocked _read_json cannot: a body that trickles in one byte
at a time, a server that stalls after the headers, and an oversized body.
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from command_service import weather as weather_module
from command_service.weather import MAX_RESPONSE_BYTES, _read_json


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep test output quiet
        pass

    def do_GET(self):
        try:
            self._respond()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _respond(self):
        mode = self.path.lstrip("/")
        if mode == "ok":
            body = json.dumps({"hello": "world"}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif mode == "drip":
            # Valid-looking JSON, one byte every 0.1 s, far longer than any deadline used.
            body = b'{"pad": "' + b"x" * 500 + b'"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            for i in range(len(body)):
                self.wfile.write(body[i:i + 1])
                self.wfile.flush()
                time.sleep(0.1)
        elif mode == "stall":
            # Headers, then silence.
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.flush()
            time.sleep(6)
        elif mode == "huge":
            body = b'{"pad": "' + b"x" * (MAX_RESPONSE_BYTES + 50_000) + b'"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()


@pytest.fixture(scope="module")
def base_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_normal_body_is_parsed_with_and_without_a_deadline(base_url):
    assert _read_json(f"{base_url}/ok") == {"hello": "world"}
    deadline = time.monotonic() + 5
    assert _read_json(f"{base_url}/ok", timeout=5, deadline=deadline) == {"hello": "world"}


def test_slow_drip_body_is_cut_off_at_the_deadline(base_url):
    """Each byte arrives well inside the per-socket timeout, so only the deadline can stop it."""
    start = time.monotonic()
    with pytest.raises(TimeoutError):
        _read_json(f"{base_url}/drip", timeout=5, deadline=start + 1.0)
    elapsed = time.monotonic() - start
    assert 0.9 <= elapsed < 2.5, f"stopped after {elapsed:.2f}s"


def test_stall_after_headers_is_cut_off_by_the_remaining_budget(base_url):
    """A silent server is bounded by the remaining budget, not by the 5 s per-call timeout."""
    start = time.monotonic()
    with pytest.raises(TimeoutError):  # socket.timeout is TimeoutError on 3.10+
        _read_json(f"{base_url}/stall", timeout=5, deadline=start + 0.7)
    elapsed = time.monotonic() - start
    assert elapsed < 2.5, f"stopped after {elapsed:.2f}s"


def test_oversized_body_is_rejected(base_url):
    with pytest.raises(ValueError, match="too large"):
        _read_json(f"{base_url}/huge", timeout=5)
    with pytest.raises(ValueError, match="too large"):
        _read_json(f"{base_url}/huge", timeout=5, deadline=time.monotonic() + 5)


def test_expired_deadline_refuses_to_read_the_body(base_url):
    with pytest.raises(TimeoutError):
        _read_json(f"{base_url}/ok", timeout=5, deadline=time.monotonic() - 1)


def test_provider_reports_failure_honestly_for_a_slow_drip_response(base_url, monkeypatch):
    """End to end through a provider function: the user gets the honest line, in time."""
    monkeypatch.setattr(weather_module, "WEATHER_PROVIDER_TIMEOUT_SECONDS", 5.0)
    real_read_json = weather_module._read_json

    def to_local(url, timeout=12.0, deadline=None):
        return real_read_json(f"{base_url}/drip", timeout=timeout, deadline=deadline)

    monkeypatch.setattr(weather_module, "_read_json", to_local)
    start = time.monotonic()
    reply = weather_module.get_weatherapi_response("FAKE-KEY", "Paris", deadline=start + 1.0)
    assert reply == "I couldn't reach the weather service right now."
    assert time.monotonic() - start < 2.5
