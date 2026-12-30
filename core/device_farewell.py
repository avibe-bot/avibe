"""Whole-utterance farewells shared by the voice host and listener."""

import unicodedata


def _whole_utterance(text: str) -> str:
    return "".join(
        ch for ch in text.lower()
        if ch not in "~～" and not ch.isspace() and not unicodedata.category(ch).startswith("P")
    )


def is_farewell(text: str) -> bool:
    return _whole_utterance(text) in {
        "先不聊了", "拜拜", "白白", "再见",
        "先这样", "先这样吧", "退下", "退下吧", "bye", "byebye", "goodbye",
    }


def is_quiet_handoff(text: str) -> bool:
    return _whole_utterance(text) in {"不用了", "没事了", "没啥了", "没什么了", "nevermind"}
