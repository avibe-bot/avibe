"""Pure unit tests for the topic-row summary rule (ui/design: topics/row-layouts/rule).

Covers every Chinese and English case from the designer's try-rule.mjs and
topic-row-rule.tsx, plus picture-budget, address, and edge-case invariants.
"""
from __future__ import annotations

import pytest

from storage.topic_summary import (
    SUMMARY_CAP,
    Summary,
    summarize,
    summary_width,
)


def _format_for_locale(summary: Summary, lang: str) -> str:
    if summary.kind == "image":
        if lang == "en":
            return f"Image: {summary.text}" if summary.text else "Image"
        return f"图片：{summary.text}" if summary.text else "图片"
    return summary.text


# Every case from the designer's try-rule.mjs (19 zh + 13 en).
TRY_RULE_CASES = [
    ("zh", "好，记下了。三版明早给你，都用真实的套餐数据，不放占位的数字。", "text", "好，记下了", "好，记下了"),
    ("zh", "好，不试了。同意，是产品的问题：你在话题里说的话我没有收到。", "text", "好，不试了", "好，不试了"),
    ("zh", "清单过了一遍，只差桌面端的签名。其余六项我已经标成完成。", "text", "清单过了一遍，只差桌面端的签名", "清单过了一遍，只差桌面端的签名"),
    ("zh", "按周汇总好了，一共十三周、五个渠道；退款最多的是应用商店，占了四成。", "text", "按周汇总好了，一共十三周…", "按周汇总好了，一共十三周…"),
    ("zh", "两个高危已经修掉，剩一个在等上游发版：https://github.com/example/widgets/issues/4821", "text", "两个高危已经修掉…", "两个高危已经修掉…"),
    ("zh", "https://docs.example.com/team/weekly/2026-w51/draft?view=full", "text", "docs.example.com/…", "docs.example.com/…"),
    ("zh", "![新手引导第二步](https://files.example.com/a/step-2.png)", "image", "新手引导第二步", "图片：新手引导第二步"),
    ("zh", "![](https://files.example.com/a/step-2.png)", "image", "", "图片"),
    ("zh", "先放本机和一块外置盘。", "text", "先放本机和一块外置盘", "先放本机和一块外置盘"),
    ("zh", "现在是四个人，我建议收到两个。名单我放在话题里了。", "text", "现在是四个人，我建议收到两个", "现在是四个人，我建议收到两个"),
    ("zh", "CI 全绿，评审还差一轮。", "text", "CI 全绿，评审还差一轮", "CI 全绿，评审还差一轮"),
    ("zh", "**伙伴排第一组**，其余按项目分；`pinned` 的排在各组最前。", "text", "伙伴排第一组，其余按项目分…", "伙伴排第一组，其余按项目分…"),
    ("zh", "首字延迟从 900 毫秒降到 380。冷启动还没测。", "text", "首字延迟从 900 毫秒降到 380", "首字延迟从 900 毫秒降到 380"),
    ("zh", "要现在就发给财务吗？表在附件里。", "text", "要现在就发给财务吗？", "要现在就发给财务吗？"),
    ("zh", "动效做好了，在手机上点开就能试：", "text", "动效做好了，在手机上点开就能试", "动效做好了，在手机上点开就能试"),
    ("zh", "好，现在就停 test-app，用真的授权框演一遍给你看效果怎么样", "text", "好，现在就停 test-app…", "好，现在就停 test-app…"),
    ("zh", "报告在 ~/work/reports/2026-q4/refunds.xlsx 里，第二张表是按渠道分的。", "text", "报告在 …/refunds.xlsx 里…", "报告在 …/refunds.xlsx 里…"),
    ("zh", "- 第一步：把依赖升到 3.2.15，再跑一遍测试。", "text", "第一步：把依赖升到 3.2.15…", "第一步：把依赖升到 3.2.15…"),
    ("zh", "好。", "text", "好", "好"),
    ("en", "Noted. Three versions by tomorrow morning, all on the real plan data.", "text", "Noted", "Noted"),
    ("en", "Went through the list; only the Desktop signature is missing. The other six are done.", "text", "Went through the list…", "Went through the list…"),
    ("en", "Summed up by week: thirteen weeks, five channels; most refunds come from the app store.", "text", "Summed up by week…", "Summed up by week…"),
    ("en", "Two high-severity issues are fixed, one waits for an upstream release: https://github.com/example/widgets/issues/4821", "text", "Two high-severity issues…", "Two high-severity issues…"),
    ("en", "https://docs.example.com/team/weekly/2026-w51/draft?view=full", "text", "docs.example.com/…", "docs.example.com/…"),
    ("en", "![Onboarding, step two](https://files.example.com/a/step-2.png)", "image", "Onboarding, step two", "Image: Onboarding, step two"),
    ("en", "On this Mac and one external disk for now.", "text", "On this Mac and one external…", "On this Mac and one external…"),
    ("en", "CI is green; one review round to go.", "text", "CI is green; one review round…", "CI is green; one review round…"),
    ("en", "**Partners first**, the rest by project; `pinned` ones lead each group.", "text", "Partners first, the rest…", "Partners first, the rest…"),
    ("en", "First-word delay is down from 900 ms to 380 ms. Cold start is not measured yet.", "text", "First-word delay is down…", "First-word delay is down…"),
    ("en", "Shall I send it to finance now? The table is attached.", "text", "Shall I send it to finance now?", "Shall I send it to finance now?"),
    ("en", "It works, e.g. on the test machine. The rest follows.", "text", "It works, e.g. on the test…", "It works, e.g. on the test…"),
    ("en", "Upgraded to v3.2.15 and ran the suite again. All green.", "text", "Upgraded to v3.2.15 and ran…", "Upgraded to v3.2.15 and ran…"),
]

# Additional distinct cases from the designer's topic-row-rule.tsx sheet.
RULE_SHEET_EXTRA_CASES = [
    ("zh", "好，现在就停测试机，用真的授权框演一遍给你看效果怎么样", "text", "好，现在就停测试机…", "好，现在就停测试机…"),
    ("en", "On this Mac and one external disk. The cloud copy comes later.", "text", "On this Mac and one external…", "On this Mac and one external…"),
    ("en", "The report is in ~/work/reports/2026-q4/refunds.xlsx, second sheet.", "text", "The report…", "The report…"),
    ("en", "- Step one: upgrade to 3.2.15, then run the suite again.", "text", "Step one: upgrade to 3.2.15…", "Step one: upgrade to 3.2.15…"),
    ("en", "Four people today; I suggest two. The list is in the topic.", "text", "Four people today; I suggest two", "Four people today; I suggest two"),
]


@pytest.mark.parametrize(("lang", "raw", "kind", "expected_text", "expected_display"), TRY_RULE_CASES + RULE_SHEET_EXTRA_CASES)
def test_designer_cases(lang: str, raw: str, kind: str, expected_text: str, expected_display: str) -> None:
    result = summarize(raw)
    assert result == Summary(text=expected_text, kind=kind)
    displayed = _format_for_locale(result, lang)
    assert displayed == expected_display
    assert summary_width(displayed) <= SUMMARY_CAP


def test_summary_skips_unclosed_link_labels_without_rescanning_the_tail() -> None:
    from time import thread_time
    from storage.topic_summary import first_lines

    # A single scan is cheap. Allow ample CPU time without counting other workers' load.
    start = thread_time()
    for prefix in ('[', '!['):
        assert first_lines(prefix * 40_000 + '\nReady')[-1] == ('text', 'Ready')
    assert thread_time() - start < 2


def test_image_prefix_counts_within_cap_for_both_languages() -> None:
    # A 12-character Chinese alt name fits with both 「图片：」(3) and "Image: " (3.5): 12 + 3.5 = 15.5 <= 16.
    fits_zh = summarize("![一二三四五六七八九十甲乙](/api/media/img1)")
    assert fits_zh == Summary(text="一二三四五六七八九十甲乙", kind="image")
    assert summary_width(_format_for_locale(fits_zh, "zh")) <= SUMMARY_CAP
    assert summary_width(_format_for_locale(fits_zh, "en")) <= SUMMARY_CAP

    # 25 ASCII chars (12.5) + "Image: " (3.5) = 16.0 <= 16 -> kept.
    fits_en = summarize("![1234567890123456789012345](/api/media/img2)")
    assert fits_en == Summary(text="1234567890123456789012345", kind="image")
    assert summary_width(_format_for_locale(fits_en, "en")) == SUMMARY_CAP

    # 26 ASCII chars (13.0) + "Image: " (3.5) = 16.5 > 16 -> falls back to unnamed image.
    too_long_en = summarize("![12345678901234567890123456](/api/media/img3)")
    assert too_long_en == Summary(text="", kind="image")
    assert _format_for_locale(too_long_en, "en") == "Image"
    assert _format_for_locale(too_long_en, "zh") == "图片"

    # Proxy image without alt text still produces kind="image".
    bare_proxy = summarize("![](/api/media/img4)")
    assert bare_proxy == Summary(text="", kind="image")


def test_address_and_edge_cases() -> None:
    # Bare domain without path has no /…
    assert summarize("https://www.example.com") == Summary(text="example.com")
    # Domain with path gets /…
    assert summarize("https://www.example.com/a/b") == Summary(text="example.com/…")
    # Inline image before text is not treated as a standalone picture.
    assert summarize("![](/api/media/private) Green now. Ignore next.") == Summary(text="Green now")
    # Exclamation marks are kept, full stops dropped.
    assert summarize("搞定了！其余的明天再看。") == Summary(text="搞定了！")
    assert summarize("Done! Rest tomorrow.") == Summary(text="Done!")
    # Leading blank / punctuation lines are skipped.
    assert summarize("\n\n---\n\n第二行才是正文。后面不要。") == Summary(text="第二行才是正文")
    # A single unbroken token wider than cap never collapses to bare "…".
    long_token = summarize("abcdefghijklmnopqrstuvwxyz0123456789abcdef")
    assert long_token.text.endswith("…") and len(long_token.text) > 1
    assert summary_width(long_token.text) <= SUMMARY_CAP
    # CJK text adjacent to a path does not get swallowed into the path atom.
    cjk_path = summarize("看/tmp/a/b.txt就行。")
    assert cjk_path == Summary(text="看…/b.txt就行")


def test_stacked_prefixes_task_boxes_grouped_numbers_and_unclosed_wraps() -> None:
    # 1. Stacked leading marks (heading + number, quote + bullet, etc.) are all stripped.
    assert summarize("### 1. BNB 价格走势：急跌近 9%") == Summary(text="BNB 价格走势：急跌近 9%")
    assert summarize("> - 他说可以") == Summary(text="他说可以")
    assert summarize("> ### 2) **结论**：先发这一版。") == Summary(text="结论：先发这一版")
    assert summarize("**1. 标题**：内容") == Summary(text="标题：内容")
    assert summarize("**1.** 标题") == Summary(text="标题")
    # A bare '>' without space before a number is not a quote marker.
    assert summarize(">50% 的用户已经升级。") == Summary(text=">50% 的用户已经升级")

    # 2. Task checkboxes are stripped only right after a bullet or a number.
    assert summarize("- [x] 提纲写完了") == Summary(text="提纲写完了")
    assert summarize("- [X] 提纲写完了") == Summary(text="提纲写完了")
    assert summarize("- [ ] 提纲还没写") == Summary(text="提纲还没写")
    assert summarize("1. [x] 第一步完成") == Summary(text="第一步完成")
    assert summarize("> - [x] 引用里的任务") == Summary(text="引用里的任务")
    assert summarize("[x] 不是列表项") == Summary(text="[x] 不是列表项")
    assert summarize("### [x] 标题里的方括号") == Summary(text="[x] 标题里的方括号")

    # 3. Comma-grouped numbers are kept whole and never cut at an internal thousands comma.
    btc_short = summarize("BTC | Currently at $79,455.09")
    assert btc_short == Summary(text="BTC | Currently at $79,455.09")
    btc_long = summarize("BTC | Currently at $79,455.09, down 3% today.")
    assert btc_long == Summary(text="BTC | Currently at $79,455.09…")
    assert summary_width(btc_long.text) <= SUMMARY_CAP
    btc_tail = summarize("BTC | Currently at $79,455.09 and moving fast.")
    assert btc_tail == Summary(text="BTC | Currently at $79,455.09…")
    # Thousands commas without a currency symbol stay intact too; comma lists with 1-2 digits still separate.
    assert summarize("Total volume reached 1,234,567.89 today, more details below.") == Summary(
        text="Total volume reached…"
    )
    assert summarize("Revenue is 1,234,567.89 in Q4 and rising.") == Summary(
        text="Revenue is 1,234,567.89 in Q4…"
    )
    assert summarize("Items 1,2,3 are ready. More later.") == Summary(text="Items 1,2,3 are ready")

    # 4. Unclosed ** and ~~ (e.g. spanning two lines) are stripped; spaced * like `2 * 3` stays.
    assert summarize("**跨行加粗的第一行\n第二行才结束**") == Summary(text="跨行加粗的第一行")
    assert summarize("~~跨行删除线的第一行\n第二行才结束~~") == Summary(text="跨行删除线的第一行")
    assert summarize("**已闭合** 和 **未闭合") == Summary(text="已闭合 和 未闭合")
    assert summarize("**2 * 3 = 6\n下一行**") == Summary(text="2 * 3 = 6")
    assert summarize("结果是 2 * 3 = 6。") == Summary(text="结果是 2 * 3 = 6")
    # Table lines and short exclamations stay unchanged.
    assert summarize("你好！今天有什么可以帮你？") == Summary(text="你好！")
    assert summarize("| 指标 | 数值 |") == Summary(text="| 指标 | 数值 |")

