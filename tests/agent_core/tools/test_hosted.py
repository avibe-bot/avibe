"""Standalone image error hints and historical image records."""

from core.agent_core.tools.hosted import image_model_names


def test_image_model_names_bounds_dedupes_and_filters_unsafe_ids():
    """Exported ``image_model_names`` returns comma-space IDs (max 8, strict <65 chars) with no injected text."""

    assert image_model_names(["gpt-image-2", "gemini-2.5-flash-image", "gpt-image-2"]) == (
        "gpt-image-2, gemini-2.5-flash-image"
    )
    assert image_model_names(["x" * 64]) == "x" * 64
    assert image_model_names(["x" * 65, "bad id", "a\nb", "<script>", "ok\u202e"]) == ""

    many = [f"relay/img-{i:02d}" for i in range(1, 13)]
    assert image_model_names(["bad\nid", *many, "relay/img-01"]) == (
        "relay/img-01, relay/img-02, relay/img-03, relay/img-04, "
        "relay/img-05, relay/img-06, relay/img-07, relay/img-08 (+4 more)"
    )


def test_image_record_text_gives_file_uri_and_no_auto_send_claim(tmp_path):
    """Model-facing image_generate result tells the model the saved path and exact file:// URI without claiming auto-display."""
    from core.agent_core.ai.hosted import record_text
    from core.agent_core.messages import HostedImage, HostedRecord
    from core.agent_core.tools.read import MAX_INLINE_IMAGE_BYTES

    saved = tmp_path / "cover art.png"
    record = HostedRecord(
        status="completed",
        images=(
            HostedImage(path=str(saved), mime="image/png", width=1024, height=1024, bytes=128),
            HostedImage(path=str(tmp_path / "huge.png"), mime="image/png", bytes=MAX_INLINE_IMAGE_BYTES + 1),
            HostedImage(path="relative/only.png", mime="image/png"),
        ),
    )
    rendered = record_text("image_generate", record, query="a cover")

    assert f"Image saved: {saved} (1024×1024, image/png, 128B)" in rendered
    assert f"Not sent automatically; to show it, include ![caption]({saved.as_uri()}) in your reply." in rendered
    assert "inline image limit, so read cannot show it." in rendered
    assert "The user sees" not in rendered
    assert "Image saved: relative/only.png (image/png)" in rendered
