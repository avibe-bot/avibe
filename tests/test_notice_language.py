"""Config loading normally normalizes the fallback before notice selection."""

import pytest

from vibe.i18n import notice_language


@pytest.mark.parametrize(("requested", "configured"), [("", "unknown"), (None, ""), ("fr", "zh-CN")])
def test_notice_language_defaults_to_english_even_with_unnormalized_config(requested, configured):
    assert notice_language(requested, configured) == "en"
