"""Weather is answered by the command service, never by the AI model.

The model has no weather data and would invent some. With no API key
configured the command service returns a fixed honest line; with a key it
calls WeatherAPI / OpenWeatherMap (see test_weather_provider.py). Either way
the request is `handled` here and is never handed to the AI via ai_fallback.

Weather is still matched at its original position in the routing chain -- see
the ordering test at the bottom for why that position matters.
"""

import pytest

from command_service.weather import WEATHER_NOT_CONFIGURED_RESPONSE

WEATHER_UTTERANCES = [
    "what is the weather",
    "what is the weather in Paris",
    "whats the weather like",
    "what is the weather right now",
    "what is the temperature",
    "what is the temperature outside",
    "what is the climate in Tokyo",
    "what is the forecast",
]


@pytest.fixture(autouse=True)
def no_weather_keys(monkeypatch):
    """Pin the keys to empty so these tests don't depend on the environment."""
    from command_service import handler as handler_module

    monkeypatch.setattr(handler_module.settings, "weather_api_key", "")
    monkeypatch.setattr(handler_module.settings, "openweather_api_key", "")


@pytest.mark.parametrize("utterance", WEATHER_UTTERANCES)
async def test_weather_without_a_key_is_answered_honestly_not_by_the_ai(utterance, client):
    response = await client.post("/execute", json={"text": utterance})
    body = response.json()

    # handled=True and no ai_fallback: the gateway must NOT forward this to
    # the AI service -- see gateway/router.py.
    assert body["handled"] is True
    assert body["action"] != "ai_fallback"
    assert body["response"] == WEATHER_NOT_CONFIGURED_RESPONSE
    assert not any(ch.isdigit() for ch in body["response"]), "an honest refusal states no figures"


async def test_no_network_is_touched_without_a_key(client, monkeypatch):
    """With no key configured there must be no provider or geolocation call."""
    from command_service import weather as weather_module

    def fail(*args, **kwargs):
        raise AssertionError("the network was called")

    monkeypatch.setattr(weather_module, "_read_json", fail)

    body = (await client.post("/execute", json={"text": "what is the weather in Paris"})).json()
    assert body["handled"] is True
    assert body["response"] == WEATHER_NOT_CONFIGURED_RESPONSE


async def test_weather_still_outranks_the_date_branch(client):
    """Regression guard for how this removal was done.

    Weather was matched before time and date. Deleting the branch outright
    let "what is the weather forecast for the day" fall through to
    matches_date -- which matches the bare word "day" -- and answer with
    today's date instead of reaching the AI at all.
    """
    response = await client.post(
        "/execute", json={"text": "what is the weather forecast for the day"}
    )
    body = response.json()

    # Answered as weather (honestly, no key), not as today's date.
    assert body["handled"] is True
    assert body["response"] == WEATHER_NOT_CONFIGURED_RESPONSE
    assert "date is" not in body["response"]


async def test_time_and_date_are_still_answered_deterministically(client):
    """Removing weather must not disturb its neighbours in the chain."""
    time_body = (await client.post("/execute", json={"text": "what time is it in Paris"})).json()
    date_body = (await client.post("/execute", json={"text": "what is the date"})).json()

    assert time_body["handled"] is True
    assert "The time in Paris is" in time_body["response"]
    assert date_body["handled"] is True
    assert "date is" in date_body["response"]


async def test_location_is_still_answered_deterministically(client, monkeypatch):
    """get_location_response lives in weather.py, which stays."""
    from command_service import handler as handler_module

    monkeypatch.setattr(handler_module, "get_location_response", lambda: "You appear to be in Kuwait.")

    body = (await client.post("/execute", json={"text": "where am i"})).json()
    assert body["handled"] is True
    assert "Kuwait" in body["response"]
