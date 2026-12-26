import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

# Fixed, honest answers. Neither contains a number or a condition, so there is
# nothing to fabricate.
WEATHER_NOT_CONFIGURED_RESPONSE = (
    "I can't fetch live weather because no weather API key is configured, so I won't guess."
)
WEATHER_FAILED_RESPONSE = "I couldn't get the weather right now, so I won't guess."

# Timeout budget for a weather request. The gateway waits 35 s for this
# service (services/gateway/gateway/router.py HTTP_TIMEOUT), so the whole
# operation is held to 20 s, leaving a comfortable margin.
#
# urllib's timeout applies per socket operation, not to the whole request, and
# cancelling an `await asyncio.to_thread(...)` does NOT stop the worker thread.
# So the bound is enforced inside the thread too: every network call receives
# min(its own cap, time left until the deadline) and no new call is started
# once the deadline has passed.
#   worst case, no city given and a cold location cache:
#       geolocation 4 s + 4 s, then provider min(8 s, 12 s left) = 8 s -> 16 s
WEATHER_TOTAL_BUDGET_SECONDS = 20.0
WEATHER_GEO_TIMEOUT_SECONDS = 4.0
WEATHER_PROVIDER_TIMEOUT_SECONDS = 8.0

DEFAULT_REQUEST_TIMEOUT_SECONDS = 12.0


def _budgeted_timeout(cap: float, deadline: float | None) -> float:
    """Timeout for one network call: its own cap, limited by the time left."""
    if deadline is None:
        return cap
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("weather time budget exhausted")
    return min(cap, remaining)


MAX_RESPONSE_BYTES = 1_000_000
_READ_CHUNK_BYTES = 8192


def _response_socket(response: Any) -> Any:
    """The underlying socket of an HTTPResponse, or None if not reachable."""
    try:
        return response.fp.raw._sock
    except AttributeError:
        return None


def _read_json(
    url: str,
    timeout: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    deadline: float | None = None,
) -> dict:
    """GET a JSON document.

    `timeout` is urllib's per-socket-operation timeout. With a `deadline`
    (a time.monotonic() value) the body is read in chunks: before each chunk
    the deadline is checked and the socket timeout is lowered to the time
    left, so a slow-drip body cannot keep resetting the clock. The body is
    capped at MAX_RESPONSE_BYTES either way. Without a deadline the behaviour
    is the same as before apart from that cap.
    """
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "JarvisDesktop/2.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        sock = _response_socket(response)
        body = bytearray()
        while not response.isclosed():  # closes itself once the full body is read
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("weather time budget exhausted while reading")
                if sock is not None:
                    sock.settimeout(min(timeout, remaining))
            # read1: at most one underlying read, so we regain control after
            # every packet instead of blocking until a full chunk arrives.
            chunk = response.read1(_READ_CHUNK_BYTES)
            if not chunk:
                break
            body += chunk
            if len(body) > MAX_RESPONSE_BYTES:
                raise ValueError("weather response too large")
        return json.loads(body.decode("utf-8"))


location_cache: dict | None = None


def get_location_data(*, request_timeout: float = DEFAULT_REQUEST_TIMEOUT_SECONDS, deadline: float | None = None) -> dict:
    """IP-geolocated location, cached after the first success.

    Defaults keep the time and location callers exactly as before (12 s per
    provider, no deadline). The weather path passes tighter limits.
    """
    global location_cache
    if location_cache is not None:
        return location_cache

    providers = [
        "https://ipapi.co/json/",
        "https://ipwho.is/",
    ]
    for url in providers:
        try:
            data = _read_json(url, timeout=_budgeted_timeout(request_timeout, deadline), deadline=deadline)
        except Exception:
            continue

        latitude = data.get("latitude")
        longitude = data.get("longitude")
        if latitude is None or longitude is None:
            continue

        # Both providers return an IANA timezone; ipapi.co as a string,
        # ipwho.is nested under "timezone". Used by timeloc for the default
        # timezone when a time request names no location.
        tz = data.get("timezone")
        if isinstance(tz, dict):
            tz = tz.get("id")

        location_cache = {
            "city": data.get("city") or data.get("region") or "your area",
            "region": data.get("region") or "",
            "country": data.get("country_name") or data.get("country") or "",
            "latitude": latitude,
            "longitude": longitude,
            "timezone": str(tz or ""),
        }
        return location_cache

    raise RuntimeError("I could not determine your location right now.")


def get_local_timezone() -> str:
    """IANA timezone for the service's apparent location, or "" if unknown."""
    try:
        return str(get_location_data().get("timezone") or "")
    except Exception:
        return ""


def get_location_response() -> str:
    try:
        location = get_location_data()
    except Exception as exc:
        return str(exc)

    parts = [location.get("city", ""), location.get("region", ""), location.get("country", "")]
    label = ", ".join(part for part in parts if part)
    return f"You appear to be in {label or 'your current area'}."


def extract_weather_query(raw_text: str, normalized_text: str) -> str:
    text = " ".join(normalized_text.strip().split())
    candidate = ""
    for separator in (" in ", " at ", " for "):
        if separator in text:
            candidate = text.rsplit(separator, 1)[-1].strip()
            break
    if not candidate:
        return ""

    candidate = re.sub(r"\b(today|right now|now|outside|currently|please)\b", " ", candidate, flags=re.IGNORECASE)
    candidate = re.sub(r"\s+", " ", candidate).strip(" .,!?")
    if candidate in {"", "today", "outside", "right now", "now"}:
        return ""
    return candidate


def _resolve_weather_lookup_target(explicit_query: str, deadline: float | None = None) -> tuple[str, dict | None]:
    if explicit_query:
        return explicit_query, None
    location = get_location_data(request_timeout=WEATHER_GEO_TIMEOUT_SECONDS, deadline=deadline)
    latitude = location.get("latitude")
    longitude = location.get("longitude")
    if latitude is not None and longitude is not None:
        return f"{latitude},{longitude}", location
    city = str(location.get("city") or "").strip()
    if city:
        return city, location
    raise RuntimeError("I couldn't determine a weather location right now.")


def _read_http_error_payload(exc: urllib.error.HTTPError) -> tuple[int, str]:
    try:
        payload = exc.read().decode("utf-8", errors="replace")
        data = json.loads(payload)
        error = data.get("error", {}) if isinstance(data, dict) else {}
        code = int(error.get("code") or data.get("code") or 0)
        message = str(error.get("message") or data.get("message") or payload).strip()
        return code, message
    except Exception:
        return 0, ""


def get_weatherapi_response(api_key: str, explicit_query: str, deadline: float | None = None) -> str:
    try:
        query_value, location = _resolve_weather_lookup_target(explicit_query, deadline)
        query = urllib.parse.urlencode({"key": api_key, "q": query_value, "aqi": "no"})
        data = _read_json(
            f"https://api.weatherapi.com/v1/current.json?{query}",
            timeout=_budgeted_timeout(WEATHER_PROVIDER_TIMEOUT_SECONDS, deadline),
            deadline=deadline,
        )
    except urllib.error.HTTPError as exc:
        service_code, service_message = _read_http_error_payload(exc)
        if service_code == 1006:
            place = explicit_query or "that location"
            return f"I couldn't find a weather match for {place}. Try the city name again."
        if exc.code in {401, 403} or service_code in {2006, 2007, 2008, 2009}:
            return "The weather service rejected the request. Please check your WeatherAPI key."
        return "The weather service could not complete that weather request right now."
    except RuntimeError as exc:
        # Location could not be determined (no city given): the weather
        # service was never contacted, so don't claim it was unreachable.
        return str(exc)
    except Exception:
        return "I couldn't reach the weather service right now."

    payload = data if isinstance(data, dict) else {}
    current = payload.get("current") if isinstance(payload.get("current"), dict) else {}
    location_data = payload.get("location") if isinstance(payload.get("location"), dict) else {}
    condition = current.get("condition") if isinstance(current.get("condition"), dict) else {}
    temp = current.get("temp_c")
    feels_like = current.get("feelslike_c")
    city = location_data.get("name") or explicit_query or (location or {}).get("city") or "your area"
    if temp is None:
        return f"I reached the weather service, but it did not return a usable temperature for {city}."
    weather_text = condition.get("text") or "current conditions"
    return f"Right now in {city}, the weather is {weather_text} with a temperature of {round(temp)} degrees Celsius and feels like {round(feels_like if feels_like is not None else temp)} degrees."


def get_openweather_response(api_key: str, explicit_query: str, deadline: float | None = None) -> str:
    try:
        query_value, location = _resolve_weather_lookup_target(explicit_query, deadline)
        if explicit_query:
            query = urllib.parse.urlencode({"q": query_value, "appid": api_key, "units": "metric"})
        else:
            latitude, longitude = str(query_value).split(",", 1)
            query = urllib.parse.urlencode({"lat": latitude, "lon": longitude, "appid": api_key, "units": "metric"})
        data = _read_json(
            f"https://api.openweathermap.org/data/2.5/weather?{query}",
            timeout=_budgeted_timeout(WEATHER_PROVIDER_TIMEOUT_SECONDS, deadline),
            deadline=deadline,
        )
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403}:
            return "The weather service rejected the request. Please check your OpenWeatherMap API key."
        if exc.code == 404 and explicit_query:
            return f"I couldn't find a weather match for {explicit_query}. Try the city name again."
        return "The weather service could not complete that weather request right now."
    except RuntimeError as exc:
        # Location could not be determined; the weather service was never contacted.
        return str(exc)
    except Exception:
        return "I couldn't reach the weather service right now."

    if not isinstance(data, dict):
        return "The weather service returned an unexpected reply, so I won't guess."
    weather_list = data.get("weather") or [{}]
    weather_desc = (weather_list[0] if isinstance(weather_list[0], dict) else {}).get("description", "current conditions")
    main = data.get("main") if isinstance(data.get("main"), dict) else {}
    temp = main.get("temp")
    feels_like = main.get("feels_like")
    city = data.get("name") or explicit_query or (location or {}).get("city") or "your area"
    if temp is None:
        return f"I reached the weather service, but it did not return a usable temperature for {city}."
    return f"Right now in {city}, the weather is {weather_desc} with a temperature of {round(temp)} degrees Celsius and feels like {round(feels_like if feels_like is not None else temp)} degrees."


def get_weather_response(
    raw_text: str,
    normalized_text: str,
    weather_api_key: str,
    openweather_api_key: str,
    deadline: float | None = None,
) -> str:
    """Answer a weather question from a real provider, or say honestly that we can't.

    The whole operation is held to WEATHER_TOTAL_BUDGET_SECONDS: `deadline`
    (a time.monotonic() value) defaults to that budget from now.
    """
    if not weather_api_key and not openweather_api_key:
        return WEATHER_NOT_CONFIGURED_RESPONSE
    if deadline is None:
        deadline = time.monotonic() + WEATHER_TOTAL_BUDGET_SECONDS
    explicit_query = extract_weather_query(raw_text, normalized_text)
    if weather_api_key:
        return get_weatherapi_response(weather_api_key, explicit_query, deadline)
    return get_openweather_response(openweather_api_key, explicit_query, deadline)
