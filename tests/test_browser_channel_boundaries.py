"""Account browser modules must use the owned executor and output boundary."""

import ast
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("module", [
    "core/browser_channel_ipc.py", "core/handlers/browser_account_channel.py", "core/handlers/browser_channel.py",
    "vibe/browser_channel_identity.py", "vibe/browser_channel_setting.py", "vibe/browser_loopback.py",
    "vibe/ui_browser_account_channel.py",
])
def test_account_browser_never_dispatches_unowned_executor_work(module):
    tree = ast.parse((_ROOT / module).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in {"to_thread", "run_in_executor", "submit"}, (module, node.lineno)
        elif isinstance(node, ast.ImportFrom):
            assert all(alias.name not in {"to_thread", "ThreadPoolExecutor"} for alias in node.names), (module, node.lineno)


def test_account_wire_only_hands_protected_output_to_the_final_fence():
    ui = ast.parse((_ROOT / "vibe/ui_browser_account_channel.py").read_text())
    response = next(node for node in ui.body if isinstance(node, ast.ClassDef) and node.name == "_DownlinkResponse")
    calls = [node for node in ast.walk(response) if isinstance(node, ast.Call)]
    for call in calls:
        func = ast.unparse(call.func)
        assert func != "send", call.lineno
        if func == "self.stream_response":
            assert len(call.args) == 1 and ast.unparse(call.args[0]) == "send_bounded"
        if any(isinstance(arg, ast.Name) and arg.id == "send" for arg in call.args):
            # The only direct sends are fixed empty HTTP refusals. Normal
            # downlinks pass the transport callback into ProtectedOutput.
            assert func in {"self._serve", "browser_channel_runtime.ProtectedOutput"} or (
                isinstance(call.func, ast.Call) and ast.unparse(call.func.func) == "Response"
                and not call.func.args and all(kw.arg in {"status_code", "headers"} for kw in call.func.keywords)
            ), call.lineno
    assert {"output.send", "self.stream_response"} <= {ast.unparse(call.func) for call in calls}
    ipc = ast.parse((_ROOT / "core/browser_channel_ipc.py").read_text())
    assert any(isinstance(node, ast.Call) and ast.unparse(node.func) == "app.add_middleware"
               and node.args and ast.unparse(node.args[0]) == "browser_channel_runtime.AccountOutput"
               for node in ast.walk(ipc))


def test_account_observation_and_link_writes_use_the_decision_writer():
    tree = ast.parse((_ROOT / "core/handlers/browser_account_channel.py").read_text())
    guarded = {"devices._live_observation", "devices._observed_transaction", "devices._scope_write"}
    for call in (node for node in ast.walk(tree) if isinstance(node, ast.Call)):
        name = ast.unparse(call.func)
        if name in guarded:
            assert any(keyword.arg == "guard" for keyword in call.keywords), call.lineno
        assert name not in {"registry.settings_writer", "devices._live_transaction"}, call.lineno


def test_browser_operation_writes_do_not_bypass_the_decision_writer():
    tree = ast.parse((_ROOT / "core/handlers/browser_channel.py").read_text())
    # These functions only reconcile existing custody/turn completion or
    # dispose an exact old request. They cannot create a grant or publish work.
    offline = {"_finish_grants", "_resume_grants", "_cancel_pending", "_remove_connection_requests"}
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for call in (node for node in ast.walk(function) if isinstance(node, ast.Call)):
            if ast.unparse(call.func) == "registry.settings_writer":
                assert function.name in offline, (function.name, call.lineno)
