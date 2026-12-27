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
