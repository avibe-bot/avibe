"""Normalize native IM events into platform-agnostic inbound message facts."""

from __future__ import annotations

from typing import Any, Optional

from core.delivery_target import MessageKind

from .base import FileAttachment


# Slack's WYSIWYG composer emits a ``rich_text`` block for every message a human
# sends from a modern client, so the mere presence of ``blocks`` carries no
# signal about whether the event is ordinary text. Classification therefore
# inspects block CONTENT: only composer-shaped rich text is ordinary, and any
# other or unrecognized shape (app-authored layout blocks, media, interactive
# elements, future element types) fails closed.
_SLACK_RICH_TEXT_CONTAINERS = frozenset(
    {
        "rich_text_section",
        "rich_text_list",
        "rich_text_quote",
        "rich_text_preformatted",
    }
)
_SLACK_RICH_TEXT_LEAVES = frozenset(
    {
        "text",
        "link",
        "emoji",
        "user",
        "usergroup",
        "channel",
        "team",
        "date",
        "broadcast",
        "color",
    }
)


def _is_composer_rich_text_element(element: Any) -> bool:
    """Return True when one rich-text node is plain composer output."""

    if not isinstance(element, dict):
        return False
    element_type = element.get("type")
    if element_type in _SLACK_RICH_TEXT_LEAVES:
        return True
    if element_type not in _SLACK_RICH_TEXT_CONTAINERS:
        return False
    children = element.get("elements")
    if not isinstance(children, list):
        return False
    return all(_is_composer_rich_text_element(child) for child in children)


def is_plain_slack_composer_blocks(blocks: Any) -> bool:
    """Return True when ``blocks`` only contains text a human could have typed.

    An absent or empty array is the pre-Block-Kit client shape and stays
    ordinary. Anything else must be exclusively ``rich_text`` blocks whose
    nested elements are all recognized text nodes.
    """

    if blocks is None:
        return True
    if not isinstance(blocks, list):
        return False
    if not blocks:
        return True
    for block in blocks:
        if not isinstance(block, dict) or block.get("type") != "rich_text":
            return False
        elements = block.get("elements")
        if not isinstance(elements, list):
            return False
        if not all(_is_composer_rich_text_element(element) for element in elements):
            return False
    return True


def is_original_human_slack_text(event: dict[str, Any], files: Optional[list[FileAttachment]]) -> bool:
    return not any(
        (
            files,
            event.get("files"),
            event.get("attachments"),
            event.get("edited"),
            event.get("bot_id"),
            not is_plain_slack_composer_blocks(event.get("blocks")),
            # Not a documented Slack message field. Retained as a fail-closed
            # catch-all for any payload carrying rich text outside ``blocks``.
            event.get("rich_text"),
            event.get("forwarded"),
            event.get("is_system"),
            event.get("system"),
            event.get("type") in {"system", "system_message"},
            # Human composer messages have no subtype. Fail closed for every
            # decorated, system, or future subtype instead of maintaining an
            # incomplete denylist that silently admits new Slack event forms.
            event.get("subtype"),
        )
    )


def is_original_human_slack_attachment(
    event: dict[str, Any],
    files: Optional[list[FileAttachment]],
) -> bool:
    """Classify a direct human Slack upload without weakening text admission."""

    native_files = event.get("files")
    return (
        bool(files)
        and isinstance(native_files, list)
        and bool(native_files)
        and event.get("subtype") in {None, "file_share"}
        and is_plain_slack_composer_blocks(event.get("blocks"))
        and not any(
            (
                event.get("attachments"),
                event.get("edited"),
                event.get("bot_id"),
                event.get("rich_text"),
                event.get("forwarded"),
                event.get("is_system"),
                event.get("system"),
                event.get("type") in {"system", "system_message"},
            )
        )
    )


def slack_message_kind(
    event: dict[str, Any],
    files: Optional[list[FileAttachment]],
    *,
    shared: bool = False,
) -> MessageKind:
    if not shared and (
        is_original_human_slack_text(event, files)
        or is_original_human_slack_attachment(event, files)
    ):
        return "original"
    if any(
        (
            event.get("is_system"),
            event.get("system"),
            event.get("type") in {"system", "system_message"},
        )
    ):
        return "system"
    if event.get("edited") or event.get("subtype") == "message_changed":
        return "edited"
    if shared or event.get("forwarded"):
        return "forwarded"
    return "unknown"


def is_original_human_discord_text(message: Any, files: Optional[list[FileAttachment]]) -> bool:
    try:
        is_system = message.is_system() if callable(getattr(message, "is_system", None)) else False
    except Exception:
        return False
    flags = getattr(message, "flags", None)
    return not any(
        (
            files,
            bool(getattr(getattr(message, "author", None), "bot", False)),
            getattr(message, "edited_at", None) is not None,
            getattr(message, "attachments", None),
            getattr(message, "embeds", None),
            bool(getattr(flags, "forwarded", False)),
            getattr(message, "message_snapshots", None),
            is_system,
        )
    )


def is_original_human_discord_attachment(
    message: Any,
    files: Optional[list[FileAttachment]],
) -> bool:
    """Classify a direct human Discord upload from native message facts."""

    try:
        is_system = message.is_system() if callable(getattr(message, "is_system", None)) else False
    except Exception:
        return False
    flags = getattr(message, "flags", None)
    # The repository has no fixture proving whether ordinary uploads receive an
    # automatic embed. Keep that unverified shape closed until the Incus matrix.
    has_unverified_attachment_embeds = bool(getattr(message, "embeds", None))
    return bool(
        files
        and getattr(message, "attachments", None)
        and getattr(getattr(message, "author", None), "bot", None) is False
        and getattr(message, "edited_at", None) is None
        and not has_unverified_attachment_embeds
        and not getattr(message, "components", None)
        and not getattr(message, "stickers", None)
        and not getattr(message, "sticker_items", None)
        and getattr(message, "webhook_id", None) is None
        and not bool(getattr(flags, "forwarded", False))
        and not getattr(message, "message_snapshots", None)
        and not is_system
    )


def discord_message_kind(
    message: Any,
    files: Optional[list[FileAttachment]],
) -> MessageKind:
    if is_original_human_discord_text(
        message, files
    ) or is_original_human_discord_attachment(message, files):
        return "original"
    try:
        if callable(getattr(message, "is_system", None)) and message.is_system():
            return "system"
    except Exception:
        return "unknown"
    if getattr(message, "edited_at", None) is not None:
        return "edited"
    flags = getattr(message, "flags", None)
    if bool(getattr(flags, "forwarded", False)) or getattr(
        message, "message_snapshots", None
    ):
        return "forwarded"
    return "unknown"


def is_original_human_telegram_text(message: dict[str, Any], files: list[FileAttachment]) -> bool:
    sender = message.get("from") or {}
    return not any(
        (
            files,
            sender.get("is_bot") is True,
            message.get("edit_date"),
            message.get("forward_origin"),
            message.get("forward_from"),
            message.get("is_system"),
            message.get("system"),
            message.get("type") in {"system", "system_message"},
        )
    )


def is_original_human_telegram_attachment(
    message: dict[str, Any],
    files: list[FileAttachment],
) -> bool:
    """Classify one direct Telegram file-bearing message without album grouping."""

    sender = message.get("from") or {}
    native_shapes = tuple(
        value
        for value in (
            message.get("animation") or message.get("document"),  # same file on the Bot API
            message.get("video"),
            message.get("video_note"),
            message.get("photo"),
            message.get("voice"),
            message.get("audio"),
        )
        if value
    )
    return bool(
        files
        and len(native_shapes) == 1
        and sender.get("is_bot") is False
        and not any(
            (
                message.get("edit_date"),
                message.get("forward_origin"),
                message.get("forward_from"),
                message.get("sender_chat"),
                message.get("via_bot"),
                message.get("sticker"),
                message.get("is_system"),
                message.get("system"),
                message.get("type") in {"system", "system_message"},
            )
        )
    )


def telegram_message_kind(
    message: dict[str, Any],
    files: list[FileAttachment],
) -> MessageKind:
    if is_original_human_telegram_text(
        message, files
    ) or is_original_human_telegram_attachment(message, files):
        return "original"
    if any(
        (
            message.get("is_system"),
            message.get("system"),
            message.get("type") in {"system", "system_message"},
        )
    ):
        return "system"
    if message.get("edit_date"):
        return "edited"
    if message.get("forward_origin") or message.get("forward_from"):
        return "forwarded"
    return "unknown"


def is_original_human_feishu_text(
    event: dict[str, Any],
    files: Optional[list[FileAttachment]],
    *,
    shared_text: Optional[str],
) -> bool:
    sender = event.get("sender") or {}
    message = event.get("message") or {}
    return (
        sender.get("sender_type") != "app"
        and message.get("message_type") == "text"
        and not files
        and not shared_text
        and not any(message.get(key) for key in ("file", "image", "media", "edited", "forwarded"))
    )


def is_original_human_feishu_attachment(
    event: dict[str, Any],
    content: dict[str, Any],
    files: Optional[list[FileAttachment]],
    *,
    shared_text: Optional[str],
) -> bool:
    """Classify a direct human Feishu/Lark file or image message."""

    sender = event.get("sender") or {}
    message = event.get("message") or {}
    message_type = message.get("message_type")
    native_key = content.get("file_key") if message_type == "file" else None
    if message_type == "image":
        native_key = content.get("image_key")
    return bool(
        sender.get("sender_type") == "user"
        and message_type in {"file", "image"}
        and isinstance(native_key, str)
        and native_key.strip()
        and files
        and not shared_text
        and not any(message.get(key) for key in ("edited", "forwarded"))
    )


def feishu_message_kind(
    event: dict[str, Any],
    content: dict[str, Any],
    files: Optional[list[FileAttachment]],
    *,
    shared_text: Optional[str],
) -> MessageKind:
    if is_original_human_feishu_text(
        event, files, shared_text=shared_text
    ) or is_original_human_feishu_attachment(
        event,
        content,
        files,
        shared_text=shared_text,
    ):
        return "original"
    sender = event.get("sender") or {}
    message = event.get("message") or {}
    if sender.get("sender_type") == "app" or any(
        message.get(key) for key in ("is_system", "system")
    ):
        return "system"
    if message.get("edited"):
        return "edited"
    if shared_text or message.get("forwarded"):
        return "forwarded"
    return "unknown"


def workbench_message_kind(payload: object, quick_reply_for: object) -> str:
    """Classify a Workbench submit from host-owned request facts."""

    if not isinstance(payload, dict):
        return "unknown"
    if quick_reply_for:
        return "quick_reply"
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        return "original"
    if metadata.get("is_system") or metadata.get("system"):
        return "system"
    if metadata.get("edited"):
        return "edited"
    if any(
        metadata.get(key)
        for key in ("forwarded", "is_forwarded", "forward_origin", "forwarded_from")
    ):
        return "forwarded"
    return "original"


def is_original_human_workbench_text(payload: object, quick_reply_for: object) -> bool:
    """Classify a Workbench submit the same way the IM adapters classify events.

    Quick replies and forwarded messages are not ordinary human turns. Uploads
    remain eligible here so downstream handlers can decide from the attachments
    they can actually convert.
    """

    return workbench_message_kind(payload, quick_reply_for) == "original"


def is_original_human_wechat_text(msg: dict[str, Any], files: Optional[list[FileAttachment]]) -> bool:
    items = msg.get("item_list") or []
    return (
        bool(items)
        and all(
            isinstance(item, dict)
            and item.get("type") in (1, "TEXT", "text")
            and not item.get("ref_msg")
            for item in items
        )
        and not files
        and not any(msg.get(key) for key in ("is_system", "system", "edited", "forwarded"))
    )


def is_original_human_wechat_attachment(
    msg: dict[str, Any],
    files: Optional[list[FileAttachment]],
) -> bool:
    """Classify direct iLink media from the original item-list shape."""

    items = msg.get("item_list")
    if not isinstance(items, list) or not items or not files:
        return False
    media_fields = {
        2: "image_item",
        3: "voice_item",
        4: "file_item",
        5: "video_item",
    }
    has_direct_media = False
    for item in items:
        if not isinstance(item, dict) or item.get("ref_msg"):
            return False
        item_type = item.get("type")
        if item_type in (1, "TEXT", "text"):
            continue
        media_field = media_fields.get(item_type)
        if media_field is None:
            return False
        item_data = item.get(media_field)
        media = item_data.get("media") if isinstance(item_data, dict) else None
        query = media.get("encrypt_query_param") if isinstance(media, dict) else None
        if not isinstance(query, str) or not query.strip():
            return False
        has_direct_media = True
    return has_direct_media and not any(
        msg.get(key) for key in ("is_system", "system", "edited", "forwarded")
    )


def wechat_message_kind(
    msg: dict[str, Any],
    files: Optional[list[FileAttachment]],
) -> MessageKind:
    if is_original_human_wechat_text(
        msg, files
    ) or is_original_human_wechat_attachment(msg, files):
        return "original"
    if msg.get("is_system") or msg.get("system"):
        return "system"
    if msg.get("edited"):
        return "edited"
    items = msg.get("item_list") or []
    if msg.get("forwarded") or any(
        isinstance(item, dict) and item.get("ref_msg") for item in items
    ):
        return "forwarded"
    return "unknown"
