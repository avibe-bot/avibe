"""Regression tests for Show Page icon-version caching and batch payload listing."""

from __future__ import annotations

import os
import time
from types import SimpleNamespace

import pytest

from core import show_pages
from core.show_pages import (
    ShowPage,
    ShowPageStore,
    _ICON_VERSION_CACHE,
    ensure_show_page_dir,
    show_page_icon_version,
    show_page_payload,
    show_page_payloads,
    write_show_page_icon,
)
from storage import resource_access_service
from tests.test_show_pages_admin_api import _seed_session, _set_visibility
from tests.ui_server_test_helpers import _save_config
from vibe import api

_WAIT_PAST_RACY_WINDOW_S = 0.06


def _sample_page(
    session_id: str,
    *,
    access_mode: str = "private",
    share_id: str | None = "share_abc123",
    offline_at: str | None = None,
) -> ShowPage:
    return ShowPage(
        session_id=session_id,
        access_mode=access_mode,
        access_revision=1,
        share_id=share_id,
        offline_at=offline_at,
        created_at="2026-12-01T00:00:00+00:00",
        updated_at="2026-12-12T00:00:00+00:00",
    )


def _sleep_past_racy_window() -> None:
    time.sleep(_WAIT_PAST_RACY_WINDOW_S)


def test_icon_version_cache_hits_without_file_reads_for_icon_and_no_icon(monkeypatch, tmp_path):
    """Cached Show Page icon versions (present and absent) must validate via lstat without re-reading files."""
    if os.name != "posix":
        pytest.skip("POSIX stat-validated icon cache only")
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _ICON_VERSION_CACHE.clear()

    with_icon_dir = ensure_show_page_dir("sescache_hit")
    (with_icon_dir / "favicon.svg").write_text("<svg>cached</svg>", encoding="utf-8")
    ensure_show_page_dir("sescache_none")
    _sleep_past_racy_window()

    v_icon = show_page_icon_version("sescache_hit")
    v_none = show_page_icon_version("sescache_none")
    assert isinstance(v_icon, str) and len(v_icon) == 16
    assert v_none is None

    reads: list[str] = []
    real_read = show_pages._read_workspace_file_safely

    def _counting_read(path, limit, *, cap=False):
        reads.append(str(path))
        return real_read(path, limit, cap=cap)

    monkeypatch.setattr(show_pages, "_read_workspace_file_safely", _counting_read)

    assert show_page_icon_version("sescache_hit") == v_icon
    assert show_page_icon_version("sescache_none") is None
    assert reads == []


def test_icon_version_cache_invalidates_immediately_on_filesystem_mutations(monkeypatch, tmp_path):
    """Any edit, upload, precedence change, in-place size change, or symlink swap busts the cache immediately."""
    if os.name != "posix":
        pytest.skip("POSIX stat-validated icon cache only")
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _ICON_VERSION_CACHE.clear()

    # 1. Start icon-less, populate negative cache, then add public/favicon.svg.
    page_dir = ensure_show_page_dir("sescache_mut")
    _sleep_past_racy_window()
    assert show_page_icon_version("sescache_mut") is None

    public_dir = page_dir / "public"
    public_dir.mkdir()
    (public_dir / "favicon.svg").write_text("<svg>pub</svg>", encoding="utf-8")
    _sleep_past_racy_window()
    v_pub = show_page_icon_version("sescache_mut")
    assert v_pub

    # 2. Root favicon.png outranks public/favicon.svg.
    root_png = page_dir / "favicon.png"
    root_png.write_bytes(b"\x89PNG\r\nroot-png")
    _sleep_past_racy_window()
    v_png = show_page_icon_version("sescache_mut")
    assert v_png and v_png != v_pub

    # 3. Same-size overwrite with restored mtime_ns still invalidates via ctime_ns.
    stat_before = root_png.stat()
    root_png.write_bytes(b"\x89PNG\r\nROOT-PNG")
    os.utime(root_png, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
    v_png_edited = show_page_icon_version("sescache_mut")
    assert v_png_edited and v_png_edited != v_png

    # 4. Higher-priority favicon.svg starts oversized (skipped -> favicon.png wins),
    # then is shrunk in place to become valid and must immediately take over.
    monkeypatch.setattr(show_pages, "_ICON_MAX_BYTES", 32)
    root_svg = page_dir / "favicon.svg"
    root_svg.write_bytes(b"<svg>" + b"x" * 64 + b"</svg>")
    _sleep_past_racy_window()
    assert show_page_icon_version("sescache_mut") == v_png_edited

    root_svg.write_bytes(b"<svg>small</svg>")
    v_svg = show_page_icon_version("sescache_mut")
    assert v_svg and v_svg != v_png_edited

    # 5. Explicit <link rel="icon"> resolved via Vite public/ fallback, then shadowed by exact file.
    (public_dir / "brand.svg").write_text("<svg>pub-brand</svg>", encoding="utf-8")
    (page_dir / "index.html").write_text('<link rel="icon" href="./brand.svg">', encoding="utf-8")
    _sleep_past_racy_window()
    v_pub_brand = show_page_icon_version("sescache_mut")
    assert v_pub_brand and v_pub_brand != v_svg

    (page_dir / "brand.svg").write_text("<svg>exact-brand</svg>", encoding="utf-8")
    _sleep_past_racy_window()
    v_exact_brand = show_page_icon_version("sescache_mut")
    assert v_exact_brand and v_exact_brand != v_pub_brand

    # 6. Replacing linked icon with an escaping symlink immediately rejects it.
    outside = tmp_path / "outside.svg"
    outside.write_text("<svg>secret</svg>", encoding="utf-8")
    (page_dir / "brand.svg").unlink()
    (page_dir / "brand.svg").symlink_to(outside)
    v_after_symlink = show_page_icon_version("sescache_mut")
    # Escaping exact link is rejected, falling back to public/brand.svg.
    assert v_after_symlink == v_pub_brand

    # 7. Removing explicit link + uploading icon via write_show_page_icon updates immediately.
    (page_dir / "index.html").write_text("<html><head></head></html>", encoding="utf-8")
    _sleep_past_racy_window()
    assert show_page_icon_version("sescache_mut") == v_svg
    uploaded = write_show_page_icon(
        "sescache_mut",
        b"<svg>up</svg>",
        filename="icon.svg",
        content_type="image/svg+xml",
    )
    assert uploaded and uploaded != v_svg
    assert show_page_icon_version("sescache_mut") == uploaded


def test_show_page_payloads_matches_single_payload_and_list_reuses_store_engine(monkeypatch, tmp_path):
    """Batch show_page_payloads matches single show_page_payload and list_show_pages avoids opening a second engine."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _save_config(tmp_path)
    _ICON_VERSION_CACHE.clear()

    d1 = ensure_show_page_dir("ses_batch_1")
    (d1 / "favicon.svg").write_text("<svg>1</svg>", encoding="utf-8")
    ensure_show_page_dir("ses_batch_2")

    pages = [
        _sample_page("ses_batch_1", access_mode="private", share_id="share_1"),
        _sample_page("ses_batch_2", access_mode="public", share_id="share_2"),
        _sample_page("ses_batch_3", access_mode="limited", share_id="share_3"),
        _sample_page("ses_batch_4", access_mode="public", share_id="share_4", offline_at="2026-12-10T00:00:00+00:00"),
    ]
    cloud_on = SimpleNamespace(
        remote_access=SimpleNamespace(
            vibe_cloud=SimpleNamespace(enabled=True, public_url="https://demo.avibe.bot")
        )
    )
    cloud_off = SimpleNamespace(
        remote_access=SimpleNamespace(
            vibe_cloud=SimpleNamespace(enabled=False, public_url="")
        )
    )
    for cfg in (cloud_on, cloud_off):
        assert show_page_payloads(pages, config=cfg) == [
            show_page_payload(page, config=cfg) for page in pages
        ]

    # list_show_pages must enrich metadata via ShowPageStore's engine without calling
    # storage.sessions_service.read_session_display_meta (which creates/disposes a new engine),
    # while preserving RBAC flags (can_manage / can_publish_public).
    _seed_session("ses_api_1", title="Perf Dashboard")
    _set_visibility("ses_api_1", "public")

    def _forbid_new_engine(*args, **kwargs):
        raise AssertionError("list_show_pages should reuse ShowPageStore.engine instead of creating a new engine")

    monkeypatch.setattr("storage.sessions_service.read_session_display_meta", _forbid_new_engine)

    viewer_ctx = resource_access_service.ResourceUserContext(
        subject="viewer-1",
        email="viewer@example.com",
        organization_id="org-1",
        organization_member_id="mem-1",
        organization_role="member",
        instance_role="viewer",
        instance_access_source="organization_group",
        is_remote=True,
    )
    res_viewer = api.list_show_pages(user_context=viewer_ctx)
    assert res_viewer["ok"] is True
    row = next(item for item in res_viewer["pages"] if item["session_id"] == "ses_api_1")
    assert row["title"] == "Perf Dashboard"
    assert row["platform"] == "slack"
    assert row["agent"] == "Claude"
    assert row["can_manage"] is False
    assert row["can_publish_public"] is False

    res_owner = api.list_show_pages()
    row_owner = next(item for item in res_owner["pages"] if item["session_id"] == "ses_api_1")
    assert row_owner["can_manage"] is True
    assert row_owner["can_publish_public"] is True

    # Verify ShowPageStore.read_session_display_meta handles empty list cleanly.
    store = ShowPageStore()
    try:
        assert store.read_session_display_meta([]) == {}
    finally:
        store.close()
