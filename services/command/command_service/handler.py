import asyncio
import re
import unicodedata
from datetime import datetime, timedelta
from pydantic import BaseModel
import httpx
from typing import Optional

from command_service.intents import (
    APP_TARGETS,
    EMAIL_UNCONFIGURED_RESPONSE,
    choose_variant,
    match_action,
    matches_date,
    matches_email_action,
    matches_location,
    matches_time,
    matches_weather,
    normalize,
)
from command_service.timeloc import build_time_response, current_time_in, resolve_default_zone
from command_service.weather import (
    WEATHER_FAILED_RESPONSE,
    WEATHER_TOTAL_BUDGET_SECONDS,
    get_local_timezone,
    get_location_response,
    get_weather_response,
)
from command_service.config import settings

# File types JARVIS may create or write. Anything else (.bat, .cmd, .ps1,
# .exe, .vbs, ...) can be executed by Windows, so it is refused outright.
ALLOWED_FILE_EXTENSIONS = frozenset({".txt", ".md"})

_RESERVED_WINDOWS_NAMES = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{i}" for i in range(1, 10)}
    | {f"lpt{i}" for i in range(1, 10)}
)

# Longest name the client accepts, extension included
# (client/desktop_app.py, _safe_notes_path).
MAX_NAME_LENGTH = 64

FILE_TYPE_REFUSAL = "I can only create .txt or .md files with ordinary names, so I won't make that one."
NAME_REJECTION = "I can only use a simple name, without slashes or folder paths."


def is_reserved_windows_name(stem: str) -> bool:
    """True for Windows device names (CON, NUL, COM1, ...), with or without a suffix.

    NFKC-normalised first, so the superscript forms Windows also reserves
    (COM¹ COM² COM³ LPT¹ LPT² LPT³) and fullwidth look-alikes map to their
    ASCII names. Call it on the RAW name too: _sanitize_name strips non-ASCII,
    which would otherwise turn "com¹" into the harmless-looking "com".
    """
    cleaned = unicodedata.normalize("NFKC", stem).strip().strip("\"'").strip(". ")
    return cleaned.split(".")[0].lower() in _RESERVED_WINDOWS_NAMES


class CommandResult(BaseModel):
    handled: bool
    response: str
    full_response: Optional[str] = None
    status: str = "Jarvis Activated"
    focus_text: Optional[str] = None
    action: Optional[str] = None
    action_target: Optional[str] = None
    action_data: Optional[dict] = None

class CommandHandler:
    def __init__(self, memory_client: httpx.AsyncClient):
        self.memory_client = memory_client

    def describe_capabilities(self) -> str:
        return (
            "I can open desktop apps, tell you the time and date, estimate your location, fetch live weather when a weather API key is configured, "
            "create folders and files, write text into files, control the ambient theme music, remember personal details, manage reminders, "
            "and route open-ended questions to my AI brain."
        )

    def _sanitize_name(self, value: str) -> str:
        """Clean a spoken file/folder name; return "" if it is a path, not a name.

        Path separators, drive colons and all-dot names ("..") are REJECTED
        rather than silently rewritten: turning "../../etc/passwd" into
        "etc passwd" quietly creates something the user never asked for.
        Other stray punctuation is still stripped, as before.
        """
        cleaned = value.strip().strip('"').strip("'")
        if re.search(r"[\\/:]", cleaned) or re.fullmatch(r"\.+", cleaned.strip()):
            return ""
        cleaned = re.sub(r"[^a-zA-Z0-9._\- ]", "", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(". ")
        if len(cleaned) > MAX_NAME_LENGTH:
            # Shorten the stem, not the extension: losing ".bat" here would
            # hide it from the file-type check, and losing ".md" would turn
            # the note into a .txt.
            tail_match = re.search(r"\.[a-zA-Z0-9]{1,10}$", cleaned)
            tail = tail_match.group(0) if tail_match else ""
            stem = cleaned[: len(cleaned) - len(tail)]
            cleaned = stem[: MAX_NAME_LENGTH - len(tail)].strip(". ") + tail
        return cleaned or "note"

    def _ensure_text_extension(self, file_name: str) -> str:
        """Return a safe text-file name, or "" if the requested type is refused.

        Only ALLOWED_FILE_EXTENSIONS may be created. A name with no extension
        (or a purely numeric dot suffix such as "v1.2") gets ".txt" appended.
        A name that ends in an extension-like suffix outside the allowlist
        (".bat", ".cmd", ".ps1", ".exe", ...) is refused, not renamed, so the
        user is told rather than silently given a different file.
        """
        stem, dot, suffix = file_name.rpartition(".")
        if dot and suffix.isalnum() and any(ch.isalpha() for ch in suffix):
            if f".{suffix.lower()}" not in ALLOWED_FILE_EXTENSIONS:
                return ""
            stem_for_check = stem
        else:
            stem_for_check = file_name
            # Leave room for the suffix, or the client rejects the name after
            # we have already told the user the file is being created.
            file_name = file_name[: MAX_NAME_LENGTH - len(".txt")].rstrip(". ") + ".txt"
        if is_reserved_windows_name(stem_for_check):
            return ""
        return file_name

    def _memory_list_to_dict(self, memories: list[dict] | dict) -> dict:
        if isinstance(memories, dict):
            return memories
        if not isinstance(memories, list):
            return {}
        converted: dict = {}
        for memory in memories:
            if not isinstance(memory, dict):
                continue
            key = memory.get("key")
            if key:
                converted[str(key)] = memory.get("value")
        return converted

    def _parse_reminder_time(self, value: str) -> datetime | None:
        text = " ".join(str(value or "").strip().split()).lower()
        if not text:
            return None

        reference = datetime.now()
        day_offset = 0
        if text.startswith("tomorrow "):
            day_offset = 1
            text = text.removeprefix("tomorrow ").strip()
        if text.startswith("today "):
            text = text.removeprefix("today ").strip()
        if text.startswith("at "):
            text = text.removeprefix("at ").strip()

        parsed_time = None
        for fmt in ("%I %p", "%I:%M %p", "%H:%M"):
            try:
                parsed_time = datetime.strptime(text.upper(), fmt)
                break
            except ValueError:
                continue
        if parsed_time is None:
            return None

        scheduled = reference.replace(
            hour=parsed_time.hour,
            minute=parsed_time.minute,
            second=0,
            microsecond=0,
        ) + timedelta(days=day_offset)
        if day_offset == 0 and scheduled <= reference:
            scheduled += timedelta(days=1)
        return scheduled

    async def _handle_memory_and_reminders(self, raw_text: str, text: str) -> Optional[CommandResult]:
        if "what do you remember about me" in text or "what do you remember" in text:
            try:
                resp = await self.memory_client.get("/memories")
                memories = self._memory_list_to_dict(resp.json())
            except Exception:
                memories = {}
            if not memories:
                return CommandResult(handled=True, response="I have not stored anything personal about you yet.")
            return CommandResult(handled=True, response=self._format_memory_summary(memories), focus_text="Memory snapshot refreshed.")

        if "show my reminders" in text or "list my reminders" in text:
            try:
                resp = await self.memory_client.get("/reminders")
                reminders = resp.json()
            except Exception:
                reminders = []
            if not reminders:
                return CommandResult(handled=True, response="You do not have any active reminders right now.")
            return CommandResult(handled=True, response=self._format_reminder_summary(reminders), focus_text="Reminder list refreshed.")

        remind_to_match = re.search(r"remind me to (.+?) at (.+)$", raw_text, re.IGNORECASE)
        remind_at_match = re.search(r"remind me at (.+?)(?: to (.+))?$", raw_text, re.IGNORECASE)
        if remind_to_match or remind_at_match:
            reminder_text = ""
            reminder_time_text = ""
            if remind_to_match:
                reminder_text = remind_to_match.group(1).strip()
                reminder_time_text = remind_to_match.group(2).strip()
            else:
                reminder_time_text = remind_at_match.group(1).strip()
                reminder_text = (remind_at_match.group(2) or "check in with you").strip()

            try:
                scheduled = self._parse_reminder_time(reminder_time_text)
                if scheduled is None:
                    return CommandResult(handled=True, response="Tell me the reminder time more clearly, for example 5 PM or 5:30 PM.")
                resp = await self.memory_client.post(
                    "/reminders",
                    json={"text": reminder_text, "scheduled_at": scheduled.isoformat()},
                )
                if resp.status_code == 201:
                    data = resp.json()
                    when = datetime.fromisoformat(data["scheduled_at"]).strftime("%I:%M %p").lstrip("0")
                    return CommandResult(handled=True, response=f"Reminder set for {when}: {reminder_text}.", focus_text="Reminder saved.")
                return CommandResult(handled=True, response="Tell me the reminder time more clearly, for example 5 PM or 5:30 PM.")
            except Exception:
                return CommandResult(handled=True, response="I couldn't save that reminder.")

        name = self._extract_spoken_name(raw_text)
        if name is not None:
            if not name:
                return CommandResult(handled=True, response="I didn't catch your name clearly.")
            try:
                await self.memory_client.post("/memories", json={"key": "name", "value": name})
                return CommandResult(handled=True, response=f"I'll remember that. Your name is {name}.", focus_text="Stored personal memory.")
            except Exception:
                return CommandResult(handled=True, response="I couldn't save your name.")

        remember_match = re.search(r"\bremember that (.+)$", raw_text, re.IGNORECASE)
        dont_forget_match = re.search(r"\bdon't forget (.+)$", raw_text, re.IGNORECASE)
        note_match = remember_match or dont_forget_match
        if note_match:
            note = note_match.group(1).strip().strip(".").strip()
            if not note:
                return CommandResult(handled=True, response="Tell me what you want me to remember.")
            try:
                resp = await self.memory_client.get("/memories")
                memories = self._memory_list_to_dict(resp.json())
                notes = memories.get("notes", [])
                if not isinstance(notes, list):
                    notes = []
                notes.append(note)
                await self.memory_client.post("/memories", json={"key": "notes", "value": notes})
                return CommandResult(handled=True, response="Understood. I'll remember that.", focus_text="Stored personal note.")
            except Exception:
                return CommandResult(handled=True, response="I couldn't save that note.")

        return None

    # --- Name capture -------------------------------------------------
    # Session 1 lost three real attempts -- "call me omair", "from now on
    # you should address me as ...", "no no call me omer" -- because only the
    # literal phrase "my name is" matched. They fell through to the AI
    # service, which has no memory write path, and it then said it does not
    # store information about individual users: true for the path taken.
    # Widening this one regex set is the whole fix; routing is untouched.
    _NAME_PATTERNS = (
        re.compile(r"\bmy name'?s\s+(.*)$", re.IGNORECASE),
        re.compile(r"\bmy name is\s+(.*)$", re.IGNORECASE),
        # A bare "call me" also covers "you can call me", "from now on call
        # me" and "no no call me", since this is a search, not a fullmatch.
        re.compile(r"\bcall me\s+(.*)$", re.IGNORECASE),
        re.compile(r"\baddress me as\s+(.*)$", re.IGNORECASE),
        re.compile(r"\brefer to me as\s+(.*)$", re.IGNORECASE),
    )

    # "call me" is also an ordinary request ("call me back", "call me a
    # taxi"). When the tail opens with one of these it is not a name, and
    # the utterance falls through to normal routing instead of being stored.
    _NOT_A_NAME = frozenset(
        {
            "a", "an", "the", "back", "later", "tomorrow", "today",
            "tonight", "now", "soon", "when", "if", "at", "on", "in", "up",
            "please", "again", "after", "before",
        }
    )

    # Vosk appends garble after a name it only half-recognised, e.g.
    # "call me omer or m a r omer". Cut the tail at the first connector.
    _NAME_TAIL_STOP = frozenset(
        {
            "or", "and", "but", "no", "not", "actually", "um", "uh", "okay",
            "ok", "please", "thanks", "thank", "yeah", "so", "sorry",
        }
    )

    def _clean_spoken_name(self, tail: str) -> str:
        """Take a sensible leading name out of a possibly garbled tail.

        Rule: drop non-letter noise, stop at the first connector word, stop
        at a stray single letter (Vosk spelling letters out: "m a r"), and
        keep at most two tokens -- a first and last name is as much as we
        are willing to trust from a single utterance.
        """
        tokens = re.sub(r"[^A-Za-z'\- ]", " ", tail).split()
        kept: list[str] = []
        for token in tokens:
            if token.lower() in self._NAME_TAIL_STOP:
                break
            if len(token) == 1 and kept:
                break
            kept.append(token)
            if len(kept) == 2:
                break
        # Capitalise only what was heard in lower case, so that "McDonald"
        # and an already-correct "Omair" both survive intact.
        return " ".join(t if t[:1].isupper() else t.capitalize() for t in kept)

    def _extract_spoken_name(self, raw_text: str) -> str | None:
        """None = no name intent, or a "call me back" style false match.

        "" = a name intent whose tail held nothing usable.
        """
        for pattern in self._NAME_PATTERNS:
            match = pattern.search(raw_text)
            if match:
                tail = match.group(1).strip()
                break
        else:
            return None

        if not tail:
            return ""
        first = re.sub(r"[^A-Za-z'\-]", "", tail.split()[0]).lower()
        if first in self._NOT_A_NAME:
            return None
        return self._clean_spoken_name(tail)

    def _format_memory_summary(self, memories: list[dict] | dict) -> str:
        memories = self._memory_list_to_dict(memories)
        parts = []
        name = memories.get("name")
        if name:
            parts.append(f"Your name is {name}.")
        notes = memories.get("notes", [])
        if isinstance(notes, list) and notes:
            parts.append(f"I remember: {'; '.join(notes[:3])}.")
        if not parts:
            return "I have not stored anything personal about you yet."
        return " ".join(parts)

    def _format_reminder_summary(self, reminders: list[dict]) -> str:
        entries = []
        for reminder in reminders[:3]:
            try:
                when = datetime.fromisoformat(str(reminder.get("scheduled_at"))).strftime("%I:%M %p").lstrip("0")
            except Exception:
                when = "an unknown time"
            entries.append(f"{when}: {reminder.get('text', 'Reminder')}")
        return "Here are your reminders: " + " | ".join(entries) + "."

    def _handle_music_commands(self, text: str) -> Optional[CommandResult]:
        has_music_target = any(term in text for term in ("theme music", "theme song", "theme", "music", "song"))
        if not has_music_target:
            return None

        if any(phrase in text for phrase in ("restart the theme", "restart theme", "restart the music", "restart music", "restart the song")):
            return CommandResult(handled=True, response="Restarting the theme music.", focus_text="Ambient theme restarting.", action="music", action_target="restart")
        if any(phrase in text for phrase in ("stop the theme", "stop the music", "stop music", "pause the music", "pause music", "turn off the music", "mute the music", "stop the song")):
            return CommandResult(handled=True, response="Stopping the theme music.", focus_text="Ambient theme paused.", action="music", action_target="stop")
        if any(phrase in text for phrase in ("play the theme", "play theme", "play the music", "play music", "play the song", "start the music", "start music", "resume the music", "resume music", "turn on the music")):
            return CommandResult(handled=True, response="Playing the theme music.", focus_text="Ambient theme engaged.", action="music", action_target="play")
        return None

    def _handle_file_operations(self, text: str, raw_text: str | None = None) -> Optional[CommandResult]:
        # `text` is lowercased for matching. File CONTENT is taken from the
        # original-case text so "write Hello World into notes" is not mangled.
        raw = " ".join((raw_text if raw_text is not None else text).strip().split())
        folder_patterns = [
            r"create (?:a )?folder(?: named| called)? (.+)$",
            r"create (?:a )?folder in files(?: named| called)? (.+)$",
            r"create the folder(?: named| called)? (.+)$",
            r"make (?:a )?folder(?: named| called)? (.+)$",
        ]
        for pattern in folder_patterns:
            folder_match = re.search(pattern, text)
            if folder_match:
                folder_name = self._sanitize_name(folder_match.group(1))
                if not folder_name:
                    return CommandResult(handled=True, response=NAME_REJECTION)
                if is_reserved_windows_name(folder_name) or is_reserved_windows_name(folder_match.group(1)):
                    return CommandResult(handled=True, response="That name is reserved by Windows, so I can't use it for a folder.")
                return CommandResult(handled=True, response=f"Creating the folder {folder_name}.", action="file_op", action_target="create_folder", action_data={"name": folder_name})

        file_patterns = [
            r"create (?:a )?file(?: named| called)? (.+)$",
            r"create (?:a )?note(?: in notepad)?(?: named| called)? (.+)$",
            r"create the note(?: in notepad)?(?: named| called)? (.+)$",
            r"make (?:a )?note(?: in notepad)?(?: named| called)? (.+)$",
        ]
        for pattern in file_patterns:
            file_match = re.search(pattern, text)
            if file_match:
                clean_name = self._sanitize_name(file_match.group(1))
                if not clean_name:
                    return CommandResult(handled=True, response=NAME_REJECTION)
                file_name = self._ensure_text_extension(clean_name)
                if not file_name or is_reserved_windows_name(file_match.group(1)):
                    return CommandResult(handled=True, response=FILE_TYPE_REFUSAL)
                return CommandResult(handled=True, response=f"Creating the note called {file_name}.", action="file_op", action_target="create_file", action_data={"name": file_name})

        write_pattern = r"write (.+?) into ([^\n]+)$"
        write_match = re.search(write_pattern, text)
        if write_match:
            raw_match = re.search(write_pattern, raw, re.IGNORECASE)
            content = (raw_match or write_match).group(1).strip()
            clean_name = self._sanitize_name(write_match.group(2))
            if not clean_name:
                return CommandResult(handled=True, response=NAME_REJECTION)
            file_name = self._ensure_text_extension(clean_name)
            if not file_name or is_reserved_windows_name(write_match.group(2)):
                return CommandResult(handled=True, response=FILE_TYPE_REFUSAL)
            return CommandResult(handled=True, response=f"Writing your text into {file_name}.", action="file_op", action_target="write_file", action_data={"name": file_name, "content": content})

        type_pattern = r"type (.+?) in (?:the )?notepad$"
        type_match = re.search(type_pattern, text)
        if type_match:
            raw_type = re.search(type_pattern, raw, re.IGNORECASE)
            content = (raw_type or type_match).group(1).strip()
            file_name = "jarvis_notepad_note.txt"
            return CommandResult(handled=True, response=f"Writing that into {file_name}.", action="file_op", action_target="write_file", action_data={"name": file_name, "content": content})

        return None

    # Relative-date modifiers we can compute exactly. Anything else (e.g.
    # "next friday", "in three weeks") is refused rather than silently
    # answered for today -- answering a question that was not asked is the
    # same class of untruth as fabricating a time. Broader relative-date
    # parsing is deliberately out of scope.
    _DATE_OFFSETS = {"today": 0, "tomorrow": 1, "yesterday": -1}

    def _zone_aware_now(self) -> datetime:
        """'Now' in the user's timezone, not the container's.

        The container runs in UTC while the user is UTC+3, so naive
        datetime.now() is a day behind between 21:00 and midnight local --
        precisely the window JHIT session 1 ran in (23:08-00:12), where it
        reported "Saturday, August 29" at 00:06 on Sunday the 30th. Time
        answers were already zone-aware via build_time_response; dates were
        not. This makes them consistent by reusing the same resolution.
        """
        zone = resolve_default_zone(
            default_timezone=settings.default_timezone, geolocate=get_local_timezone
        )
        return current_time_in(zone) if zone else datetime.now()

    def _handle_date_request(self, text: str, *, now: datetime | None = None) -> CommandResult:
        offset_word = next(
            (w for w in self._DATE_OFFSETS if re.search(rf"\b{w}\b", text)), None
        )

        if offset_word is None and re.search(
            r"\b(next|last|coming|previous|following|in\s+\d+|\d+\s+days?)\b", text
        ):
            return CommandResult(
                handled=True,
                response=(
                    "I can only work out today, tomorrow, or yesterday, "
                    "so I'd rather not guess that one."
                ),
                focus_text="Unsupported date offset.",
            )

        days = self._DATE_OFFSETS.get(offset_word or "today", 0)
        reference = now if now is not None else self._zone_aware_now()
        target = reference + timedelta(days=days)
        formatted = target.strftime("%A, %B %d, %Y")
        if days == 1:
            return CommandResult(handled=True, response=f"Tomorrow's date is {formatted}.")
        if days == -1:
            return CommandResult(handled=True, response=f"Yesterday's date was {formatted}.")
        return CommandResult(handled=True, response=f"Today's date is {formatted}.")

    def _open_action(self, action_key: str) -> CommandResult:
        action = APP_TARGETS.get(action_key, APP_TARGETS["chrome"])
        label = action["label"]
        return CommandResult(handled=True, response=f"Opening {label}.", focus_text=f"Focused action: {label}", action="launch", action_target=action_key)

    async def handle(self, user_input: str, selected_action: str = "", last_action: str = "") -> CommandResult:
        text = normalize(user_input)
        if not text:
            return CommandResult(handled=True, response="I didn't catch anything to act on.")

        if matches_email_action(raw_text=user_input, text=text):
            return CommandResult(handled=True, response=EMAIL_UNCONFIGURED_RESPONSE, focus_text="Email delivery is not configured.")

        if re.fullmatch(r"(?:hi|hello|hey)(?:\s+jarvis)?", text) or any(
            phrase in text for phrase in ("good morning", "good afternoon", "good evening")
        ):
            return CommandResult(handled=True, response=choose_variant("greeting"))
        if text in {"always ready", "always ready sir", "always ready for you", "always ready for you sir"}:
            return CommandResult(handled=True, response=choose_variant("acknowledgement"))
        if "how are you" in text:
            return CommandResult(handled=True, response=choose_variant("how_are_you"))
        if re.search(r"\binteresting\b", text) or "tell me something" in text:
            return CommandResult(handled=True, response=choose_variant("interesting_fact"))
        if re.search(r"\b(joke|funny)\b", text):
            return CommandResult(handled=True, response=choose_variant("joke"))
        if re.search(r"\b(riddle|brain teaser|puzzle)\b", text):
            return CommandResult(handled=True, response=choose_variant("riddle"))
        if "who are you talking to" in text or "who are you speaking to" in text:
            return CommandResult(handled=True, response="I'm talking to you. No one else is part of this conversation through me.")
        if "somebody listening" in text or "someone listening" in text or "anybody listening" in text:
            return CommandResult(handled=True, response="I only process what your microphone sends to Jarvis. I cannot tell whether another app or device is listening.")
        if text in {"who are you", "jarvis who are you"} or text.startswith("jarvis who are you"):
            return CommandResult(handled=True, response="I'm Jarvis, your local assistant on this laptop.")
        if text in {"help", "help me"} or "what can you do" in text:
            return CommandResult(handled=True, response=self.describe_capabilities(), focus_text="Ask for apps, files, or open-ended AI questions.")
        if "what is this" in text:
            label = APP_TARGETS.get(selected_action, APP_TARGETS["chrome"])["label"]
            return CommandResult(handled=True, response=f"This is your Jarvis command center. The current highlighted action is {label}.", focus_text=f"Focused action: {label}")

        memory_result = await self._handle_memory_and_reminders(user_input, text)
        if memory_result is not None:
            return memory_result

        if matches_location(text):
            return CommandResult(handled=True, response=get_location_response())
        if matches_weather(text):
            # Weather is answered here, deterministically, and NEVER by the AI:
            # the model has no weather data and would invent some.
            #
            # With no API key configured this returns a fixed honest line;
            # with a key it calls WeatherAPI / OpenWeatherMap. It stays at its
            # original position in the chain so "what is the weather forecast
            # for the day" is not claimed by matches_date (bare word "day").
            #
            # Two safeguards:
            #  * the blocking urllib calls run in a worker thread, so a slow
            #    provider cannot stall this service's event loop;
            #  * any failure is caught and answered with a fixed line. An
            #    error here would make the gateway silently fall back to the
            #    AI, which is exactly the fabrication path being closed.
            # The operation is bounded inside the thread (see weather.py); the
            # wait_for below is only a backstop, since cancelling the await
            # does not stop a worker thread.
            try:
                weather_resp = await asyncio.wait_for(
                    asyncio.to_thread(
                        get_weather_response,
                        user_input,
                        text,
                        settings.weather_api_key,
                        settings.openweather_api_key,
                    ),
                    timeout=WEATHER_TOTAL_BUDGET_SECONDS + 2.0,
                )
            except Exception:
                weather_resp = WEATHER_FAILED_RESPONSE
            return CommandResult(handled=True, response=weather_resp)
        music_result = self._handle_music_commands(text)
        if music_result is not None:
            return music_result
        if matches_time(text):
            # Resolve against the raw text so city casing survives for the
            # spoken reply ("Tokyo", not "tokyo").
            result = build_time_response(
                user_input,
                default_timezone=settings.default_timezone,
                geolocate=get_local_timezone,
            )
            return CommandResult(
                handled=True,
                response=result.response,
                focus_text=result.focus_text,
            )
        if matches_date(text):
            return self._handle_date_request(text)
        file_result = self._handle_file_operations(text, user_input)
        if file_result is not None:
            return file_result

        if text == "open this" or "open this" in text:
            return self._open_action(selected_action)

        if "open that" in text or "open the last one" in text:
            return self._open_action(last_action)

        action_key = match_action(text)
        if action_key and ("open" in text or "launch" in text or text.endswith("jarvis")):
            return self._open_action(action_key)

        if text.startswith("open "):
            remainder = text.removeprefix("open ").strip()
            action_key = match_action(remainder)
            if action_key:
                return self._open_action(action_key)
            return CommandResult(handled=True, response=f"I heard the request to open {remainder}, but I do not have a configured launcher for it yet.")

        return CommandResult(handled=False, response="", action="ai_fallback")
