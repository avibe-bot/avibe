"""A file an answer named and a chat app did not take: the person reads its name, once, and nothing where it lies."""

import asyncio
import logging

import pytest

from core.message_dispatcher import ConsolidatedMessageDispatcher
from core.reply_enhancer import FileLink
from modules.im import MessageContext
from modules.im.base import SendRejected
from modules.im.one_try import ONE_TRY, Once, OneTry
from tests.test_message_dispatcher_file_uploads import _StubController


class App:
    def __init__(self, fails=(), result="F1", says=None):
        self.fails, self.result, self.says, self.there = dict(fails), result, says, []

    async def upload_file_from_path(self, context, file_path, title=None):
        for name, error in self.fails.items():
            if name in file_path:
                raise error
        self.there.append(("file", title))
        return self.result

    upload_image_from_path = upload_video_from_path = upload_file_from_path

    async def send_message(self, context, text, parse_mode=None, reply_to=None):
        if self.says:
            raise self.says
        self.there.append((context.thread_id, text))
        return "m1"


def _send(app, *links, platform="slack", language="zh"):
    dispatcher = ConsolidatedMessageDispatcher(_StubController(platform=platform, language=language))
    context = MessageContext(user_id="U", channel_id="C", thread_id="T", platform=platform)
    asyncio.run(dispatcher._upload_file_links(app, context, [FileLink(label=label, path=str(path)) for label, path in links]))


@pytest.fixture
def files(tmp_path):
    made = {}
    for name in ("报告.pdf", "图.png", "gut.txt"):
        made[name] = tmp_path / name
        made[name].write_text("x")
    return made


@pytest.mark.parametrize("platform", ["slack", "discord", "telegram", "lark"])
@pytest.mark.parametrize(
    ("language", "line"), [("zh", "文件没发出来：报告.pdf、图.png"), ("en", "File not sent: 报告.pdf, 图.png")]
)
def test_all_that_failed_stand_in_one_line_behind_what_arrived(files, platform, language, line):
    app = App({"报告": SendRejected("too large"), "图": TimeoutError()})
    _send(app, *((name, files[name]) for name in ("报告.pdf", "gut.txt", "图.png")), platform=platform, language=language)
    assert app.there == [("file", "gut.txt"), ("T", line)]


def test_a_file_that_does_not_exist_is_named_without_its_folder(tmp_path):
    app = App()
    gone = tmp_path / "geheim" / "plan.pdf"
    names = (str(gone), f"FILE://{gone}", "", "geheim/plan.pdf", r"..\geheim\plan", "Plan (~/geheim/plan.pdf)")
    _send(app, *((name, gone) for name in names))
    assert app.there == [("T", "文件没发出来：plan.pdf")]
    app.there.clear()
    _send(app, ("", f"{tmp_path}/ordner/"), ("", "/"))
    assert app.there == [("T", "文件没发出来：ordner、/")]


def test_a_picture_with_words_for_a_name_gets_its_ending_and_a_long_name_keeps_it(files, tmp_path):
    app = App({"图": SendRejected("too large")})
    _send(app, ("页面截图", files["图.png"]), ("x" * 300, tmp_path / "weg.pdf"))
    ((_, line),) = app.there
    assert line.startswith("文件没发出来：页面截图.png、xxx") and line.endswith("xxx.pdf") and len(line) < 150


def test_very_many_names_fit_into_what_an_app_takes(tmp_path):
    app = App()
    links = [(f"{number:03}_{'x_' * 60}.pdf", tmp_path / f"{number}.pdf") for number in range(30)]
    _send(app, *links, platform="discord")
    lines = [line for _, line in app.there]
    assert len(lines) > 1 and all(len(line) < 2000 and line.startswith("文件没发出来：") for line in lines)
    assert [sum(f"{number:03}\\_x" in line for line in lines) for number in range(30)] == [1] * 30


def test_nothing_is_said_when_the_app_only_named_no_id(files):
    app = App(result="")
    _send(app, ("报告.pdf", files["报告.pdf"]))
    assert app.there == [("file", "报告.pdf")]


def test_whoever_speaks_by_command_hears_it_and_the_room_does_not(files):
    app, word = App({"报告": SendRejected("too large")}), OneTry()
    token = ONE_TRY.set(word)
    try:
        _send(app, ("报告.pdf", files["报告.pdf"]))
    finally:
        ONE_TRY.reset(token)
    assert app.there == [] and word.files_lost() == {"lost_files": ["报告.pdf (too large)"]}


@pytest.mark.parametrize("says", [None, TimeoutError()])
@pytest.mark.parametrize("platform", ["slack", "wechat"])
def test_what_became_of_the_line_is_not_what_became_of_the_word(files, platform, says):
    """An answer Avibe carries over, whose text the app has refused: it is not there, and the next file still has its try."""
    app, word = App({"报告": SendRejected("too large")}, says=says), OneTry(heard=False, refused="no_text")
    token = ONE_TRY.set(word)
    try:
        _send(Once(app, word), *((name, files[name]) for name in ("报告.pdf", "gut.txt")), platform=platform)
    finally:
        ONE_TRY.reset(token)
    assert ("file", "gut.txt") in app.there and len(app.there) == (1 if says else 2)
    assert (word.sent, word.silent, word.stopped) == (["F1"], False, None)


def test_a_file_the_app_took_without_an_id_is_not_called_lost_but_those_behind_it_are(files):
    """Of such an answer nothing more is sent, since nobody knows what is there."""
    app, word = App(result=""), OneTry(heard=False)
    token = ONE_TRY.set(word)
    try:
        _send(Once(app, word), *((name, files[name]) for name in ("报告.pdf", "gut.txt")))
    finally:
        ONE_TRY.reset(token)
    assert app.there == [("file", "报告.pdf"), ("T", "文件没发出来：gut.txt")]


def test_avibes_own_page_gets_no_line(tmp_path):
    app = App()
    _send(app, ("weg.pdf", tmp_path / "weg.pdf"), platform="avibe")
    assert app.there == []


def test_wechat_keeps_its_own_words_and_says_what_it_kept_silent_about(files, tmp_path):
    app = App({"报告": SendRejected("too large")})
    _send(app, ("报告.pdf", files["报告.pdf"]), ("weg.pdf", tmp_path / "weg.pdf"), platform="wechat")
    assert len(app.there) == 2
    assert "没能作为微信文件直接发送" in app.there[0][1] and app.there[1] == ("T", "文件没发出来：weg.pdf")


def test_a_line_that_cannot_be_sent_breaks_nothing(files, caplog):
    app = App({"报告": SendRejected("too large")}, says=RuntimeError("channel gone"))
    with caplog.at_level(logging.WARNING):
        _send(app, ("报告.pdf", files["报告.pdf"]))
    assert "Failed to say that 1 file(s) were not sent" in caplog.text


def test_a_name_is_no_markdown_and_calls_nobody(tmp_path):
    from config.v2_config import SlackConfig
    from modules.im.slack import SlackBot

    app = App()
    _send(app, ("a_b_c *x* <!channel>.pdf", tmp_path / "weg.pdf"))
    shown = SlackBot(SlackConfig(bot_token="xoxb-t"))._convert_markdown_to_slack_mrkdwn(app.there[0][1])
    shown = shown.replace("\u034f", "")  # What the adapter puts in so that Slack styles nothing.
    assert shown == "文件没发出来：a_b_c *x* &lt;!channel&gt;.pdf"


def test_a_name_calls_nobody_in_discord_or_telegram(tmp_path):
    app = App()
    _send(app, ("<@123456789> @alice.pdf", tmp_path / "weg.pdf"), platform="discord")
    ((_, line),) = app.there
    assert "<@123" not in line and "@alice" not in line and line.replace("\u200b", "").endswith(r"\<@123456789\> @alice.pdf")


@pytest.mark.parametrize("answer", [{"ok": True, "file": None, "files": []}, {"ok": True}])
def test_a_slack_answer_without_an_id_is_no_failure(files, answer):
    from config.v2_config import SlackConfig
    from modules.im.slack import SlackBot

    bot, said = SlackBot(SlackConfig(bot_token="xoxb-t")), []

    async def upload(**_kwargs):
        return answer

    async def send_message(context, text, parse_mode=None, reply_to=None):
        said.append(text)

    bot._ensure_clients = lambda: None
    bot.web_client, bot.send_message = type("Web", (), {"files_upload_v2": staticmethod(upload)})(), send_message
    _send(bot, ("报告.pdf", files["报告.pdf"]))
    assert said == []


def test_a_file_too_large_for_the_real_slack_adapter_is_said(tmp_path):
    from config.v2_config import SlackConfig
    from modules.im import slack

    big = tmp_path / "film.mov.zip"
    with big.open("wb") as handle:
        handle.truncate(slack._MAX_UPLOAD_BYTES + 1)  # Sparse: it takes no room.
    bot = slack.SlackBot(SlackConfig(bot_token="xoxb-t"))
    said = []

    async def send_message(context, text, parse_mode=None, reply_to=None):
        said.append(text)
        return "1.1"

    bot.send_message = send_message
    _send(bot, ("film.mov.zip", big))
    assert said == ["文件没发出来：film.mov.zip"]
