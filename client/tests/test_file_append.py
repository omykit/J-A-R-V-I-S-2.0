"""write_file never destroys an existing note: it appends on a new line.

New files are created exclusively ("x"); existing ones are appended to, with
a separating newline added only when the file did not already end in one.
"""

import pytest

import desktop_app
from desktop_app import JarvisClient


class _NoopVoice:
    def __init__(self, *args, **kwargs) -> None:
        pass


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(desktop_app, "VoiceEngine", _NoopVoice)
    monkeypatch.setattr(desktop_app.os, "startfile", lambda p: None, raising=False)
    return JarvisClient({"owner_name": "Omair", "workspace_dir": str(tmp_path)})


def _read(client, name):
    # newline="" so Windows CRLF translation does not hide what was written.
    with (client.notes_dir / name).open("r", encoding="utf-8", newline="") as handle:
        return handle.read().replace("\r\n", "\n")


def test_new_file_is_created_with_content(client):
    client._execute_file_op("write_file", {"name": "fresh.txt", "content": "first"})
    assert _read(client, "fresh.txt") == "first\n"


def test_existing_file_is_appended_not_overwritten(client):
    client._execute_file_op("write_file", {"name": "list.txt", "content": "milk"})
    client._execute_file_op("write_file", {"name": "list.txt", "content": "eggs"})
    client._execute_file_op("write_file", {"name": "list.txt", "content": "bread"})
    assert _read(client, "list.txt") == "milk\neggs\nbread\n"


def test_existing_content_is_preserved_when_no_trailing_newline(client):
    (client.notes_dir / "hand.md").write_bytes(b"typed by hand")
    client._execute_file_op("write_file", {"name": "hand.md", "content": "added"})
    assert _read(client, "hand.md") == "typed by hand\nadded\n"


def test_existing_content_is_preserved_with_trailing_newline(client):
    (client.notes_dir / "hand.txt").write_bytes(b"line one\n")
    client._execute_file_op("write_file", {"name": "hand.txt", "content": "line two"})
    assert _read(client, "hand.txt") == "line one\nline two\n"


def test_existing_crlf_file_is_preserved(client):
    (client.notes_dir / "win.txt").write_bytes(b"one\r\n")
    client._execute_file_op("write_file", {"name": "win.txt", "content": "two"})
    assert _read(client, "win.txt") == "one\ntwo\n"


def test_empty_existing_file_gets_no_leading_blank_line(client):
    (client.notes_dir / "empty.txt").write_bytes(b"")
    client._execute_file_op("write_file", {"name": "empty.txt", "content": "hello"})
    assert _read(client, "empty.txt") == "hello\n"


def test_content_case_and_unicode_are_kept(client):
    client._execute_file_op("write_file", {"name": "case.txt", "content": "Hello World é"})
    assert _read(client, "case.txt") == "Hello World é\n"


def test_exclusive_creation_is_used_for_new_files(client, monkeypatch):
    """A new file is opened with mode 'x', never 'w'."""
    modes = []
    real_open = type(client.notes_dir).open

    def spy(self, mode="r", *args, **kwargs):
        modes.append(mode)
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(type(client.notes_dir), "open", spy)
    client._execute_file_op("write_file", {"name": "spy.txt", "content": "x"})
    assert modes == ["x"]


def test_directory_with_same_name_is_not_clobbered(client):
    (client.notes_dir / "taken.txt").mkdir()
    client._execute_file_op("write_file", {"name": "taken.txt", "content": "x"})
    assert (client.notes_dir / "taken.txt").is_dir()


def test_create_file_still_never_truncates(client):
    client._execute_file_op("write_file", {"name": "keep.txt", "content": "important"})
    client._execute_file_op("create_file", {"name": "keep.txt"})
    assert _read(client, "keep.txt") == "important\n"
