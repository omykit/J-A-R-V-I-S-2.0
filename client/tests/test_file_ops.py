"""Client-side file-op safety: the last boundary before the filesystem.

The command-service sanitises names, but the client must not trust it. These
tests feed hostile action_data straight into _execute_file_op and check that
nothing is written outside notes/, nothing executable is created, and nothing
is opened automatically.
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
    opened: list[str] = []
    monkeypatch.setattr(desktop_app.os, "startfile", lambda p: opened.append(str(p)), raising=False)
    instance = JarvisClient({"owner_name": "Omair", "workspace_dir": str(tmp_path)})
    instance.opened = opened
    return instance


def _files_under(root):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


def test_write_file_writes_inside_notes_and_does_not_open(client, tmp_path):
    client._execute_file_op("write_file", {"name": "groceries.txt", "content": "Buy Milk"})
    assert (client.notes_dir / "groceries.txt").read_text(encoding="utf-8") == "Buy Milk\n"
    assert client.opened == []


def test_create_file_does_not_open(client):
    client._execute_file_op("create_file", {"name": "todo.md"})
    assert (client.notes_dir / "todo.md").exists()
    assert client.opened == []


def test_create_folder_still_works(client):
    client._execute_file_op("create_folder", {"name": "projects"})
    assert (client.notes_dir / "projects").is_dir()


@pytest.mark.parametrize(
    "name",
    [
        "run.bat",
        "run.cmd",
        "script.ps1",
        "calc.exe",
        "thing.vbs",
        "link.lnk",
        "noextension",
        "double.txt.bat",
    ],
)
def test_disallowed_file_types_are_rejected(client, name):
    client._execute_file_op("write_file", {"name": name, "content": "calc.exe"})
    client._execute_file_op("create_file", {"name": name})
    assert _files_under(client.notes_dir) == []
    assert client.opened == []


@pytest.mark.parametrize(
    "name",
    [
        "../escape.txt",
        "..\\escape.txt",
        "sub/inner.txt",
        "sub\\inner.txt",
        "C:\\Windows\\evil.txt",
        "C:evil.txt",
        "/abs/evil.txt",
        "\\\\server\\share\\evil.txt",
        "..",
        ".hidden.txt",
        "name with:colon.txt",
        "trailing.txt.",
        "pipe|name.txt",
    ],
)
def test_traversal_and_unsafe_names_are_rejected(client, tmp_path, name):
    client._execute_file_op("write_file", {"name": name, "content": "x"})
    client._execute_file_op("create_file", {"name": name})
    client._execute_file_op("create_folder", {"name": name})
    assert _files_under(client.notes_dir) == []
    # Nothing leaked next to notes/ either (tmp_path holds only notes/).
    assert [p.name for p in tmp_path.iterdir()] == ["notes"]


@pytest.mark.parametrize("name", ["con.txt", "NUL.txt", "aux", "com1.md", "lpt9.txt", "CON"])
def test_windows_reserved_names_are_rejected(client, name):
    client._execute_file_op("write_file", {"name": name, "content": "x"})
    client._execute_file_op("create_folder", {"name": name})
    assert _files_under(client.notes_dir) == []


@pytest.mark.parametrize(
    "name",
    [
        "COM¹", "COM²", "COM³", "LPT¹", "LPT²", "LPT³",
        "COM¹.txt", "COM².md", "lpt³.txt", "com¹.md",
        "ＣＯＭ１.txt",  # fullwidth COM1
    ],
)
def test_unicode_reserved_device_names_are_rejected(client, name):
    client._execute_file_op("write_file", {"name": name, "content": "x"})
    client._execute_file_op("create_file", {"name": name})
    client._execute_file_op("create_folder", {"name": name})
    assert _files_under(client.notes_dir) == []


@pytest.mark.parametrize("name", ["com.txt", "comic.txt", "lpt.md", "console.txt", "com10.txt"])
def test_names_merely_resembling_devices_are_allowed(client, name):
    client._execute_file_op("write_file", {"name": name, "content": "x"})
    assert (client.notes_dir / name).exists()


@pytest.mark.parametrize("bad", [None, 123, ["a.txt"], "", "   ", "x" * 65 + ".txt"])
def test_non_string_empty_or_oversized_names_are_rejected(client, bad):
    client._execute_file_op("write_file", {"name": bad, "content": "x"})
    assert _files_under(client.notes_dir) == []


def test_missing_action_data_is_a_noop(client):
    client._execute_file_op("write_file", None)
    assert _files_under(client.notes_dir) == []
