"""Use the host's matcher, with a local copy for older compatible hosts."""

try:
    from core.device_farewell import is_farewell
except ModuleNotFoundError as error:
    if error.name not in {"core", "core.device_farewell"}:
        raise

    import unicodedata

    def is_farewell(text: str) -> bool:
        words = "".join(
            ch for ch in text.lower()
            if ch not in "~～" and not ch.isspace() and not unicodedata.category(ch).startswith("P")
        )
        return words in {
            "先不聊了", "拜拜", "白白", "再见", "没事了", "没啥了", "没什么了", "不用了",
            "先这样", "先这样吧", "退下", "退下吧", "bye", "byebye", "goodbye", "nevermind",
        }


__all__ = ["is_farewell"]
