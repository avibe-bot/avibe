"""Model Hub discovery through the parsed CLI and the controller client's RPC boundary."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import shlex
import sys
from types import SimpleNamespace

import pytest

from core.vibe_agents import VibeAgentAccessError
from vibe import api, cli, model_hub_client


def _run(monkeypatch, capsys, *argv, code=0):
    monkeypatch.setattr(sys, "argv", ["vibe", *argv])
    with pytest.raises(SystemExit) as result:
        cli.main()
    out, err = capsys.readouterr()
    assert result.value.code == code, (out, err)
    assert not (out if code else err)
    assert "private-marker" not in out + err
    result = json.loads(err if code else out)
    assert result["schema_version"] == 1 and result["ok"] is (code == 0)
    if code:
        assert result["kind"] == "error"
        assert result["help_command"] == f"vibe models {argv[1]} --help"
    return result


def test_chat_default_reads_the_same_live_menu_as_agent_models(monkeypatch, capsys):
    def rpc(operation, payload):
        assert (operation, payload) == ("get_agent_sources", {"backend": "vibey"})
        return {"mode": "hub", "catalog_models": [
            {"id": "one", "routeable": True, "reasoning_efforts": ["high"], "fast_mode": True},
            {"id": "hidden", "routeable": False},
        ]}

    monkeypatch.setattr(model_hub_client, "_rpc_sync", rpc)
    listed = _run(monkeypatch, capsys, "models", "list", "--json")
    assert listed == _run(monkeypatch, capsys, "agent", "models", "--backend", "vibey")
    assert listed["kind"] == "agent_models" and listed["live"]
    assert listed["models"] == [{"value": "one", "label": "one", "reasoning_efforts": ["high"], "fast": "offered"}]


def test_chat_unavailability_does_not_echo_provider_diagnostics(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_remote_hub_agent_reader", lambda: None)
    monkeypatch.setattr(api, "agent_model_options", lambda *a, **kw: {"ok": False, "error": "private-marker"})
    error = _run(monkeypatch, capsys, "models", "list", code=1)
    assert error["code"] == "agent_models_unavailable" and error["details"] == {"backend": "vibey"}


def test_named_agent_checks_access_and_preserves_the_target_across_pages(monkeypatch, capsys):
    def require(name):
        if name != "my-agent":
            raise VibeAgentAccessError("forbidden")
        return SimpleNamespace(name=name, backend="codex", model="one", reasoning_effort="high")

    monkeypatch.setattr(cli, "_agent_store", lambda *, read_only: SimpleNamespace(require_accessible=require))
    monkeypatch.setattr(model_hub_client, "_rpc_sync", lambda *_: {"mode": "hub", "catalog_models": [
        {"id": key, "routeable": True, "reasoning_efforts": ["high"]} for key in ("one", "two")
    ]})
    first = _run(monkeypatch, capsys, "models", "list", "--type", "chat", "--agent", "my-agent", "--limit", "1")
    assert (first["agent"], first["backend"]) == ("my-agent", "codex")
    second = _run(monkeypatch, capsys, *shlex.split(first["pagination"]["next_command"])[1:])
    assert second["models"][0]["value"] == "two"
    assert second["current"]["model"] == "one" and second["current"]["valid"]
    denied = _run(monkeypatch, capsys, "models", "list", "--agent", "denied", code=1)
    assert denied["code"] == "agent_access_forbidden"


def test_chat_backend_filters_and_continuation_use_the_models_namespace(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_remote_hub_agent_reader", lambda: None)

    def direct(backend, *, provider):
        assert (backend, provider) == ("opencode", "local")
        return {"ok": True, "providers": [{"id": "local"}], "models": [
            {"value": "local/other", "provider": "local"}, {"value": "local/chat", "provider": "local"},
        ]}

    monkeypatch.setattr(api, "agent_model_options", direct)
    argv = ["models", "list", "--backend", "opencode", "--provider", "local", "--model", "local/chat"]
    first = _run(monkeypatch, capsys, *argv, "--limit", "1")
    assert first["providers"] == [{"id": "local"}] and not first["models"]
    assert shlex.split(first["pagination"]["next_command"]) == ["vibe", *argv, "--page", "2", "--limit", "1"]
    second = _run(monkeypatch, capsys, *argv, "--page", "2", "--limit", "1")
    assert second["models"] == [{"value": "local/chat", "provider": "local"}]
    assert not second["pagination"]["has_more"]


@pytest.fixture
def image_tool(monkeypatch):
    tool = {
        "name": "image_generate", "enabled": True,
        "default_model": {"model_id": "ink", "source_id": "old", "available": False},
        "effective_default": {"model_id": "ink", "source_id": "live"},
        "models": [
            {"model_id": "ink", "source_id": "live", "source_name": "Live", "description": " INK ",
             "params": ["size"], "size_forms": ["pixels"], "price": None, "billing": "monthly"},
            {"model_id": "paint", "source_id": "second", "source_name": "Other", "description": " Oil   paint ",
             "params": [], "size_forms": [], "price": {"usd": 0.02, "basis": "list"}, "billing": "metered",
             "credential_ref": "private-marker"},
        ],
    }

    async def rpc(operation, payload):
        assert (operation, payload) == ("hosted_tools_status", {})
        return {"hosted_tools": {"tools": [{"name": "web_search", "services": "private-marker"}, tool]}}

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    return tool


IMAGE = ("models", "list", "--type", "image")


def test_image_inventory_keeps_saved_and_effective_defaults_distinct(monkeypatch, capsys, image_tool):
    listed = _run(monkeypatch, capsys, *IMAGE, "--json")
    assert listed["kind"] == "image_models" and listed["enabled"] is True
    assert listed["default"] == {"model_id": "ink", "source_id": "live", "source_name": "Live"}
    assert listed["configured_default"] == {"model_id": "ink", "source_id": "old", "available": False}
    assert listed["models"] == [
        {"model_id": "ink", "source_id": "live", "source_name": "Live", "is_default": True,
         "params": ["size"], "size_forms": ["pixels"], "price": None, "billing": "monthly"},
        {"model_id": "paint", "source_id": "second", "source_name": "Other", "is_default": False,
         "description": "Oil paint", "params": [], "size_forms": [], "price": {"usd": 0.02, "basis": "list"},
         "billing": "metered"},
    ]
    assert listed["pagination"] == {"page": 1, "limit": 100, "returned": 2, "has_more": False, "next_page": None}
    image_tool["enabled"] = False
    filtered = _run(monkeypatch, capsys, *IMAGE, "--model", "paint")
    assert not filtered["enabled"] and filtered["models"] == listed["models"][1:]
    assert filtered["default"] == listed["default"] and filtered["pagination"]["returned"] == 1


def test_image_model_options_are_family_examples_only(monkeypatch, capsys, image_tool):
    image_tool["models"] = [dict(image_tool["models"][0], model_id=name) for name in (
        "relay/gpt-image-2", "gemini-3-pro-image-preview", "grok-imagine-image",
    )]
    rows = _run(monkeypatch, capsys, *IMAGE)["models"]
    assert [row["example_options"] for row in rows] == [
        ["quality", "background", "output_format", "input_fidelity"], ["image_size"], ["resolution"],
    ]


def test_image_edit_from_caller_cwd_through_controller_to_private_file(tmp_path, monkeypatch, capsys):
    """MH-HOSTED-GATEWAY-007: real CLI, HTTP RPC, live resolution and metering, no turn or network."""
    import httpx
    from core import internal_server
    from tests.test_internal_server import _build_controller_double
    from tests.test_model_hub_hosted_images import OPENAI, PNG, _served, _sources
    from tests.test_model_hub_l3 import _service, _usage_of

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VIBE_MODEL_HUB_ENABLED", "1")
    source = _sources()[0]
    source.display_name = "Live token=private-marker"
    service = _service(tmp_path, sources=[source], live_handles=[_served(PNG)])
    controller = _build_controller_double()
    controller.model_hub_service = service
    app = internal_server.create_app(controller)

    async def endpoint(_):
        return SimpleNamespace(headers={}, base_url="http://testserver", descriptor=None)

    monkeypatch.setattr(model_hub_client.internal_client, "_resolve_endpoint_async", endpoint)
    monkeypatch.setattr(model_hub_client.internal_client, "_async_transport", lambda _: httpx.ASGITransport(app=app))
    (tmp_path / "in.png").write_bytes(base64.b64decode(PNG))
    (tmp_path / "prompt").write_bytes("A café".encode() + b"\x80")
    result = _run(monkeypatch, capsys, "models", "image", "--prompt-file", "prompt", "--image", "in.png",
                  "--image", "in.png", "--size", "1024x1024", "--option", "quality=high", "--option", "seed=43",
                  "--options-json", '{"background":"transparent","extra":[1,null]}', "--option", "future=true",
                  "--out", "art/one.png", "--json")
    assert result["kind"] == "generated_images" and result["model_id"] == "gpt-image-2"
    assert result["source_id"] == OPENAI and result["source_name"] == "Live token=[redacted]"
    assert result["cost"] == {"usd": None, "basis": None, "billing": "metered"}
    assert "--prompt-file" in result["notes"][0]
    assert result["revised_prompt"] is None
    path = tmp_path / "art/one.png"
    assert result["files"] == [{"path": str(path), "mime_type": "image/png", "width": 1, "height": 1,
                                "bytes": len(base64.b64decode(PNG))}]
    assert path.read_bytes() == base64.b64decode(PNG)
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    assert _usage_of(service, OPENAI)
    assert dict(service.adapter.requests[0]) == {
        "prompt": "A café�", "size": "1024x1024", "n": 1, "images": [{"image_url": f"data:image/png;base64,{PNG}"}] * 2,
        "background": "transparent", "output_format": "png", "quality": "high", "seed": 43, "extra": [1, None], "future": True,
    }


def test_google_image_edit_cli_maps_options_and_decodes_native_candidate(tmp_path, monkeypatch, capsys):
    """MH-HOSTED-GATEWAY-007: real reference file, standalone image RPC and single-candidate wire."""
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc
    from tests.test_model_hub_hosted_images import GEMINI, PNG, _sources
    from tests.test_model_hub_l3 import LiveInvokeHandle, _outcome, _service

    monkeypatch.chdir(tmp_path)
    source = _sources()[1]
    source.protocol = "google"
    (tmp_path / "in.png").write_bytes(base64.b64decode(PNG))
    inline = {"inlineData": {"mimeType": "image/png", "data": PNG}}
    reply = {"candidates": [{"content": {"parts": [inline]}, "finishReason": "STOP"}]}
    handle = LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, source_id=GEMINI), (json.dumps(reply).encode(),))
    service = _service(tmp_path, sources=[source], live_handles=[handle])

    async def rpc(operation, payload):
        return await dispatch_model_hub_rpc(service, operation, payload)

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    result = _run(monkeypatch, capsys, "models", "image", "--model", "gemini-3-pro-image-preview", "--n", "1",
                  "--prompt", "blue sky", "--image", "in.png", "--size", "3:2", "--option", "image_size=2K", "--out", "out/")
    assert result["source_id"] == GEMINI
    [item] = result["files"]
    assert Path(item["path"]).read_bytes() == base64.b64decode(PNG)
    [request] = service.adapter.requests
    assert request["contents"] == [{"role": "user", "parts": [{"text": "blue sky"}, inline]}]
    assert request["generationConfig"] == {"responseModalities": ["IMAGE"],
                                           "imageConfig": {"aspectRatio": "3:2", "imageSize": "2K"}}


@pytest.mark.parametrize("out,count", [(None, 2), ("existing", 1), ("new", 2)])
def test_image_output_naming_and_actual_metadata(tmp_path, monkeypatch, capsys, out, count):
    from tests.test_model_hub_hosted_images import PNG
    from config import paths

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path)
    (tmp_path / "existing").mkdir()

    async def rpc(operation, payload):
        assert (operation, payload) == ("generate_image", {"arguments": {"model": "ink", "prompt": "edit", "n": count}})
        return {"record": {"status": "completed"}, "generation": {"revised_prompt": "edited", "size": "512x512"},
                "images": [{"data": PNG}] * count, "execution": {
                    "executor_origin": {"model": "ink"}, "executor_source_id": "live", "executor_source_name": "Live",
                    "executor_billing": "metered", "cost": {"basis": "list", "usd": 0.12, "key": "private-marker"},
                }}

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    args = ["--out", out] if out else []
    result = _run(monkeypatch, capsys, "models", "image", "--prompt", "edit", "--model", "ink", "--n", str(count), *args)
    assert result["revised_prompt"] == "edited" and result["cost"] == {"basis": "list", "usd": 0.12, "billing": "metered"}
    files = [Path(item["path"]) for item in result["files"]]
    assert len(set(files)) == count
    for index, path in enumerate(files, 1):
        assert path.read_bytes() == base64.b64decode(PNG)
        if os.name != "nt":
            assert path.stat().st_mode & 0o777 == 0o600
        if out:
            assert path == tmp_path / out / f"image-{index}.png"
        else:
            assert path.parent == tmp_path / "media/generated-images" and path.suffix == ".png"


def test_image_truncated_pixels_are_not_saved_as_success(tmp_path, monkeypatch, capsys):
    from tests.test_model_hub_hosted_images import PNG

    monkeypatch.chdir(tmp_path)
    (tmp_path / "keep.png").write_bytes(b"previous")
    raw = base64.b64decode(PNG)
    # The header and IHDR survive and Image.open succeeds; the pixel data is cut, so only decoding fails.
    truncated = base64.b64encode(raw[:45]).decode()

    async def rpc(*_):
        return {"record": {"status": "completed"}, "generation": {}, "images": [{"data": truncated}], "execution": {
            "executor_origin": {"model": "ink"}, "executor_source_id": "live", "executor_source_name": "Live",
            "executor_billing": "metered", "cost": {},
        }}

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    result = _run(monkeypatch, capsys, "models", "image", "--prompt", "edit", "--out", "keep.png", code=1)
    assert result["code"] == "provider_image_unusable"
    assert (tmp_path / "keep.png").read_bytes() == b"previous"


def _image_rpc(monkeypatch, *images):
    async def rpc(*_):
        return {"record": {"status": "completed"}, "generation": {}, "images": [{"data": item} for item in images],
                "execution": {"executor_origin": {"model": "ink"}, "executor_source_id": "live",
                              "executor_source_name": "Live", "executor_billing": "metered", "cost": {}}}

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)


def _jpeg() -> str:
    from io import BytesIO

    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (2, 3)).save(buffer, "JPEG")
    return base64.b64encode(buffer.getvalue()).decode()


def test_image_one_corrupt_image_writes_none_of_them(tmp_path, monkeypatch, capsys):
    from tests.test_model_hub_hosted_images import PNG

    monkeypatch.chdir(tmp_path)
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "image-1.png").write_bytes(b"previous")
    _image_rpc(monkeypatch, PNG, base64.b64encode(base64.b64decode(PNG)[:45]).decode())
    result = _run(monkeypatch, capsys, "models", "image", "--prompt", "x", "--n", "2", "--out", "out", code=1)
    assert result["code"] == "provider_image_unusable"
    assert [item.name for item in (tmp_path / "out").iterdir()] == ["image-1.png"]
    assert (tmp_path / "out" / "image-1.png").read_bytes() == b"previous"


@pytest.mark.parametrize("out,expected", [
    ("hero.png", "hero.jpg"), ("hero.PNG", "hero.jpg"), ("hero.jpg", "hero.jpg"), ("hero.jpeg", "hero.jpeg"),
    ("hero.JPEG", "hero.JPEG"), ("hero.webp", "hero.jpg"), ("hero.v2", "hero.v2"), ("hero", "hero"),
])
def test_image_single_file_suffix_follows_the_delivered_format(tmp_path, monkeypatch, capsys, out, expected):
    monkeypatch.chdir(tmp_path)
    _image_rpc(monkeypatch, _jpeg())
    result = _run(monkeypatch, capsys, "models", "image", "--prompt", "x", "--out", out)
    assert [item["path"] for item in result["files"]] == [str(tmp_path / expected)]
    assert result["files"][0]["mime_type"] == "image/jpeg" and (tmp_path / expected).is_file()


def test_image_trailing_slash_means_a_directory(tmp_path, monkeypatch, capsys):
    from tests.test_model_hub_hosted_images import PNG

    monkeypatch.chdir(tmp_path)
    _image_rpc(monkeypatch, PNG)
    result = _run(monkeypatch, capsys, "models", "image", "--prompt", "x", "--out", "logos/")
    assert [item["path"] for item in result["files"]] == [str(tmp_path / "logos" / "image-1.png")]
    assert (tmp_path / "logos" / "image-1.png").is_file()


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize("flags", [["--n", "2", "--out", "dangling"], ["--out", "dangling/"], ["--out", "afile/"]])
def test_image_unusable_out_fails_before_spending_quota(tmp_path, monkeypatch, capsys, flags):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "dangling").symlink_to(tmp_path / "missing")
    (tmp_path / "afile").write_text("x")
    monkeypatch.setattr(model_hub_client, "_rpc", lambda *_: pytest.fail("unexpected RPC"))
    result = _run(monkeypatch, capsys, "models", "image", "--prompt", "x", *flags, code=1)
    assert result["code"] == "invalid_arguments"


@pytest.mark.parametrize("flags", [
    [], ["--prompt", "a", "--prompt-file", "p"], ["--prompt-file", "missing"], ["--prompt", "  "],
    *[["--prompt", "a", *extra] for extra in (
        ["--n", "0"], ["--n", "5"], ["--n", "private-marker"], ["--size", "big"], ["--image", "x"] * 9,
        ["--option", "x"], ["--option", "n=2"], ["--options-json", "{"], ["--options-json", "[]"],
        ["--option", "x=true", "--options-json", '{"x":1}'], ["--options-json", '{"a":1,"a":2}'],
        ["--options-json", '{"x":1}', "--options-json", '{"x":2}'], ["--out", ""],
        ["--option", 'x=["data:private-marker"]'], ["--option", "source=https://private-marker"],
    )],
])
def test_image_bad_arguments_never_reach_the_controller(tmp_path, monkeypatch, capsys, flags):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(model_hub_client, "_rpc", lambda *_: pytest.fail("unexpected RPC"))
    exit_code = 2 if not flags or ("--prompt" in flags and "--prompt-file" in flags) else 1
    result = _run(monkeypatch, capsys, "models", "image", *flags, code=exit_code)
    assert result["code"] == "invalid_arguments"


@pytest.mark.parametrize("content", [b"\xff", b"x" * 65537, "A café".encode() + b"\xff"],
                         ids=["not-utf8", "over-limit", "bad-suffix"])
def test_image_rejects_invalid_prompt_file(tmp_path, monkeypatch, capsys, content):
    path = tmp_path / "prompt"
    path.write_bytes(content)
    monkeypatch.setattr(model_hub_client, "_rpc", lambda *_: pytest.fail("unexpected RPC"))
    result = _run(monkeypatch, capsys, "models", "image", "--prompt-file", str(path), code=1)
    assert result["code"] == "invalid_arguments"


@pytest.mark.parametrize("reason", ["missing", "supported", "limit"])
def test_image_missing_unsupported_and_oversized_references(tmp_path, monkeypatch, capsys, reason):
    from core.agent_core.tools import read
    from tests.test_model_hub_hosted_images import PNG

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(read, "MAX_INLINE_IMAGE_BYTES", 32)
    if reason != "missing":
        (tmp_path / "ref").write_bytes(base64.b64decode(PNG) if reason == "limit" else b"text")
    monkeypatch.setattr(model_hub_client, "_rpc", lambda *_: pytest.fail("unexpected RPC"))
    result = _run(monkeypatch, capsys, "models", "image", "--prompt", "edit", "--image", "ref", code=1)
    assert result["code"] == "image_reference_unreadable" and reason in result["error"]


@pytest.mark.parametrize("reason", ["tool_not_enabled", "image_model_unavailable", "model_hub_unavailable", "provider_refused"])
def test_image_errors_are_structured_and_sanitized(monkeypatch, capsys, reason):
    async def rpc(*_):
        if reason == "provider_refused":
            return {"record": {"status": "failed", "error_code": reason, "error": "Invalid quality token=private-marker"}}
        if reason == "model_hub_unavailable":
            raise RuntimeError("private-marker")
        raise model_hub_client.ModelHubError(reason, detail="private-marker")

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    result = _run(monkeypatch, capsys, "models", "image", "--prompt", "edit", code=1)
    assert result["code"] == reason
    if reason == "provider_refused":
        assert "Invalid quality" in result["error"]


def test_image_continuation_keeps_the_type_and_global_default(monkeypatch, capsys, image_tool):
    first = _run(monkeypatch, capsys, *IMAGE, "--limit", "1")
    command = shlex.split(first["pagination"]["next_command"])
    assert command == ["vibe", *IMAGE, "--page", "2", "--limit", "1"]
    second = _run(monkeypatch, capsys, *command[1:])
    assert first["default"] == second["default"] and second["models"][0]["model_id"] == "paint"
    assert not second["models"][0]["is_default"] and not second["pagination"]["has_more"]


def test_older_controller_does_not_turn_unknown_capabilities_into_empty_lists(monkeypatch, capsys, image_tool):
    image_tool["models"][0] = {"model_id": "ink", "source_id": "live", "description": "ink", "billing": "monthly", "price": None}
    listed = _run(monkeypatch, capsys, *IMAGE)
    row = listed["models"][0]
    assert row["is_default"] and listed["default"]["source_name"] is None
    assert row["params"] is row["size_forms"] is None


def test_no_image_models_is_not_a_failed_rpc(monkeypatch, capsys, image_tool):
    image_tool.update(models=[], default_model=None, effective_default=None)
    listed = _run(monkeypatch, capsys, *IMAGE)
    assert listed["enabled"] and listed["default"] is listed["configured_default"] is None
    assert listed["models"] == [] and listed["pagination"]["returned"] == 0


@pytest.mark.parametrize("flags,code", [
    ((*IMAGE, "--agent", "named"), "invalid_arguments"),
    ((*IMAGE, "--provider", "local"), "invalid_arguments"),
    ((*IMAGE, "--backend", "vibey"), "invalid_arguments"),
    ((*IMAGE, "--page", "0"), "invalid_pagination"),
    ((*IMAGE, "--limit", "-1"), "invalid_pagination"),
    (("models", "list", "--provider", "local"), "provider_not_supported"),
])
def test_invalid_flags_do_not_read_a_catalog(monkeypatch, capsys, flags, code):
    monkeypatch.setattr(model_hub_client, "ModelHubRemoteService", lambda: pytest.fail("unexpected RPC"))
    assert _run(monkeypatch, capsys, *flags, code=1)["code"] == code


@pytest.mark.parametrize("flags", [("--agent", "named", "--backend", "codex"), ("--type", "unknown")])
def test_parser_rejects_ambiguous_targets_or_unknown_types(monkeypatch, capsys, flags):
    assert _run(monkeypatch, capsys, "models", "list", *flags, code=2)["code"] == "invalid_arguments"


@pytest.mark.parametrize("failure", ["offline", "disabled", "incompatible"])
def test_unavailable_image_service_returns_only_a_structured_error(monkeypatch, capsys, failure):
    async def rpc(*_):
        if failure == "offline":
            raise OSError("private-marker")
        if failure == "disabled":
            raise model_hub_client.ModelHubError("feature_disabled", status=404, data={"detail": "private-marker"})
        return {"hosted_tools": {"tools": []}}

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    assert _run(monkeypatch, capsys, *IMAGE, code=1)["code"] == "model_hub_unavailable"


_PRIVATE = {
    "credential_ref": "private-marker", "masked_credential": "private-marker", "api_key": "private-marker",
    "headers": {"Authorization": "Bearer private-marker"}, "cookies": "private-marker",
    "credential": {"access_token": "private-marker", "refresh_token": "private-marker"},
    "error": "private-marker", "detail": "private-marker",
}


def test_sources_read_live_model_health_without_changing_the_web_contract(tmp_path, monkeypatch, capsys):
    from config.v2_config import ModelHubModelConfig, ModelHubSourceStateConfig
    from core.handlers.model_hub.rpc import dispatch_model_hub_rpc
    from tests.test_model_hub_l3 import _service, _source

    first = _source("src_first", "First")
    second = _source("src_second", "Second")
    second.models.append(ModelHubModelConfig(id="healthy", provenance="discovered"))
    cooldown = ModelHubSourceStateConfig(status="cooldown", retry_at="2030-01-01T00:00:00Z",
                                         detail_key="models.source.cooldown.rate_limited")
    second.model_states = {"shared-model": cooldown, "private-marker": cooldown}
    service = _service(tmp_path, sources=[first, second])
    monkeypatch.setattr(service, "request_inventory_refresh", lambda: None)

    def rpc(operation, payload=None):
        return asyncio.run(dispatch_model_hub_rpc(service, operation, payload or {}))

    monkeypatch.setattr(model_hub_client, "_rpc_sync", rpc)
    web = model_hub_client.ModelHubRemoteService().list_sources()[1]
    assert "model_issues" not in web and "model_states" not in web
    page = _run(monkeypatch, capsys, "models", "sources", "--limit", "1")
    assert page["sources"][0]["id"] == first.id
    command = shlex.split(page["pagination"]["next_command"])
    assert command == ["vibe", "models", "sources", "--page", "2", "--limit", "1"]
    result = _run(monkeypatch, capsys, *command[1:])
    filtered = _run(monkeypatch, capsys, "models", "sources", "--source", second.id, "--json")
    assert filtered["pagination"]["limit"] == 100 and filtered["sources"] == result["sources"]
    row, = filtered["sources"]
    assert row["id"] == second.id and row["model_count"] == 2 and row["state"]["status"] == "standby"
    assert row["model_issues"] == [{"model_id": "shared-model", **cooldown.to_payload()}]
    assert "credential_ref" not in row


def test_source_allowlist_drops_private_fields_even_on_success(monkeypatch, capsys):
    row = {**_PRIVATE, "id": "src", "display_name": "Demo cookie=private-marker", "kind": "api_key", "vendor": "custom",
           "protocol": "openai_chat", "verification_pending": "private-marker", "base_url": "private-marker",
           "models": [{**_PRIVATE, "id": "chat"}], "state": {**_PRIVATE, "status": "active"}}
    monkeypatch.setattr(model_hub_client, "_rpc_sync", lambda *_: [row])
    assert _run(monkeypatch, capsys, "models", "sources")["sources"] == [{
        "id": "src", "display_name": "Demo cookie=[redacted]", "kind": "api_key", "vendor": "custom", "protocol": "openai_chat",
        "verification_pending": True, "model_count": 1, "state": {"status": "active"}, "model_issues": None,
    }]


def test_routes_include_automatic_chains_and_filter_without_changing_priority(monkeypatch, capsys):
    def rpc(operation, payload):
        assert payload == {"backend": "vibey"}
        if operation == "get_agent_sources":
            return {**_PRIVATE, "mode": "hub", "sources": {"order": ["first", "second"], **_PRIVATE}, "routes": {}}
        assert operation == "get_agent_chains"
        return [{"model_id": "other", "chain": []}, {
            "model_id": "chat", "route_origin": "automatic", "supply_state": "ok", **_PRIVATE,
            "current": {"source_id": "second", "model_id": "upstream", **_PRIVATE},
            "chain": [{"source_id": "first", "model_id": "chat", "health": "cooldown", "reason": "private-marker"},
                      {"source_id": "second", "model_id": "upstream", "runnable": True, **_PRIVATE}],
        }]

    monkeypatch.setattr(model_hub_client, "_rpc_sync", rpc)
    result = _run(monkeypatch, capsys, "models", "routes", "--model", "chat", "--json")
    assert result["backend"] == "vibey" and result["mode"] == "hub" and result["source_order"] == ["first", "second"]
    route, = result["chains"]
    assert route["model_id"] == "chat" and route["current"] == {"source_id": "second", "model_id": "upstream"}
    assert [hop["source_id"] for hop in route["chain"]] == ["first", "second"]


def test_routes_check_named_agent_access_before_any_read_and_skip_direct_chains(monkeypatch, capsys):
    def require(name):
        if name == "denied":
            raise VibeAgentAccessError("private-marker")
        if name == "missing":
            raise ValueError("private-marker")
        return SimpleNamespace(name=name, backend="codex")

    calls = []
    monkeypatch.setattr(cli, "_agent_store", lambda *, read_only: SimpleNamespace(require_accessible=require))
    monkeypatch.setattr(model_hub_client, "_rpc_sync", lambda *args: calls.append(args) or {"mode": "direct"})
    for name, code in (("denied", "agent_access_forbidden"), ("missing", "agent_not_found")):
        assert _run(monkeypatch, capsys, "models", "routes", "--agent", name, code=1)["code"] == code
    for target in (("--backend", "antigravity"), ("--agent", "mine")):
        result = _run(monkeypatch, capsys, "models", "routes", *target)
        assert result["mode"] == "direct" and result["source_order"] is None and result["chains"] == []
    assert calls == [("get_agent_sources", {"backend": "codex"})]


def test_tools_filter_settings_and_refusals_without_provider_text(monkeypatch, capsys):
    async def rpc(operation, payload):
        assert (operation, payload) == ("hosted_tools_status", {})
        pair = {"source_id": "src", "model_id": "ink", **_PRIVATE}
        status = {"latest_ok": pair, "refused": [{**pair, "aspect": "size", "reason": "private-marker"}], **_PRIVATE}
        return {"hosted_tools": {"tools": [
            {"name": "web_search", "enabled": True, "status": status, "service_order": ["src"], **_PRIVATE,
             "executor_order": None, "effective_order": ["src"], "services": _PRIVATE,
             "executor_candidates": [{**pair, "settings": {"enabled": True, **_PRIVATE}}]},
            {"name": "x_search", "enabled": True, "status": status, "effective_order": ["src"]},
            {"name": "web_fetch", "enabled": False, "status": status},
            {"name": "image_generate", "enabled": True, "status": status, "default_model": {**pair, "available": False},
             "effective_default": None, "models": [_PRIVATE]},
            {"name": "private-marker"},
        ]}}

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    search, x_search, fetch, image = _run(monkeypatch, capsys, "models", "tools", "--json")["tools"]
    assert x_search["name"] == "x_search" and x_search["effective_order"] == ["src"]
    assert _run(monkeypatch, capsys, "models", "tools", "--tool", "x_search")["tools"] == [x_search]
    assert search["service_order"] == search["effective_order"] == ["src"] and search["executor_order"] is None
    assert not fetch["enabled"] and image["effective_default"] is None and not image["default_model"]["available"]
    assert image["status"]["refused"] == [{"source_id": "src", "model_id": "ink", "aspect": "size"}]
    assert _run(monkeypatch, capsys, "models", "tools", "--tool", "web_fetch")["tools"] == [fetch]


def test_tool_choices_match_model_hub_hosted_tools():
    from config.v2_config import MODEL_HUB_HOSTED_TOOLS
    from vibe import cli

    assert set(cli.MODEL_HUB_TOOL_NAMES) == set(MODEL_HUB_HOSTED_TOOLS)


def test_quota_refresh_is_explicit_and_filter_does_not_expose_other_accounts(monkeypatch, capsys):
    calls = []

    async def rpc(operation, payload):
        calls.append((operation, payload))
        if operation == "balance_summary":
            return {**_PRIVATE, "accounts": [
                {"id": "bal_1", "kind": "relay", "state": "ok", "host": "private-marker", **_PRIVATE,
                 "balances": [{"currency": "USD", "amount": 12.5, "days_left": 3.0, "source_ids": ["two"], **_PRIVATE}],
                 "sources": [{"source_id": "two", "basis": "balance", "limits": [], **_PRIVATE}]},
                {"id": "bal_2", "kind": "direct", "state": "ok", "balances": [],
                 "sources": [{"source_id": "three", "limits": [{"period": "7d", "used": 1, **_PRIVATE}]}]},
            ]}
        return {**_PRIVATE, "refresh_interval_seconds": 300, "pending": ["one", "two"], "sources": [
            {"source_id": sid, "account_label": "private-marker", "state": "ok", "plan": "pro", **_PRIVATE,
             "windows": [{"kind": "weekly", "used_pct": 80, "label": "private-marker", **_PRIVATE}]}
            for sid in ("one", "two")
        ]}

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    assert len(_run(monkeypatch, capsys, "models", "quota")["quota"]["sources"]) == 2
    result = _run(monkeypatch, capsys, "models", "quota", "--refresh", "--source", "two", "--json")
    assert result["quota"]["sources"] == [{"source_id": "two", "state": "ok", "plan": "pro",
                                           "windows": [{"kind": "weekly", "used_pct": 80}]}]
    assert result["quota"]["pending"] == ["two"]
    # The provider and relay behind an API key are asked on the server's schedule, never by --refresh.
    assert calls == [("quota_summary", {"force": False}), ("balance_summary", {"force": False}),
                     ("quota_summary", {"force": True}), ("balance_summary", {"force": False})]
    assert result["balances"] == [{
        "id": "bal_1", "kind": "relay", "state": "ok",
        "balances": [{"currency": "USD", "amount": 12.5, "days_left": 3.0, "source_ids": ["two"]}],
        "sources": [{"source_id": "two", "basis": "balance", "limits": []}],
    }]


def test_quota_still_prints_when_balances_cannot_be_read(monkeypatch, capsys):
    async def rpc(operation, payload):
        if operation == "balance_summary":
            raise model_hub_client.ModelHubError("source_not_found", status=404)
        return {"refresh_interval_seconds": 300, "sources": []}

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    result = _run(monkeypatch, capsys, "models", "quota")
    assert result["quota"]["sources"] == [] and result["balances"] is None


@pytest.mark.parametrize(("flags", "expected"), [
    ([], {"days": 30}), (["--days", "4"], {"days": 4}), (["--days", "bad"], {"days": 30}),
    *[(["--window", key], {"window": key}) for key in ("24h", "7d", "30d", "60d")],
])
def test_usage_matches_web_window_selection_and_preserves_cost_coverage(monkeypatch, capsys, flags, expected):
    counters = {"input_tokens": 20, "output_tokens": 10, "api_cost_usd": 0.002, "api_cost_lower_bound": True,
                "excluded_tokens": 3}

    async def rpc(operation, payload):
        assert (operation, payload) == ("usage_summary", expected)
        return {"totals": {**counters, **_PRIVATE}, "pricing": {"currency": "USD", **_PRIVATE},
                "sources": [{"source_id": "src", "models": [{"model_id": "chat", **_PRIVATE, **counters}], **_PRIVATE}],
                "services": [{"source_id": "src", "reported_usd": 0.01, **_PRIVATE}], **_PRIVATE}

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    usage = _run(monkeypatch, capsys, "models", "usage", *flags, "--json")["usage"]
    assert usage["totals"] == counters and usage["pricing"] == {"currency": "USD"}
    assert usage["sources"][0]["models"] == [{"model_id": "chat", **counters}]
    assert usage["services"][0]["reported_usd"] == 0.01


@pytest.mark.parametrize(("flags", "limit"), [([], 20), (["--events-limit", "2"], 2), (["--events-limit", "101"], 100)])
def test_status_caps_events_and_keeps_only_machine_metadata(monkeypatch, capsys, flags, limit):
    async def rpc(operation):
        if operation == "engine_status":
            return {"state": "idle", "active_release": "v1", "reason": "private-marker", **_PRIVATE}
        assert operation == "runtime_status"
        return {"enabled": True, "status": {"health": "ok", **_PRIVATE}, "manifest": _PRIVATE}

    def events(operation, payload):
        assert (operation, payload) == ("list_events", {"limit": limit, "before": None})
        return [{"kind": "cooldown", "reason": "rate_limited", "human_en": "private-marker", **_PRIVATE}] * 110

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    monkeypatch.setattr(model_hub_client, "_rpc_sync", events)
    result = _run(monkeypatch, capsys, "models", "status", *flags, "--json")
    assert result["engine"] == {"state": "idle", "active_release": "v1"}
    assert result["runtime"] == {"enabled": True, "status": {"health": "ok"}}
    assert result["events"] == [{"kind": "cooldown", "reason": "rate_limited"}] * limit


@pytest.mark.parametrize(("argv", "code"), [
    (["sources", "--limit", "0"], 1), (["routes", "--agent", "mine", "--backend", "codex"], 2),
    (["tools", "--tool", "other"], 2), (["usage", "--days", "3", "--window", "7d"], 2),
    (["usage", "--window", "1d"], 1), (["usage", "--window", "7d", "--window", "30d"], 1),
    (["status", "--events-limit", "0"], 1),
])
def test_invalid_read_arguments_do_not_reach_the_controller(monkeypatch, capsys, argv, code):
    monkeypatch.setattr(model_hub_client, "_rpc", lambda *_: pytest.fail("unexpected RPC"))
    monkeypatch.setattr(model_hub_client, "_rpc_sync", lambda *_: pytest.fail("unexpected RPC"))
    result = _run(monkeypatch, capsys, "models", *argv, code=code)
    assert result["code"] == ("invalid_pagination" if argv[0] == "sources" else "invalid_arguments")


@pytest.mark.parametrize("name", ["sources", "routes", "tools", "quota", "usage", "status"])
def test_read_failure_never_prints_rpc_errors_or_partial_results(monkeypatch, capsys, name):
    def fail(*_):
        raise model_hub_client.ModelHubError("private-marker", status=503, data=_PRIVATE)

    async def rpc(operation, *args):
        if operation == "engine_status":
            return {"state": "private-marker"}
        fail()

    monkeypatch.setattr(model_hub_client, "_rpc_sync", fail)
    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    assert _run(monkeypatch, capsys, "models", name, "--json", code=1)["code"] == "model_hub_unavailable"
