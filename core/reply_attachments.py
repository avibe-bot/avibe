"""One admission and upload path for every ``file://`` link an Agent sends to IM.

Both the final reply (``MessageDispatcher._upload_file_links``) and a Bot's
``reply`` tool use it, so a file one of them refuses the other refuses too.
Admission is lexical and stat-only: it never opens the file, so a refused file's
bytes are never read. The transport reads an admitted file through
``core.attachment_io`` (``open_regular``), which checks the descriptor's kind
again.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import sys
from typing import Callable, Optional

from config import paths
from config.v2_config import DEFAULT_ATTACHMENT_MAX_BYTES as DEFAULT_MAX_BYTES
from core.reply_enhancer import FileLink

logger = logging.getLogger(__name__)


VIDEO_SUFFIXES = frozenset({".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v"})

# Avibe-home entries that hold state, credentials, pids, sockets or logs. User
# content in the home (``attachments``, ``bots``, ``show``, skills) stays sendable.
_INTERNAL_DIRS = ("config", "state", "run", "runtime", "logs", "show-git")
# Generated and snapshotted images inside ``state``: what an Agent most often sends.
_MEDIA_DIRS = ("media/generated-images", "agent_core/media")
# Directories that hold credentials wherever they are.
_SECRET_DIRS = frozenset({".ssh", ".gnupg"})
_SECRET_NAMES = frozenset({
    "machine.key", ".env", "credentials", "credentials.json", ".netrc", "_netrc", ".pgpass", ".git-credentials",
})
_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
# SSH private keys (``id_rsa``, ``id_ed25519_sk`` ...). Public keys and names
# such as ``id_card.png`` are not secrets.
_SSH_KEY = re.compile(r"id_(?:rsa|dsa|ecdsa|ed25519)(?:_sk)?")


class AttachmentRefused(Exception):
    """A file link that is never handed to a transport; ``reason`` is a stable code.

    Reasons: ``not_found``, ``directory``, ``not_regular_file``, ``protected_path``,
    ``secret_file``, ``too_large``, ``unreadable``. None of them carries content.
    """

    def __init__(self, reason: str, *, size: int | None = None, limit: int | None = None, path: str | None = None):
        super().__init__(reason)
        self.reason = reason
        self.size = size
        self.limit = limit
        self.path = path  # Only for ``too_large``: the admitted realpath, for a download-link fallback.


@dataclass(frozen=True)
class AdmittedFile:
    link: FileLink
    path: str  # realpath; the transport opens this, never the link as written
    title: str
    size: int


def _fold(value: str) -> str:
    if sys.platform == "win32":
        value = os.path.normpath(value)
        if value.startswith(("\\\\?\\", "\\\\.\\")):
            tail = value[4:]
            if tail[:4].casefold() == "unc\\":
                value = "\\\\" + tail[4:]
            elif re.match(r"^[a-zA-Z]:\\", tail):
                value = tail
    return value.casefold() if sys.platform in ("darwin", "win32") else value


def _roots(names) -> list[str]:
    homes = {paths.get_vibe_remote_dir(), paths._default_avibe_dir(), paths._legacy_vibe_remote_dir()}
    roots = []
    for home in homes:
        for name in names:
            roots.append(os.path.normpath(os.path.join(home, name)))
            roots.append(os.path.realpath(os.path.join(home, name)))
    return [_fold(root) for root in roots]


def _protected_roots() -> list[str]:
    # Media exceptions apply only to state, never to overlapping config/Vault
    # roots, even when a state directory is itself a symlink.
    roots = _roots(tuple(name for name in _INTERNAL_DIRS if name != "state"))
    vault = os.environ.get("AVAULT_HOME")
    if vault is not None:
        from core.avault_verification import build_avault_subprocess_env

        vault = build_avault_subprocess_env(base_env={"AVAULT_HOME": vault}, deliver_run=True)["AVAULT_HOME"]
        roots.extend(_fold(root) for root in (os.path.normpath(vault), os.path.realpath(vault)))
    return roots


def _inside(path: str, roots: list[str]) -> bool:
    return any(path == root or path.startswith(root.rstrip(os.sep) + os.sep) for root in roots)


def protected_reason(path: str) -> str | None:
    """Why an absolute path must never be sent, from its name alone (no access)."""
    folded = _fold(os.path.normpath(path))
    # Drive/UNC aliases compare like their ordinary spelling on both sides.
    # Other device namespaces have no safe lexical filesystem equivalent.
    if sys.platform == "win32" and folded.startswith(("\\\\?\\", "\\\\.\\")):
        return "protected_path"
    # Resolve the protected state root, never the media exception itself: a
    # replaced media directory must not whitelist its protected symlink target.
    states = _roots(("state",))
    if _inside(folded, _protected_roots()):
        return "protected_path"
    for root in states:
        media = [os.path.normpath(os.path.join(root, name)) for name in _MEDIA_DIRS]
        if _inside(folded, [root]) and not _inside(folded, media):
            return "protected_path"
    parts = (PureWindowsPath(folded) if sys.platform == "win32" else Path(folded)).parts
    if any(part.casefold() in _SECRET_DIRS for part in parts[:-1]):
        return "protected_path"
    name = parts[-1].casefold() if parts else ""
    if (name in _SECRET_NAMES or name.startswith(".env.") or name.endswith(_SECRET_SUFFIXES)
            or _SSH_KEY.fullmatch(name)):
        return "secret_file"
    return None


def title_for(link: FileLink, resolved: str) -> str:
    """The link label as the upload title, keeping the file's extension."""
    title = (link.label or "").strip() or os.path.basename(link.path)
    suffix = Path(resolved).suffix
    if suffix and not Path(title).suffix:
        title = f"{title}{suffix}"
    return title


def admit(link: FileLink, *, max_bytes: int | None) -> AdmittedFile:
    """Worker only (stats the path). Raises ``AttachmentRefused`` or ``DatabaseReadDenied``."""
    from core.live_database_files import DatabaseReadDenied, require_non_database_file

    # Keep symlink/.. traversal intact for stat and realpath. protected_reason
    # normalizes its own lexical copy without changing the file we open.
    requested = link.path if os.path.isabs(link.path) else os.path.join(os.getcwd(), link.path)
    reason = protected_reason(requested)
    if reason:
        raise AttachmentRefused(reason)
    try:
        info = os.stat(requested)
    except (FileNotFoundError, NotADirectoryError):
        raise AttachmentRefused("not_found") from None
    except OSError:
        raise AttachmentRefused("unreadable") from None
    if stat.S_ISDIR(info.st_mode):
        raise AttachmentRefused("directory")
    if not stat.S_ISREG(info.st_mode):
        raise AttachmentRefused("not_regular_file")  # FIFO, socket, device
    resolved = os.path.realpath(requested)
    reason = protected_reason(resolved)
    if reason:
        raise AttachmentRefused(reason)  # A link that leads into a protected place.
    try:
        require_non_database_file(resolved)
    except DatabaseReadDenied:
        raise AttachmentRefused("protected_path") from None
    if max_bytes is not None and info.st_size > max_bytes:
        raise AttachmentRefused("too_large", size=info.st_size, limit=max_bytes, path=resolved)
    return AdmittedFile(link, resolved, title_for(link, resolved), info.st_size)


async def admit_file(link: FileLink, *, max_bytes: int | None) -> AdmittedFile:
    """Admit one link off the loop, under its folder's health (``FolderTimeout``)."""
    from core.folder_health import read_folder

    return await read_folder(Path(link.path).parent, lambda: admit(link, max_bytes=max_bytes))


def upload_limit(im_client, context, config) -> int:
    """The smaller of the platform's own limit and ``runtime.attachment_max_bytes``."""
    configured = getattr(config, "attachment_max_bytes",
                         getattr(getattr(config, "runtime", None), "attachment_max_bytes", None))
    if not isinstance(configured, int) or isinstance(configured, bool) or configured <= 0:
        configured = DEFAULT_MAX_BYTES
    limit_for = getattr(im_client, "upload_limit_bytes", None)
    platform = limit_for(context) if callable(limit_for) else None
    return min(configured, platform) if platform else configured


def supports_uploads(im_client, context) -> bool:
    supported = getattr(im_client, "supports_file_upload", None)
    if callable(supported):
        return bool(supported(context))
    return callable(getattr(im_client, "upload_file_from_path", None))


def is_video(path: str) -> bool:
    return Path(path).suffix.lower() in VIDEO_SUFFIXES


async def upload(
    im_client,
    context,
    file: AdmittedFile,
    *,
    require_id: bool = False,
    image_as_file: Callable[[Exception], bool] = lambda _err: True,
) -> Optional[str]:
    """Send one admitted file and return the transport's id (empty when it has none).

    A video goes as a video, an image as an image and, when the image endpoint
    fails and ``image_as_file`` allows it, once more as a file. ``require_id``
    treats an image upload without an id as failed.
    """
    from core.folder_health import FolderTimeout
    from core.live_database_files import DatabaseReadDenied

    if is_video(file.path):
        return await im_client.upload_video_from_path(context, file_path=file.path, title=file.title)
    if file.link.is_image:
        try:
            result = await im_client.upload_image_from_path(context, file_path=file.path, title=file.title)
            if require_id and not result:
                raise RuntimeError("image upload returned no message id")
            return result
        except (DatabaseReadDenied, FolderTimeout, NotImplementedError):
            raise  # Never retry a protected, unavailable or unsupported attachment as another type.
        except Exception as err:
            if not image_as_file(err):
                raise
            logger.warning("Image upload failed for %s, fallback to file upload: %r", file.link.path, err)
    return await im_client.upload_file_from_path(context, file_path=file.path, title=file.title)
