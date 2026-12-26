"""The legacy startup path must not advertise unavailable functionality.

Root command_handler.py is still launched by the startup Run key / root
start-jarvis.bat. Live weather needs an API key that may not be configured, so
its help text must say so rather than claiming weather unconditionally.
"""

import pytest

from command_handler import CommandHandler


@pytest.fixture
def handler(tmp_path):
    return CommandHandler(config={"workspace_dir": str(tmp_path)}, project_dir=tmp_path)


def test_capabilities_say_weather_needs_a_key(handler):
    text = handler.describe_capabilities().lower()
    assert "weather api key is configured" in text
    assert "fetch weather," not in text


@pytest.mark.parametrize("phrase", ["help", "what can you do"])
def test_help_reply_and_focus_text_do_not_advertise_unconditional_weather(handler, phrase):
    result = handler.handle_local(phrase, selected_action="chrome", last_action="chrome")
    assert result is not None
    assert "weather api key is configured" in result.response.lower()
    assert "weather" not in (result.focus_text or "").lower()
