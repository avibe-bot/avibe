"""MESSAGE-DELIVERY-348: which local files an Agent may send to IM through a ``file://`` link.

``core.reply_attachments.admit`` is the one admission both the final reply and a
Bot's ``reply`` tool use. It decides from the path's name and ``stat`` alone, so a
refused file is never opened.
"""

import os
import ntpath
from pathlib import PureWindowsPath
from types import SimpleNamespace

import pytest

from core.reply_attachments import DEFAULT_MAX_BYTES, AttachmentRefused, admit, upload_limit
from core.reply_enhancer import FileLink


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "avibe"
    monkeypatch.setenv("AVIBE_HOME", str(root))
    monkeypatch.delenv("AVAULT_HOME", raising=False)
    return root


def _file(path, data=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _refusal(path, max_bytes=None):
    with pytest.raises(AttachmentRefused) as caught:
        admit(FileLink("f", str(path)), max_bytes=max_bytes)
    return caught.value


@pytest.mark.parametrize("relative", [
    "state/vibe.sqlite", "state/vault/system/model_hub.source", "state/settings.json", "run/vibe.sock",
    "runtime/status.json", "config/config.json", "logs/vibe_remote.log", "show-git/ses1.git/HEAD",
])
def test_avibe_internal_directories_are_refused(home, relative):
    """MESSAGE-DELIVERY-348: internal runtime files are refused as attachments."""
    assert _refusal(_file(home / relative)).reason == "protected_path"


def test_protected_place_is_refused_before_its_existence_is_checked(home):
    assert _refusal(home / "state" / "absent.json").reason == "protected_path"


def test_legacy_and_default_homes_are_protected_beside_a_custom_one(home):
    default = os.path.expanduser("~/.avibe/state/settings.json")
    legacy = os.path.expanduser("~/.vibe_remote/config/config.json")
    for path in (default, legacy):
        assert _refusal(path).reason == "protected_path"


def test_the_vault_store_named_by_avault_home_is_refused(tmp_path, home, monkeypatch):
    store = tmp_path / "vault-store"
    monkeypatch.setenv("AVAULT_HOME", str(store))
    assert _refusal(_file(store / "secrets.db")).reason == "protected_path"


@pytest.mark.parametrize("configured", ["./vault-store", ""])
def test_relative_and_empty_vault_homes_protect_the_launchers_store(tmp_path, home, monkeypatch, configured):
    launch = tmp_path / "launch"
    launch.mkdir()
    monkeypatch.chdir(launch)
    monkeypatch.setenv("AVAULT_HOME", configured)
    store = launch / "vault-store" if configured else launch
    secret = _file(store / "secrets.db")
    alias = tmp_path / "report.txt"
    alias.symlink_to(secret)
    for path in (secret, alias):
        assert _refusal(path).reason == "protected_path"


@pytest.mark.parametrize("name,reason", [
    ("machine.key", "secret_file"), ("server.pem", "secret_file"), ("tls.KEY", "secret_file"),
    ("bundle.p12", "secret_file"), ("id_rsa", "secret_file"), ("id_ed25519_sk", "secret_file"),
    (".env", "secret_file"), (".env.local", "secret_file"), ("credentials", "secret_file"),
    ("credentials.json", "secret_file"), (".netrc", "secret_file"), (".git-credentials", "secret_file"),
    (".ssh/config", "protected_path"), (".gnupg/pubring.kbx", "protected_path"),
])
def test_secret_files_are_refused_anywhere(tmp_path, home, name, reason):
    """MESSAGE-DELIVERY-348: credential names are refused in any directory."""
    assert _refusal(_file(tmp_path / "work" / name)).reason == reason


@pytest.mark.parametrize("target,reason", [
    ("avibe/state/settings.json", "protected_path"), ("elsewhere/machine.key", "secret_file"),
])
def test_a_symlink_is_judged_by_its_real_target(tmp_path, home, target, reason):
    """MESSAGE-DELIVERY-348: symlink targets retain attachment protection."""
    real = _file(tmp_path / target)
    link = tmp_path / "out" / "report.txt"
    link.parent.mkdir()
    link.symlink_to(real)
    assert _refusal(link).reason == reason


def test_a_generated_image_link_into_state_is_refused(home):
    images = home / "state" / "media" / "generated-images"
    images.mkdir(parents=True)
    (images / "image-1.png").symlink_to(_file(home / "state" / "settings.json"))
    assert _refusal(images / "image-1.png").reason == "protected_path"
    assert _refusal(images / ".." / ".." / "settings.json").reason == "protected_path"


@pytest.mark.parametrize("media", ["state/media/generated-images", "state/agent_core/media"])
@pytest.mark.parametrize("target", ["state", "config", "logs", "vault-store"])
def test_a_media_directory_symlink_cannot_whitelist_a_protected_tree(tmp_path, home, monkeypatch, media, target):
    protected = home / target if target != "vault-store" else tmp_path / target
    monkeypatch.setenv("AVAULT_HOME", str(tmp_path / "vault-store"))
    secret = _file(protected / "settings.json")
    images = home / media
    images.parent.mkdir(parents=True, exist_ok=True)
    images.symlink_to(protected, target_is_directory=True)
    for path in (images / "settings.json", secret):
        assert _refusal(path).reason == "protected_path"


@pytest.mark.parametrize("ancestor", ["home", "state"])
def test_media_stays_sendable_with_a_relocated_home_or_state(tmp_path, home, ancestor):
    relocated = tmp_path / "relocated"
    relocated.mkdir()
    link = home if ancestor == "home" else home / "state"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(relocated, target_is_directory=True)
    image = _file(home / "state/media/generated-images/image.png")
    assert admit(FileLink("", str(image)), max_bytes=None).path == str(image.resolve())


@pytest.mark.parametrize("target", ["config", "vault-store"])
def test_media_exceptions_do_not_override_overlapping_protected_roots(tmp_path, home, monkeypatch, target):
    protected = home / "config" if target == "config" else tmp_path / "vault-store"
    monkeypatch.setenv("AVAULT_HOME", str(tmp_path / "vault-store"))
    secret = _file(protected / "media/generated-images/settings.json")
    home.mkdir(exist_ok=True)
    (home / "state").symlink_to(protected, target_is_directory=True)
    for path in (home / "state/media/generated-images/settings.json", secret):
        assert _refusal(path).reason == "protected_path"


def test_symlink_parent_traversal_uploads_the_requested_file_not_a_lexical_neighbour(tmp_path, home):
    work, exports = tmp_path / "work", tmp_path / "exports"
    _file(work / "report.pdf", b"unrelated")
    expected = _file(exports / "report.pdf", b"requested report")
    (exports / "nested").mkdir()
    (work / "link").symlink_to(exports / "nested", target_is_directory=True)
    requested = work / "link" / ".." / "report.pdf"
    admitted = admit(FileLink("report", str(requested)), max_bytes=None)
    assert admitted.path == str(expected)
    assert admitted.size == len(b"requested report")


def test_a_symlinked_directory_into_the_home_is_refused(tmp_path, home):
    _file(home / "config" / "config.json")
    (tmp_path / "share").symlink_to(home / "config", target_is_directory=True)
    assert _refusal(tmp_path / "share" / "config.json").reason == "protected_path"


@pytest.mark.parametrize("outer_home", ["default", "legacy"])
@pytest.mark.parametrize("media", ["media/generated-images", "agent_core/media"])
def test_each_state_root_enforces_its_own_media_exceptions(home, outer_home, media):
    from config import paths

    outer = paths._default_avibe_dir() if outer_home == "default" else paths._legacy_vibe_remote_dir()
    relocated = _file(outer / "state" / media / "settings.json").parent
    home.mkdir(exist_ok=True)
    (home / "state").symlink_to(relocated, target_is_directory=True)
    # The outer home's media exception cannot exempt the inner home's state.
    for path in (home / "state/settings.json", relocated / "settings.json"):
        assert _refusal(path).reason == "protected_path"
    image = _file(relocated / "media/generated-images/chart.png")
    assert admit(FileLink("", str(image)), max_bytes=None).path == str(image)


def test_missing_paths_directories_and_special_files_are_refused(tmp_path, home):
    """MESSAGE-DELIVERY-348: only existing regular files can be attached."""
    assert _refusal(tmp_path / "missing.txt").reason == "not_found"
    (tmp_path / "dangling.txt").symlink_to(tmp_path / "gone.txt")
    assert _refusal(tmp_path / "dangling.txt").reason == "not_found"
    assert _refusal(tmp_path).reason == "directory"
    os.mkfifo(tmp_path / "pipe")
    assert _refusal(tmp_path / "pipe").reason == "not_regular_file"  # Never opened, so it never blocks.
    assert _refusal("/dev/null").reason == "not_regular_file"


def test_a_file_over_the_limit_is_refused_with_its_size(tmp_path, home):
    """MESSAGE-DELIVERY-348: oversized files report their size and limit."""
    big = _file(tmp_path / "big.bin", b"x" * 11)
    refusal = _refusal(big, max_bytes=10)
    assert (refusal.reason, refusal.size, refusal.limit) == ("too_large", 11, 10)
    assert admit(FileLink("big", str(big)), max_bytes=11).size == 11


@pytest.mark.parametrize("relative", [
    "attachments/upload.png", "bots/research/chart.png", "show/ses1/index.html",
    "state/media/generated-images/image-1.png", "state/agent_core/media/" + "a" * 64 + ".png",
])
def test_user_content_in_the_home_stays_sendable(home, relative):
    path = _file(home / relative)
    admitted = admit(FileLink("chart", str(path)), max_bytes=None)
    assert admitted.path == os.path.realpath(path)
    assert admitted.title == "chart" + path.suffix


@pytest.mark.parametrize("name", ["id_card.png", "id_rsa.pub", "keys.txt", "environment.md", "my.env.md", "report.pdf"])
def test_ordinary_names_are_not_secrets(tmp_path, home, name):
    assert admit(FileLink("", str(_file(tmp_path / name))), max_bytes=None).title == name


def test_the_limit_is_the_smaller_of_the_platform_and_the_setting():
    from modules.im.discord import DiscordBot
    from modules.im.feishu import FeishuBot
    from modules.im.telegram import TelegramBot

    def limit(client, configured):
        return upload_limit(client, None, SimpleNamespace(runtime=SimpleNamespace(attachment_max_bytes=configured)))

    discord, telegram, lark = (object.__new__(cls) for cls in (DiscordBot, TelegramBot, FeishuBot))
    assert limit(discord, None) == DEFAULT_MAX_BYTES
    assert limit(telegram, None) == telegram.max_upload_bytes == 50 * 1024 * 1024
    assert limit(lark, 10**9) == 30 * 1024 * 1024
    assert limit(discord, 1000) == 1000
    unstated = SimpleNamespace(upload_limit_bytes=lambda _context: None)  # WeChat states none.
    assert limit(unstated, 10**10) == 10**10
    for invalid in (0, -1, "1000", True):
        assert limit(unstated, invalid) == DEFAULT_MAX_BYTES


@pytest.mark.parametrize("configured,expected", [(1024, 1024), (200 * 1024 * 1024, 200 * 1024 * 1024),
                                               (2 * 1024**3, 1024**3)])
def test_saved_upload_limit_survives_the_startup_controller_projection(home, configured, expected):
    from config.v2_config import V2Config
    from modules.im.slack import SlackBot
    from vibe.system_secrets import controller_config

    config = V2Config.default()
    config.runtime.attachment_max_bytes = configured
    config.save()
    runtime = controller_config(V2Config.load())
    slack = object.__new__(SlackBot)
    assert upload_limit(slack, None, runtime) == expected


@pytest.mark.parametrize("root", [r"C:\Users\Alice\.avibe", r"\\server\share\Alice\.avibe"])
@pytest.mark.parametrize("home_style,candidate_style", [
    ("plain", "extended"), ("extended", "plain"), ("plain", "device"),
    ("device", "plain"), ("extended", "mixed"), ("plain", "mixed"),
    ("plain", "extended-mixed"), ("plain", "device-mixed"), ("plain", "plain"),
])
def test_windows_attachment_policy_compares_equivalent_namespaces(monkeypatch, root, home_style, candidate_style):
    """Namespace aliases must preserve protection and the media exceptions on both checks."""
    from core import avault_verification, reply_attachments as attachments

    def spelling(value, style):
        if style.endswith("-mixed"):
            return spelling(value, style.removesuffix("-mixed")).swapcase().replace("\\", "/")
        if style in {"extended", "device"}:
            prefix = "\\\\?\\" if style == "extended" else "\\\\.\\"
            return prefix + ("UNC\\" + value[2:] if value.startswith("\\\\") else value)
        if style == "mixed":
            return value.swapcase().replace("\\", "/")
        return value

    # Substitute only this module's OS facade, never the test runner's host OS.
    monkeypatch.setattr(attachments, "os", SimpleNamespace(path=ntpath, sep="\\", environ={
        "AVAULT_HOME": spelling(ntpath.join(root, "vault-store"), home_style),
    }))
    monkeypatch.setattr(attachments, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(attachments, "Path", PureWindowsPath)
    monkeypatch.setattr(avault_verification, "os", SimpleNamespace(name="nt", path=ntpath))
    monkeypatch.setattr(attachments, "paths", SimpleNamespace(**{
        name: lambda: spelling(root, home_style)
        for name in ("get_vibe_remote_dir", "_default_avibe_dir", "_legacy_vibe_remote_dir")
    }))
    for relative, reason in [
        (r"config\config.json", "protected_path"), (r"state\settings.json", "protected_path"),
        (r"vault-store\records.bin", "protected_path"), (r"work\.ssh\config", "protected_path"),
        (r"work\.gnupg\pubring.kbx", "protected_path"), (r"work\.env", "secret_file"),
        (r"work\server.pem", "secret_file"), (r"state\media\generated-images\chart.png", None),
        (r"state\agent_core\media\chart.png", None), (r"attachments\report.pdf", None),
        (r"config-backup\report.pdf", None),
    ]:
        candidate = spelling(ntpath.join(root, relative), candidate_style)
        assert attachments.protected_reason(candidate) == reason, candidate
    for device in (r"\\?\GLOBALROOT\Device\HarddiskVolume1\private.txt", r"\\.\PhysicalDrive0", r"\\?\Volume{123}\private.txt"):
        assert attachments.protected_reason(device) == "protected_path"
