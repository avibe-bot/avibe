"""Small whole-utterance replies for the paired host's offline routing path."""
from datetime import datetime

from vibe.i18n import t


INTENTS = {
    "en": {
        "fallbackTime": ("what time is it", "what's the time", "what is the time"),
        "fallbackDate": ("what's the date", "what is the date", "what's today's date", "what is today's date"),
        "fallbackGreeting": ("hello", "hi", "hey"),
        "fallbackThanks": ("thank you", "thanks", "thanks a lot"),
    },
    "zh": {
        "fallbackTime": ("现在几点", "现在几点了", "现在几点钟", "现在是几点", "几点了"),
        "fallbackDate": ("今天几号", "今天是几号", "今天是什么日期"),
        "fallbackGreeting": ("你好", "您好", "嗨"),
        "fallbackThanks": ("谢谢", "谢谢你", "多谢"),
    },
}


def normalized_utterance(text: str) -> str:
    return " ".join(text.split()).rstrip("。！？.!?").strip().casefold().replace("’", "'")


def _local_now() -> datetime:
    return datetime.now().astimezone()


def direct_reply(words: str) -> str | None:
    for language, intents in INTENTS.items():
        for key, utterances in intents.items():
            if words not in utterances:
                continue
            values = {}
            if key in {"fallbackTime", "fallbackDate"}:
                try:
                    now = _local_now()
                except (OSError, OverflowError, ValueError):
                    return None
                if key == "fallbackTime":
                    values["time"] = (f"{now.hour}:{now.minute:02d}" if language == "zh" else
                                      f"{now.hour % 12 or 12}:{now.minute:02d} {'AM' if now.hour < 12 else 'PM'}")
                else:
                    month = t("device.fallbackMonths", language).split("|")[now.month - 1]
                    values.update(year=now.year, month=month, day=now.day)
            return t("device." + key, language, **values)
    return None
