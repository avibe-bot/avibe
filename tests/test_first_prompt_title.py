"""The first words that stand for a title until somebody gives one, cut at the same place in chats and topics."""
import pytest

from core.first_prompt import first_prompt_title
from modules.agents.native_sessions.base import derive_first_prompt_title


@pytest.mark.parametrize(("text", "title"), [
    ('/check @bot **"literal"**', '/check @bot **"literal"**'),
    ("a" * 400, "a" * 40), ("你好" * 25, "你好" * 20), ("word " * 7 + "longer", " ".join(["word"] * 7)),
    ("b" * 35 + " test more", "b" * 35 + " test"), ("a" * 38 + "  more", "a" * 38),
    ("x " + "a" * 37 + " more", "x " + "a" * 37),
    ("用 Codex " + "好" * 50, "用 Codex " + "好" * 32), ("a" * 20 + " " + "b" * 30, "a" * 20),
    ("你好 帮我把昨天下午和产品团队开会的会议纪要整理成一份待办清单，标明负责人和期限。",
     "你好 帮我把昨天下午和产品团队开会的会议纪要整理成一份待办清单，标明负责人和期限"),
    ("看一下 README 里面关于安装步骤的说明是不是还对，如果不对就按最新版的文档改一下。",
     "看一下 README 里面关于安装步骤的说明是不是还对，如果不对就按最新版的文档"),
    ("帮我修一下 https://example.org/docs/reference/start-here 里的链接",
     "帮我修一下 https://example.org/docs/reference"),
    ("好" * 39 + "🙂啊", "好" * 39 + "🙂"),
    ("好" * 39 + "👍🏽", "好" * 39),
    ("好" * 38 + "👩‍💻", "好" * 38),
    ("好" * 39 + "🇫🇷", "好" * 39),
])
def test_first_message_title_boundary_for_chats_and_topics(text, title):
    assert first_prompt_title(text) == title
    derived = derive_first_prompt_title(text)
    assert derived is not None and derived.title == title


@pytest.mark.parametrize("text, words", [
    ("好，以后你给我的消息放表情，你会收到通知", "好，以后你给我的消息放表情，你…"),
    ("首字延迟从 900 毫秒降到 380，冷启动还没测。", "首字延迟从 900 毫秒降到 380，…"),
    ("The build is green, and the page too, on both machines.", "The build is green, and the…"),
    ("Größe der Schaltfläche geändert und geprüft", "Größe der Schaltfläche…"),
    ("Shall I send it now?", "Shall I send it now?"),
    ("一二三四五六七八九十一二三四👨‍👩‍👧五", "一二三四五六七八九十一二三四…"),
    ("一二三四五六七八九十一二三四🇨🇳五", "一二三四五六七八九十一二三四🇨🇳…"),
    ("看 https://avibe.bot/a/very/long/address/that/goes/on", "看 https://avibe.bot/a/very/lo…"),
    ("\n\n  二行\n再来", "二行…"),
    ('[x] "q" \\', "(x) 'q' /"),
    ("a\u200b\u202eb", "ab"),
    ("", ""), (None, ""),
    ("\u200c\u200d", ""), ("\u200d\nThen words", "Then words"), ("\u0301\u0301", ""),
    ("\u200b" * 500 + "Late", "Late"), ("Words\n\u200d\n", "Words"),
])
def test_a_message_is_recalled_by_its_first_words(text, words):
    from core.first_prompt import first_words

    assert first_words(text) == words


@pytest.mark.parametrize("hidden", ["\u200d", "\u200c", "\u0301"])
def test_what_has_no_width_does_not_pass_without_end(hidden):
    from core.first_prompt import FIRST_WORDS_WIDTH, first_words

    assert len(first_words("a" + hidden * 50_000 + "b")) <= 4 * FIRST_WORDS_WIDTH + 1


def test_only_the_beginning_of_a_long_message_is_looked_at(monkeypatch):
    from core import first_prompt

    looked = []
    monkeypatch.setattr(first_prompt, "category", lambda c, of=first_prompt.category: looked.append(c) or of(c))
    assert first_prompt.first_words("A log\n" + "one more line of it\n" * 20_000) == "A log…"
    assert first_prompt.first_words("x" * 500_000) == "x" * 30 + "…"
    assert len(looked) < 5_000
