"""Server-side file-op safety: only .txt/.md, no device names, content case kept."""
import pytest

from command_service.handler import FILE_TYPE_REFUSAL, NAME_REJECTION


@pytest.mark.parametrize(
    "text",
    [
        "write calc.exe into foo.bat",
        "write echo hi into run.cmd",
        "write payload into script.ps1",
        "write x into evil.exe",
        "write x into thing.vbs",
        "create a file named setup.bat",
        "create a note called launcher.cmd",
        "write x into double.txt.bat",
    ],
)
async def test_executable_file_types_are_refused(client, text):
    body = (await client.post("/execute", json={"text": text})).json()
    assert body["handled"] is True
    assert body["action"] is None
    assert body["action_data"] is None
    assert body["response"] == FILE_TYPE_REFUSAL


@pytest.mark.parametrize(
    "text", ["write x into con", "write x into nul.txt", "create a file named com1", "create a file named lpt3.md"]
)
async def test_reserved_windows_file_names_are_refused(client, text):
    body = (await client.post("/execute", json={"text": text})).json()
    assert body["action"] is None
    assert body["response"] == FILE_TYPE_REFUSAL


@pytest.mark.parametrize("text", ["create a folder named con", "make a folder called NUL"])
async def test_reserved_windows_folder_names_are_refused(client, text):
    body = (await client.post("/execute", json={"text": text})).json()
    assert body["action"] is None
    assert "reserved" in body["response"].lower()


@pytest.mark.parametrize(
    ("text", "expected_name"),
    [
        ("write hello into notes.md", "notes.md"),
        ("write hello into Notes.MD", "notes.md"),
        ("write hello into notes.txt", "notes.txt"),
        ("write hello into notes", "notes.txt"),
        ("write hello into version 1.2", "version 1.2.txt"),
    ],
)
async def test_allowed_names_still_work(client, text, expected_name):
    body = (await client.post("/execute", json={"text": text})).json()
    assert body["action"] == "file_op"
    assert body["action_target"] == "write_file"
    assert body["action_data"]["name"] == expected_name


async def test_write_content_keeps_original_case(client):
    body = (await client.post("/execute", json={"text": "Write Hello World into Notes"})).json()
    assert body["action_data"]["content"] == "Hello World"
    assert body["action_data"]["name"] == "notes.txt"


async def test_type_in_notepad_content_keeps_original_case(client):
    body = (await client.post("/execute", json={"text": "type Call Mom in notepad"})).json()
    assert body["action_data"]["content"] == "Call Mom"


@pytest.mark.parametrize("raw_name", ["../../evil.bat", "..\\..\\evil.cmd", "C:\\Windows\\evil.exe"])
async def test_traversal_plus_bad_extension_is_refused(client, raw_name):
    body = (await client.post("/execute", json={"text": f"write x into {raw_name}"})).json()
    assert body["action"] is None
    name = (body["action_data"] or {}).get("name", "")
    assert "/" not in name and "\\" not in name


# ── _sanitize_name rejects paths instead of rewriting them ──

PATH_LIKE_NAMES = [
    "../../etc/passwd",
    "..\\..\\windows\\system32",
    "/abs/x.txt",
    "sub/inner.txt",
    "sub\\inner.txt",
    "C:\\Windows\\evil.txt",
    "C:evil.txt",
    "\\\\server\\share\\x.txt",
    "..",
    "...",
    ".",
]


@pytest.mark.parametrize("raw_name", PATH_LIKE_NAMES)
def test_sanitize_name_rejects_paths_and_traversal(raw_name):
    from command_service.handler import CommandHandler

    assert CommandHandler(None)._sanitize_name(raw_name) == ""


@pytest.mark.parametrize("raw_name", PATH_LIKE_NAMES)
@pytest.mark.parametrize(
    "template",
    ["create a file named {}", "create a folder named {}", "write hello into {}"],
)
async def test_path_like_names_never_reach_the_client(client, template, raw_name):
    body = (await client.post("/execute", json={"text": template.format(raw_name)})).json()
    assert body["handled"] is True
    assert body["action"] is None
    assert body["action_data"] is None
    assert body["response"] == NAME_REJECTION


@pytest.mark.parametrize(
    ("raw_name", "expected"),
    [
        ("groceries", "groceries"),
        ("shopping list", "shopping list"),
        ("my-notes_v2", "my-notes_v2"),
        ("meeting notes 2026.txt", "meeting notes 2026.txt"),
        ("a.b.txt", "a.b.txt"),
        ('"quoted name"', "quoted name"),
        ("weird!!name??", "weirdname"),
        ("   spaced   out   ", "spaced out"),
        ("!!!", "note"),
    ],
)
def test_sanitize_name_keeps_ordinary_names(raw_name, expected):
    from command_service.handler import CommandHandler

    assert CommandHandler(None)._sanitize_name(raw_name) == expected


# ── Unicode reserved device names (COM¹ COM² COM³ LPT¹ LPT² LPT³) ──
# _sanitize_name strips non-ASCII, which would turn "com¹" into plain "com";
# the raw name must be checked before that happens.

SUPERSCRIPT_DEVICE_NAMES = [
    "COM¹", "COM²", "COM³", "LPT¹", "LPT²", "LPT³",
    "com¹", "lpt³",
]


@pytest.mark.parametrize("name", SUPERSCRIPT_DEVICE_NAMES)
@pytest.mark.parametrize("suffix", ["", ".txt", ".md"])
@pytest.mark.parametrize(
    "template", ["create a file named {}", "write hello into {}"],
)
async def test_superscript_device_names_are_refused_for_files(client, template, name, suffix):
    body = (await client.post("/execute", json={"text": template.format(name + suffix)})).json()
    assert body["handled"] is True
    assert body["action"] is None
    assert body["action_data"] is None
    assert body["response"] == FILE_TYPE_REFUSAL


@pytest.mark.parametrize("name", SUPERSCRIPT_DEVICE_NAMES)
async def test_superscript_device_names_are_refused_for_folders(client, name):
    body = (await client.post("/execute", json={"text": f"create a folder named {name}"})).json()
    assert body["action"] is None
    assert "reserved" in body["response"].lower()


@pytest.mark.parametrize("name", ["ＣＯＭ１", "ＬＰＴ２.txt"])  # fullwidth COM1 / LPT2
async def test_fullwidth_device_names_are_refused(client, name):
    body = (await client.post("/execute", json={"text": f"create a file named {name}"})).json()
    assert body["action"] is None


@pytest.mark.parametrize("name", ["COM¹", "COM².txt", "lpt³.md", "NUL", "com1.txt", "ＣＯＭ１"])
def test_is_reserved_windows_name_true(name):
    from command_service.handler import is_reserved_windows_name

    assert is_reserved_windows_name(name) is True


@pytest.mark.parametrize("name", ["com", "comic.txt", "lpt", "console", "com10", "communications.md", "my com1 notes", "COM¹x"])
def test_is_reserved_windows_name_false_for_lookalikes(name):
    from command_service.handler import is_reserved_windows_name

    assert is_reserved_windows_name(name) is False


@pytest.mark.parametrize("text", ["create a file named com", "write hi into lpt", "create a file named comic"])
async def test_names_merely_starting_with_com_or_lpt_still_work(client, text):
    body = (await client.post("/execute", json={"text": text})).json()
    assert body["action"] == "file_op"


# ── Long names: the client rejects anything over 64 characters, extension
# included, so the service must never promise a longer one. ──


@pytest.mark.parametrize("length", [59, 60, 61, 64, 65, 80])
@pytest.mark.parametrize("extension", ["", ".md", ".txt"])
async def test_long_file_names_fit_the_client_limit(client, length, extension):
    response = await client.post("/execute", json={"text": f"create a file called {'a' * length}{extension}"})
    name = response.json()["action_data"]["name"]
    assert len(name) <= 64
    assert name.endswith(extension or ".txt")


async def test_long_name_does_not_hide_a_refused_extension(client):
    response = await client.post("/execute", json={"text": f"create a file called {'a' * 70}.bat"})
    assert response.json()["action"] is None
