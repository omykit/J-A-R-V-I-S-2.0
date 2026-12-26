"""Weather provider behaviour with mocked HTTP: configured, failing, and bounded.

No test touches the network or uses a real key. The fake key below only checks
that a key never leaks into a spoken reply.
"""
import io
import json
import time
import urllib.error
from urllib.parse import parse_qs, urlparse

import pytest

from command_service import weather as weather_module
from command_service.weather import (
    WEATHER_FAILED_RESPONSE,
    WEATHER_GEO_TIMEOUT_SECONDS,
    WEATHER_NOT_CONFIGURED_RESPONSE,
    WEATHER_PROVIDER_TIMEOUT_SECONDS,
    WEATHER_TOTAL_BUDGET_SECONDS,
    _budgeted_timeout,
    get_weather_response,
)

FAKE_KEY = "FAKE-KEY-FOR-TESTS-0000"
GATEWAY_TIMEOUT_SECONDS = 35.0  # services/gateway/gateway/router.py HTTP_TIMEOUT

WEATHERAPI_OK = {
    "location": {"name": "Paris"},
    "current": {"temp_c": 18.4, "feelslike_c": 17.2, "condition": {"text": "Partly cloudy"}},
}
OPENWEATHER_OK = {
    "name": "Paris",
    "weather": [{"description": "light rain"}],
    "main": {"temp": 12.6, "feels_like": 11.9},
}
GEO_OK = {"city": "Kuwait City", "region": "", "country_name": "Kuwait", "latitude": 29.37, "longitude": 47.98, "timezone": "Asia/Kuwait"}


@pytest.fixture(autouse=True)
def cold_location_cache(monkeypatch):
    monkeypatch.setattr(weather_module, "location_cache", None)


def http_error(code: int, body: dict | None = None) -> urllib.error.HTTPError:
    payload = io.BytesIO(json.dumps(body or {}).encode())
    return urllib.error.HTTPError("https://provider.invalid/x", code, "err", {}, payload)


class FakeNetwork:
    """Replaces weather._read_json; records (url, timeout) and replies by host."""

    def __init__(self, monkeypatch, replies: dict):
        self.calls: list[tuple[str, float]] = []
        self.replies = replies
        monkeypatch.setattr(weather_module, "_read_json", self)

    def __call__(self, url, timeout=12.0, deadline=None):
        self.calls.append((url, timeout))
        host = urlparse(url).netloc
        reply = self.replies[host]
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def hosts(self):
        return [urlparse(url).netloc for url, _ in self.calls]


def ask(text="what is the weather in paris", weatherapi=FAKE_KEY, openweather=""):
    return get_weather_response(text, text.lower(), weatherapi, openweather)


def assert_honest(reply: str):
    assert FAKE_KEY not in reply
    assert reply


# ── configured provider, success ──

def test_weatherapi_success_names_city_and_rounded_figures(monkeypatch):
    net = FakeNetwork(monkeypatch, {"api.weatherapi.com": WEATHERAPI_OK})
    reply = ask()
    assert reply == "Right now in Paris, the weather is Partly cloudy with a temperature of 18 degrees Celsius and feels like 17 degrees."
    assert net.hosts() == ["api.weatherapi.com"]
    assert_honest(reply)


def test_explicit_city_is_sent_as_the_query(monkeypatch):
    net = FakeNetwork(monkeypatch, {"api.weatherapi.com": WEATHERAPI_OK})
    ask("what is the weather in Paris")
    query = parse_qs(urlparse(net.calls[0][0]).query)
    assert query["q"] == ["paris"]
    assert query["key"] == [FAKE_KEY]


def test_openweather_is_used_when_only_its_key_is_set(monkeypatch):
    net = FakeNetwork(monkeypatch, {"api.openweathermap.org": OPENWEATHER_OK})
    reply = ask(weatherapi="", openweather=FAKE_KEY)
    assert reply == "Right now in Paris, the weather is light rain with a temperature of 13 degrees Celsius and feels like 12 degrees."
    assert net.hosts() == ["api.openweathermap.org"]


def test_weatherapi_is_preferred_when_both_keys_are_set(monkeypatch):
    net = FakeNetwork(monkeypatch, {"api.weatherapi.com": WEATHERAPI_OK, "api.openweathermap.org": OPENWEATHER_OK})
    ask(weatherapi=FAKE_KEY, openweather=FAKE_KEY)
    assert net.hosts() == ["api.weatherapi.com"]


def test_no_city_uses_ip_location_once_then_the_cache(monkeypatch):
    net = FakeNetwork(monkeypatch, {"ipapi.co": GEO_OK, "api.weatherapi.com": WEATHERAPI_OK})
    ask("what is the weather")
    ask("what is the weather")
    assert net.hosts() == ["ipapi.co", "api.weatherapi.com", "api.weatherapi.com"]


# ── no key ──

@pytest.mark.parametrize("keys", [("", ""), ("", "")])
def test_no_key_gives_the_fixed_honest_line_without_touching_the_network(monkeypatch, keys):
    net = FakeNetwork(monkeypatch, {})
    assert ask(weatherapi=keys[0], openweather=keys[1]) == WEATHER_NOT_CONFIGURED_RESPONSE
    assert net.calls == []


# ── failures never fabricate ──

@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (http_error(401), "rejected the request"),
        (http_error(403), "rejected the request"),
        (http_error(400, {"error": {"code": 2006, "message": "key invalid"}}), "rejected the request"),
        (http_error(400, {"error": {"code": 1006, "message": "No matching location found."}}), "couldn't find a weather match for paris"),
        (http_error(500), "could not complete"),
        (urllib.error.URLError("dns failure"), "couldn't reach the weather service"),
        (TimeoutError("timed out"), "couldn't reach the weather service"),
        (ValueError("bad json"), "couldn't reach the weather service"),
    ],
)
def test_weatherapi_failures_are_honest(monkeypatch, error, expected):
    FakeNetwork(monkeypatch, {"api.weatherapi.com": error})
    reply = ask()
    assert expected in reply
    assert not any(ch.isdigit() for ch in reply), "a failure must state no figures"
    assert_honest(reply)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (http_error(401), "rejected the request"),
        (http_error(404), "couldn't find a weather match for paris"),
        (http_error(500), "could not complete"),
        (urllib.error.URLError("down"), "couldn't reach the weather service"),
    ],
)
def test_openweather_failures_are_honest(monkeypatch, error, expected):
    FakeNetwork(monkeypatch, {"api.openweathermap.org": error})
    reply = ask(weatherapi="", openweather=FAKE_KEY)
    assert expected in reply
    assert not any(ch.isdigit() for ch in reply)
    assert_honest(reply)


def test_missing_temperature_is_reported_not_invented(monkeypatch):
    FakeNetwork(monkeypatch, {"api.weatherapi.com": {"location": {"name": "Paris"}, "current": {}}})
    reply = ask()
    assert "did not return a usable temperature" in reply
    assert not any(ch.isdigit() for ch in reply)


def test_openweather_missing_temperature_is_reported(monkeypatch):
    FakeNetwork(monkeypatch, {"api.openweathermap.org": {"name": "Paris", "weather": [{"description": "rain"}], "main": {}}})
    reply = ask(weatherapi="", openweather=FAKE_KEY)
    assert "did not return a usable temperature" in reply


@pytest.mark.parametrize("payload", [[], "oops", None, {"weather": "bad", "main": "bad"}, {"weather": [], "main": []}])
def test_malformed_openweather_payloads_never_raise_or_invent(monkeypatch, payload):
    FakeNetwork(monkeypatch, {"api.openweathermap.org": payload})
    reply = ask(weatherapi="", openweather=FAKE_KEY)
    assert isinstance(reply, str) and reply
    assert not any(ch.isdigit() for ch in reply)


@pytest.mark.parametrize("payload", [[], "oops", None, {"current": "bad"}])
def test_malformed_weatherapi_payloads_never_raise_or_invent(monkeypatch, payload):
    FakeNetwork(monkeypatch, {"api.weatherapi.com": payload})
    reply = ask()
    assert isinstance(reply, str) and reply
    assert not any(ch.isdigit() for ch in reply)


def test_unknown_location_failure_when_no_city_is_given_is_not_reported_as_unreachable(monkeypatch):
    """Geolocation failing means the weather service was never contacted."""
    net = FakeNetwork(monkeypatch, {"ipapi.co": urllib.error.URLError("x"), "ipwho.is": urllib.error.URLError("x")})
    reply = ask("what is the weather")
    assert reply == "I could not determine your location right now."
    assert "api.weatherapi.com" not in net.hosts()


# ── bounded execution time ──

def test_budgeted_timeout_is_the_smaller_of_cap_and_time_left(monkeypatch):
    monkeypatch.setattr(weather_module.time, "monotonic", lambda: 100.0)
    assert _budgeted_timeout(8.0, 130.0) == 8.0    # plenty left: own cap
    assert _budgeted_timeout(8.0, 103.0) == 3.0    # little left: remaining
    assert _budgeted_timeout(8.0, None) == 8.0     # no deadline: own cap


def test_budgeted_timeout_refuses_to_start_a_call_after_the_deadline(monkeypatch):
    monkeypatch.setattr(weather_module.time, "monotonic", lambda: 100.0)
    with pytest.raises(TimeoutError):
        _budgeted_timeout(8.0, 100.0)
    with pytest.raises(TimeoutError):
        _budgeted_timeout(8.0, 90.0)


def test_budget_is_comfortably_below_the_gateway_deadline():
    worst_case = 2 * WEATHER_GEO_TIMEOUT_SECONDS + WEATHER_PROVIDER_TIMEOUT_SECONDS
    assert worst_case <= WEATHER_TOTAL_BUDGET_SECONDS
    assert WEATHER_TOTAL_BUDGET_SECONDS + 2.0 <= GATEWAY_TIMEOUT_SECONDS - 10.0


def test_every_network_call_gets_the_tight_per_call_timeouts(monkeypatch):
    net = FakeNetwork(monkeypatch, {"ipapi.co": GEO_OK, "api.weatherapi.com": WEATHERAPI_OK})
    ask("what is the weather")
    timeouts = dict(zip(net.hosts(), (t for _, t in net.calls)))
    assert timeouts["ipapi.co"] <= WEATHER_GEO_TIMEOUT_SECONDS
    assert timeouts["api.weatherapi.com"] <= WEATHER_PROVIDER_TIMEOUT_SECONDS


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_worst_case_simulated_total_stays_inside_the_budget(monkeypatch):
    """Every call hits its full timeout. Total simulated time must stay bounded."""
    clock = FakeClock()
    monkeypatch.setattr(weather_module.time, "monotonic", clock)
    start = clock.now
    seen = []

    def hanging(url, timeout=12.0, deadline=None):
        seen.append(timeout)
        clock.now += timeout          # the call "used up" its whole timeout
        raise TimeoutError("timed out")

    monkeypatch.setattr(weather_module, "_read_json", hanging)
    reply = ask("what is the weather")
    assert reply == "I could not determine your location right now."
    assert clock.now - start <= WEATHER_TOTAL_BUDGET_SECONDS
    assert clock.now - start < GATEWAY_TIMEOUT_SECONDS - 10.0
    assert all(t <= WEATHER_GEO_TIMEOUT_SECONDS for t in seen)


def test_no_new_call_starts_once_the_deadline_has_passed(monkeypatch):
    """Geolocation succeeds but eats the whole budget: the provider is never called."""
    clock = FakeClock()
    monkeypatch.setattr(weather_module.time, "monotonic", clock)
    calls = []

    def slow_geo_then_nothing(url, timeout=12.0, deadline=None):
        calls.append(urlparse(url).netloc)
        clock.now += WEATHER_TOTAL_BUDGET_SECONDS + 1   # blew the whole budget
        return GEO_OK

    monkeypatch.setattr(weather_module, "_read_json", slow_geo_then_nothing)
    reply = ask("what is the weather")
    assert calls == ["ipapi.co"], "provider must not be contacted after the deadline"
    assert "couldn't reach" in reply
    assert not any(ch.isdigit() for ch in reply)


# ── through the /execute endpoint ──

@pytest.fixture
def with_key(monkeypatch):
    from command_service import handler as handler_module

    monkeypatch.setattr(handler_module.settings, "weather_api_key", FAKE_KEY)
    monkeypatch.setattr(handler_module.settings, "openweather_api_key", "")
    return handler_module


async def test_endpoint_returns_real_provider_data_when_configured(client, with_key, monkeypatch):
    FakeNetwork(monkeypatch, {"api.weatherapi.com": WEATHERAPI_OK})
    body = (await client.post("/execute", json={"text": "what is the weather in Paris"})).json()
    assert body["handled"] is True
    assert body["action"] != "ai_fallback"
    assert "18 degrees Celsius" in body["response"]
    assert FAKE_KEY not in json.dumps(body)


async def test_endpoint_provider_failure_is_answered_not_forwarded_to_the_ai(client, with_key, monkeypatch):
    FakeNetwork(monkeypatch, {"api.weatherapi.com": urllib.error.URLError("down")})
    body = (await client.post("/execute", json={"text": "what is the weather in Paris"})).json()
    assert body["handled"] is True
    assert body["action"] != "ai_fallback"
    assert "couldn't reach the weather service" in body["response"]


async def test_endpoint_unexpected_exception_gets_the_fixed_line_never_the_ai(client, with_key, monkeypatch):
    """An escaping error would 500, and the gateway would then fall back to the AI."""

    def boom(*args, **kwargs):
        raise RuntimeError("provider code exploded")

    monkeypatch.setattr(with_key, "get_weather_response", boom)
    response = await client.post("/execute", json={"text": "what is the weather in Paris"})
    assert response.status_code == 200
    body = response.json()
    assert body["handled"] is True
    assert body["action"] != "ai_fallback"
    assert body["response"] == WEATHER_FAILED_RESPONSE


async def test_endpoint_backstop_returns_the_fixed_line_when_the_worker_hangs(client, with_key, monkeypatch):
    """Cancelling the await does not stop the worker thread, so the answer must not wait for it."""

    def hangs(*args, **kwargs):
        time.sleep(0.6)
        return "too late"

    monkeypatch.setattr(with_key, "get_weather_response", hangs)
    monkeypatch.setattr(with_key, "WEATHER_TOTAL_BUDGET_SECONDS", -1.9)  # backstop = budget + 2.0 = 0.1 s
    started = time.monotonic()
    body = (await client.post("/execute", json={"text": "what is the weather in Paris"})).json()
    assert time.monotonic() - started < 0.5
    assert body["handled"] is True
    assert body["response"] == WEATHER_FAILED_RESPONSE


# ── capability text makes no unconditional weather claim ──

def test_command_service_capabilities_say_weather_needs_a_key():
    from command_service.handler import CommandHandler

    text = CommandHandler(None).describe_capabilities().lower()
    assert "weather api key is configured" in text
    assert "fetch weather," not in text


async def test_help_focus_text_does_not_advertise_weather(client):
    body = (await client.post("/execute", json={"text": "what can you do"})).json()
    assert "weather" not in (body.get("focus_text") or "").lower()
    assert "api key" in body["response"].lower()
