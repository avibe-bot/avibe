"""Check catalog provenance everywhere and execute native predicates on Darwin."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / "ios/AvibeRealGateUITests/ReviewRehearsalUITests.swift"
CHECK = ROOT / "ios/scripts/check_rehearsal_instance_copy.py"
CATALOGS = ROOT / "ui/src/i18n"


def test_instance_copy_matches_the_same_catalog_keys(tmp_path):
    python = "/usr/bin/python3" if sys.platform == "darwin" else sys.executable
    argv = [python, "-I", str(CHECK)]
    good = subprocess.run([*argv, str(DRIVER), str(CATALOGS)], capture_output=True, check=False, timeout=8)
    assert (good.returncode, good.stdout, good.stderr) == (0, b"", b"")
    # Change the real catalog independently. A stale Swift label must not validate.
    (tmp_path / "en.json").write_bytes((CATALOGS / "en.json").read_bytes())
    zh = (CATALOGS / "zh.json").read_text(encoding="utf-8")
    assert '"inbox": "收件箱"' in zh
    (tmp_path / "zh.json").write_text(zh.replace('"inbox": "收件箱"', '"inbox": "private-catalog-text"'), encoding="utf-8")
    stale = subprocess.run([*argv, str(DRIVER), str(tmp_path)], capture_output=True, check=False, timeout=8)
    assert (stale.returncode, stale.stdout, stale.stderr) == (
        1, b"", b"The reviewer test's instance copy does not match both UI catalogs.\n",
    )


@pytest.mark.skipif(sys.platform != "darwin", reason="Native NSPredicate format parsing requires Darwin Foundation")
def test_rehearsal_predicates_on_english_and_chinese_accessibility_fixtures(tmp_path):
    swift = shutil.which("swift")
    if not swift:
        pytest.skip("Swift is not available")
    source = DRIVER.read_text(encoding="utf-8")
    _, block = source.split("// BEGIN REHEARSAL INSTANCE PREDICATES\n")
    block, _ = block.split("// END REHEARSAL INSTANCE PREDICATES\n")
    script = tmp_path / "predicates.swift"
    script.write_text("import Foundation\n" + block + r'''
typealias P = RehearsalInstancePredicates
func check(_ predicate: NSPredicate, _ label: String, _ accepted: Bool = true, hint: String = "") {
    precondition(predicate.evaluate(with: ["label": label, "placeholderValue": hint]) == accepted,
                 "Predicate did not classify the synthetic fixture: \(label) \(hint)")
}
for label in ["Inbox", "收件箱"] {
    for text in [label, "4 \(label)", "\(label) 4", "99+\t\(label)", "\(label)\u{00A0}99+"] {
        check(P.inboxTabLabel, text)
    }
    for text in ["4\(label)", "Other \(label)", "99+ \(label) old", "99+ \(label) 4"] {
        check(P.inboxTabLabel, text, false)
    }
}
for (predicate, english, chinese) in [
    (P.workbenchNavLabel, "Workbench", "工作台"),
    (P.newSessionCenterLabel, "New", "新建"),
    (P.newSessionTitleLabel, "New session", "新建会话"),
    (P.newSessionLoadErrorLabel, "Couldn't load projects — close and reopen to retry.", "项目加载失败，关掉重开可重试。"),
    (P.noProjectForChatLabel, "No projects yet — add one before starting a chat", "还没有项目 — 先添加一个，再开始对话"),
    (P.sendButtonLabel, "Send", "发送"),
    (P.chatBackLabel, "Back", "返回"),
    (P.voiceConsentTitleLabel, "Turn on voice input?", "开启语音输入？"),
    (P.accountAvatarLabel, "Account (sample@example.test)", "账号（sample@example.test）"),
    (P.switchInstanceLabel, "Example, current instance. Switch instance", "Example，当前实例。切换实例"),
] {
    check(predicate, english)
    check(predicate, chinese)
    check(predicate, "Unrelated fixture", false)
}
check(P.newSessionCenterLabel, "新项目", false)
check(P.accountAvatarLabel, "账号（）", false)
check(P.accountAvatarLabel, "Account ()", false)
for (predicate, english, chinese) in [
    (P.newSessionComposer, "Describe what you want the agent to do…", "描述你想让 agent 做什么…"),
    (P.chatComposer, "Type a message…", "输入消息…"),
    (P.chatComposer, "Message Example, or hold to talk", "给Example发消息，或按住说话"),
    (P.homeComposer, "Tell the agent what you want, or hold to talk", "和 Agent 聊点什么，或按住说话"),
] {
    check(predicate, english)
    check(predicate, "", hint: chinese)
    check(predicate, "Unrelated fixture", false)
}
check(P.chatComposer, "Message , or hold to talk", false)
check(P.chatComposer, "给发消息，或按住说话", false)
// A project button centered just above the bar used to pass the extra 24-point band.
precondition(!P.isWithinTabVerticalBounds(candidateMidY: 720, inboxMinY: 732, inboxMaxY: 792))
precondition(P.isWithinTabVerticalBounds(candidateMidY: 764, inboxMinY: 732, inboxMaxY: 792))
precondition(!P.isWithinTabVerticalBounds(candidateMidY: 805, inboxMinY: 732, inboxMaxY: 792))
precondition(!P.isWithinTabVerticalBounds(candidateMidY: .nan, inboxMinY: 732, inboxMaxY: 792))
for x in [195.0, 243.75] {
    precondition(P.isCenterTabHorizontalPosition(candidateMidX: x, inboxMidX: 45, barMinX: 0, barWidth: 390))
}
for x in [45.0, 80.0, 330.0] {
    precondition(!P.isCenterTabHorizontalPosition(candidateMidX: x, inboxMidX: 45, barMinX: 0, barWidth: 390))
}
print("instance-predicates=ok")
''', encoding="utf-8")
    result = subprocess.run([swift, str(script)], capture_output=True, check=False, timeout=35,
                            env={"PATH": os.defpath, "HOME": str(tmp_path), "TMPDIR": str(tmp_path)})
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    assert result.stdout == b"instance-predicates=ok\n"
