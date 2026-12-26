"""Legacy monolith (root command_handler.py): same file-op restrictions.

Lives in client/tests only so it runs under the existing pytest testpaths;
conftest.py puts the repo root on sys.path. The legacy app is still launched
by the startup Run key / root start-jarvis.bat, so it must not be able to
create or auto-open executable files, and it must never truncate an existing
note: writes create exclusively and otherwise append on a new line.
"""

from pathlib import Path

import pytest

import command_handler
from command_handler import FILE_TYPE_REFUSAL, NAME_REJECTION, CommandHandler


@pytest.fixture
def handler(monkeypatch, tmp_path):
    opened: list[str] = []
    monkeypatch.setattr(command_handler.os, "startfile", lambda p: opened.append(str(p)), raising=False)
    instance = CommandHandler(config={"workspace_dir": str(tmp_path)}, project_dir=tmp_path)
    instance.opened = opened
    return instance


def _files(handler):
    return sorted(p.relative_to(handler.notes_dir).as_posix() for p in handler.notes_dir.rglob("*"))


@pytest.mark.parametrize(
    "text",
    [
        "write calc.exe into foo.bat",
        "write echo hi into run.cmd",
        "write payload into script.ps1",
        "write x into evil.exe",
        "write x into thing.vbs",
        "write x into double.txt.bat",
        "create a file named setup.bat",
        "create a note called launcher.cmd",
    ],
)
def test_executable_types_are_refused(handler, text):
    result = handler._handle_file_operations(text)
    assert result.response == FILE_TYPE_REFUSAL
    assert _files(handler) == []
    assert handler.opened == []


@pytest.mark.parametrize(
    "text", ["write x into con", "write x into nul.txt", "create a file named com1", "create a file named lpt3.md"]
)
def test_reserved_windows_names_are_refused(handler, text):
    result = handler._handle_file_operations(text)
    assert result.response == FILE_TYPE_REFUSAL
    assert _files(handler) == []


@pytest.mark.parametrize("text", ["create a folder named con", "make a folder called nul"])
def test_reserved_folder_names_are_refused(handler, text):
    handler._handle_file_operations(text)
    assert _files(handler) == []


@pytest.mark.parametrize(
    "name", ["../../evil.txt", "..\\..\\evil.txt", "/abs/x.txt", "C:\\Windows\\evil.txt", "C:evil.txt", "..", "sub/inner.txt"]
)
@pytest.mark.parametrize("template", ["create a file named {}", "create a folder named {}", "write hi into {}"])
def test_path_like_names_are_rejected(handler, tmp_path, template, name):
    result = handler._handle_file_operations(template.format(name))
    assert result.response == NAME_REJECTION
    assert _files(handler) == []
    assert [p.name for p in tmp_path.iterdir()] == ["notes"]


def test_allowed_write_works_and_is_not_opened(handler):
    result = handler._handle_file_operations("write buy milk into groceries")
    assert result.response == "Wrote your text into groceries.txt."
    assert (handler.notes_dir / "groceries.txt").read_text(encoding="utf-8") == "buy milk\n"
    assert handler.opened == []


def test_allowed_create_works_and_is_not_opened(handler):
    result = handler._handle_file_operations("create a file named shopping")
    assert "shopping.txt" in result.response
    assert "opened" not in result.response.lower()
    assert (handler.notes_dir / "shopping.txt").exists()
    assert handler.opened == []


def test_markdown_is_allowed(handler):
    handler._handle_file_operations("write hello into todo.md")
    assert (handler.notes_dir / "todo.md").exists()


def test_type_in_notepad_is_not_opened(handler):
    result = handler._handle_file_operations("type remember this in notepad")
    assert (handler.notes_dir / "jarvis_notepad_note.txt").exists()
    assert "opened" not in result.response.lower()
    assert handler.opened == []


def test_folder_creation_still_works(handler):
    handler._handle_file_operations("create a folder named projects")
    assert (handler.notes_dir / "projects").is_dir()


def _read(handler, name):
    with (handler.notes_dir / name).open("r", encoding="utf-8", newline="") as fh:
        return fh.read().replace("\r\n", "\n")


def test_write_creates_new_file_exclusively(handler, monkeypatch):
    modes = []
    real_open = type(handler.notes_dir).open

    def spy(self, mode="r", *args, **kwargs):
        modes.append(mode)
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(type(handler.notes_dir), "open", spy)
    handler._handle_file_operations("write first into fresh")
    assert modes == ["x"]
    assert _read(handler, "fresh.txt") == "first\n"


def test_write_appends_to_existing_file_never_truncates(handler):
    handler._handle_file_operations("write milk into list")
    handler._handle_file_operations("write eggs into list")
    handler._handle_file_operations("write bread into list")
    assert _read(handler, "list.txt") == "milk\neggs\nbread\n"


def test_write_appends_after_hand_edited_file_without_trailing_newline(handler):
    (handler.notes_dir / "hand.md").write_bytes(b"typed by hand")
    handler._handle_file_operations("write added into hand.md")
    assert _read(handler, "hand.md") == "typed by hand\nadded\n"


def test_write_appends_after_file_with_trailing_newline(handler):
    (handler.notes_dir / "hand.txt").write_bytes(b"line one\n")
    handler._handle_file_operations("write line two into hand")
    assert _read(handler, "hand.txt") == "line one\nline two\n"


def test_write_to_empty_existing_file_adds_no_blank_line(handler):
    (handler.notes_dir / "empty.txt").write_bytes(b"")
    handler._handle_file_operations("write hello into empty")
    assert _read(handler, "empty.txt") == "hello\n"


def test_type_in_notepad_appends_instead_of_overwriting(handler):
    handler._handle_file_operations("type first in notepad")
    handler._handle_file_operations("type second in the notepad")
    assert _read(handler, "jarvis_notepad_note.txt") == "first\nsecond\n"


def test_create_file_never_truncates_existing_note(handler):
    handler._handle_file_operations("write important into keep")
    handler._handle_file_operations("create a file named keep")
    assert _read(handler, "keep.txt") == "important\n"


def test_write_onto_directory_name_does_not_clobber_it(handler):
    (handler.notes_dir / "taken.txt").mkdir()
    with pytest.raises(OSError):
        handler._handle_file_operations("write x into taken")
    assert (handler.notes_dir / "taken.txt").is_dir()


@pytest.mark.parametrize(
    "name",
    ["COM¹", "COM²", "COM³", "LPT¹", "LPT²", "LPT³", "com¹.txt", "lpt³.md", "COM².txt"],
)
@pytest.mark.parametrize("template", ["create a file named {}", "write hi into {}", "create a folder named {}"])
def test_unicode_reserved_device_names_are_refused(handler, template, name):
    handler._handle_file_operations(template.format(name))
    assert _files(handler) == []


@pytest.mark.parametrize("text", ["create a file named com", "write hi into lpt", "create a file named comic"])
def test_names_merely_starting_with_com_or_lpt_still_work(handler, text):
    handler._handle_file_operations(text)
    assert len(_files(handler)) == 1


def test_sanitize_and_extension_helpers(handler):
    assert handler._sanitize_name("../x") == ""
    assert handler._sanitize_name("..") == ""
    assert handler._sanitize_name("shopping list") == "shopping list"
    assert handler._ensure_text_extension("v1.2") == "v1.2.txt"
    assert handler._ensure_text_extension("noext") == "noext.txt"
    assert handler._ensure_text_extension("run.bat") == ""
    assert handler._ensure_text_extension("con") == ""
