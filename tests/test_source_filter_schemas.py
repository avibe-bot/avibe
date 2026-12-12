"""Published examples must work in both a Draft 2020-12 client and the actual v1 hook path."""

import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
from unittest.mock import AsyncMock

from jsonschema import Draft202012Validator
import pytest

from core.agent_core.cancel import CancelToken
from core.agent_core.messages import IMAGE_MIME_TYPES
from core.agent_core.tools.base import ToolContext, ToolResult
from core.agent_core.tools.bash import BashTool
from core.agent_core.tools.read import ReadTool
from core.handlers.model_hub import source_filter as engine
from core.handlers.model_hub.hosted_executor import parse_call
from modules.agents.vibey import source_filter as local
from tests.agent_core.fakes import FakeJobHost

ROOT = Path(__file__).resolve().parents[1] / "examples" / "source-filter"
RUNNER = runpy.run_path(str(ROOT / "run_hook.py"))


def schema(hook, kind="response"):
    return json.loads((ROOT / "schemas" / f"{hook}.{kind}.schema.json").read_bytes())


def sample(name):
    return json.loads((ROOT / "samples" / f"{name}.json").read_bytes())


def check_engine(hook, response):
    engine._validate(hook, response)
    if response["action"] not in ("respond", "replace"):
        return
    if hook in engine.LOCAL_HOOK_NAMES:
        local._replacement(response["output"], ToolResult(()))
    elif response["action"] == "replace" and hook.startswith("before_"):
        parse_call("web_" + hook.split("_")[1], {"arguments": response["args"]})
    else:
        return engine.record_for("web_" + hook.split("_")[1], response["output"], requested_url="https://garden.example/")


@pytest.mark.parametrize("hook", engine.HOOK_NAMES)
def test_published_examples(hook):
    required = {"request", "response.pass", "response.block", "response.replace"}
    if hook.startswith("before_"):
        required.add("response.respond")
    else:
        required.add("request." + {"after_bash": "error", "after_read": "image"}.get(hook, "failed"))
    for kind in ("request", "response"):
        spec = schema(hook, kind)
        Draft202012Validator.check_schema(spec)
        validator = Draft202012Validator(spec)
        for path in (ROOT / "samples").glob(f"{hook}.{kind}*.json"):
            required.discard(path.stem.split(".", 1)[1])
            value = sample(path.stem)
            validator.validate(value)
            if kind == "response":
                assert path.stem.endswith("." + value["action"])
                RUNNER["validate"](value, spec)
                check_engine(hook, value)
            elif hook.startswith("after_"):
                # Echoes include failed searches with partial results and reads with images.
                echo = {"action": "replace", "output": value["output"]}
                RUNNER["validate"](echo, schema(hook))
                check_engine(hook, echo)
    assert not required


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,args", [
    (ReadTool(), {"path": "notes.md", "offset": 0}),
    (BashTool(FakeJobHost()), {"command": 42}),
])
async def test_local_error_requests_keep_invalid_arguments(tmp_path, tool, args):
    hooks = engine.SourceFilterHooks()
    hooks.run = AsyncMock(return_value=engine.HookAnswer(None))
    wrapped, = local.filter_local_tools([tool], hooks, lambda key, **kwargs: key)
    ctx = ToolContext("session", "call", None, str(tmp_path), {}, CancelToken())
    await wrapped.execute(args, ctx)
    name, request = hooks.run.await_args.args
    assert request["args"] == args and request["output"]["is_error"]
    validator = Draft202012Validator(schema(name, "request"))
    validator.validate(request)
    request["output"]["is_error"] = False
    assert not validator.is_valid(request)


def assert_rejected(hook, bad):
    spec = schema(hook)
    assert not Draft202012Validator(spec).is_valid(bad)
    with pytest.raises(ValueError):
        RUNNER["validate"](bad, spec)
    with pytest.raises(engine.HookFailed):
        check_engine(hook, bad)


@pytest.mark.parametrize("hook,bad", [
    ("before_search", {"action": "replace", "args": []}),
    ("before_fetch", {"action": "block", "reason": 4}),
    ("before_fetch", {"action": "respond", "output": {"ok": 1, "result": {"content": "text"}}}),
    ("after_search", {"action": "respond", "output": {"ok": True, "result": {"results": []}}}),
    ("after_search", {"action": "replace", "output": {"ok": True, "result": {"results": [{"url": " "}]}}}),
    ("after_search", {"action": "replace", "output": {"ok": False, "error": {"message": "failed"}, "result": {}}}),
    ("after_fetch", {"action": "replace", "output": {"ok": True, "result": {"content": 0}}}),
    ("after_fetch", {"action": "replace", "output": {"ok": False, "error": {"message": "\t"}}}),
    ("after_bash", {"action": "replace", "output": {"content": [], "is_error": False}}),
    ("after_bash", {"action": "replace", "output": {"content": [{"type": "text", "text": ""}], "is_error": 0}}),
    ("after_read", {"action": "replace", "output": {"content": [{"type": "text", "text": 0}], "is_error": True}}),
])
def test_malformed_responses_rejected(hook, bad):
    assert_rejected(hook, bad)


@pytest.mark.parametrize("mutation", [dict(mime_type="image/bmp"), dict(media_token=""), dict(name=""), dict(data="bytes")])
def test_invalid_image(mutation):
    output = sample("after_read.request.image")["output"]
    output["content"][1].update(mutation)
    assert_rejected("after_read", {"action": "replace", "output": output})


@pytest.mark.parametrize("hook", engine.HOOK_NAMES)
def test_schema_bounds(hook):
    assert (RUNNER["MAX_BYTES"], RUNNER["TIMEOUT"]) == (engine.STDOUT_MAX_BYTES, engine.HOOK_TIMEOUT_SECONDS)
    response = schema(hook)
    _, block, *_, answer = response["oneOf"]
    assert block["properties"]["reason"]["maxLength"] == engine.REASON_MAX_CHARS
    request = schema(hook, "request")["properties"]
    assert request["v"]["const"] == engine.PROTOCOL_VERSION
    output = answer["properties"]["output"]
    if hook in engine.LOCAL_HOOK_NAMES:
        assert output == request["output"]
        image = output["properties"]["content"]["items"]["oneOf"][1]
        assert set(image["properties"]["mime_type"]["enum"]) == set(IMAGE_MIME_TYPES)
        return
    error = output["oneOf"][1]["properties"]["error"]["properties"]
    if hook.startswith("after_"):
        assert request["output"]["oneOf"][1]["properties"]["error"]["properties"] == error
    else:
        assert request["args"] == response["oneOf"][2]["properties"]["args"]
    for kind in (["request", "response"] if hook.startswith("after_") else ["response"]):
        fields = schema(hook, kind)["$defs"]["result"]["properties"]
        if hook.endswith("search"):
            assert fields["results"]["maxItems"] == engine._MAX_RESULTS
            fields = fields["results"]["items"]["properties"]
            limits = dict(engine._SOURCE_BOUNDS, url=engine._URL_MAX)
        else:
            limits = dict(url=engine._FETCH_URL_MAX, final_url=engine._FETCH_URL_MAX, title=engine._FETCH_TITLE_MAX)
        assert {key: value["maxLength"] for key, value in fields.items() if "maxLength" in value} == limits
    message_limit = engine.HOSTED_ERROR_MAX_CHARS if hook.endswith("search") else engine._FETCH_ERROR_MAX
    assert error["message"]["maxLength"] == message_limit
    assert engine._code("a" * error["code"]["maxLength"]) and not engine._code("a" * (error["code"]["maxLength"] + 1))


def test_overflow_is_a_schema_error_but_runtime_truncates():
    replacement = sample("after_search.response.replace")
    replacement["output"]["result"]["results"] *= 51
    assert not Draft202012Validator(schema("after_search")).is_valid(replacement)
    with pytest.raises(ValueError, match="results"):
        RUNNER["validate"](replacement, schema("after_search"))
    assert len(check_engine("after_search", replacement)["sources"]) == 50
    # The gateway can return more than the hook is allowed to write back losslessly.
    request = sample("after_search.request")
    record = {"status": "completed", "sources": replacement["output"]["result"]["results"]}
    request["output"] = engine.output_of("web_search", {"record": record})
    validator = Draft202012Validator(schema("after_search", "request"))
    validator.validate(request)
    assert not validator.is_valid({**request, "origin": "before_hook"})


def test_offline_runner(tmp_path):
    script = tmp_path / "check.py"
    script.write_text('''\
import json, os, sys
from pathlib import Path
assert Path.cwd() == Path(__file__).parent
assert not {"AVIBE_GATEWAY_KEY", "AVIBE_GATEWAY_URL", "OTHER_SECRET"} & os.environ.keys()
home = Path(os.environ["AVIBE_HOME"])
(home / "probe").touch()
assert home != Path.home()
req = json.load(sys.stdin)
assert "Café" in req["output"]["content"][0]["text"]
json.dump({"action": "replace", "output": req["output"]}, sys.stdout)
''', encoding="utf-8")
    env = {"PATH": os.defpath, "HOME": str(tmp_path), "AVIBE_HOME": str(tmp_path), "OTHER_SECRET": "test"}
    cmd = [sys.executable, "-S", str(ROOT / "run_hook.py"), str(script), "after_read"]
    result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0 and "schema OK" in result.stdout
    assert not (tmp_path / "probe").exists()
    script.write_text('print(\'{"action":"replace","output":{"is_error":false}}\')', encoding="utf-8")
    result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode and "exit=0" in result.stdout and "output.content" in result.stdout
