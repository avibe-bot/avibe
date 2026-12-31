"""Windows: what reaches `vibe send` when each real program pipes a Chinese answer to it through its own shell.

    python drive.py codex|claude|opencode OUT_DIR

The program and its shell are real; the model is a stand-in that first asks which shell this is and then speaks, in each form a model may
write. `vibe` is a small program that keeps what it was given, byte for byte.
"""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

PROGRAM, OUT = sys.argv[1], Path(sys.argv[2]).resolve()
OUT.mkdir(parents=True, exist_ok=True)
PORT = 29700
WORDS = "第一行：你好，世界\n第二行：「引号」和 $HOME、100%\n第三行：Ünïcödé 👍"
ASK = {
    "probe": "echo BASH=$BASH_VERSION PS=$($PSVersionTable.PSVersion) ENC=$($OutputEncoding.WebName)",
    # A model writes what the prompt shows (a here-document), or what it knows of PowerShell.
    "heredoc": f"vibe send heredoc <<'MSG_END'\n{WORDS}\nMSG_END",
    "pipe": f"@'\n{WORDS}\n'@ | vibe send pipe",
    "pipe_utf8": f"$OutputEncoding = [Text.UTF8Encoding]::new($false); @'\n{WORDS}\n'@ | vibe send pipe_utf8",
    "shown": f"$OutputEncoding = [Text.UTF8Encoding]::new(); @'\n{WORDS}\n'@ | vibe send shown",  # As the prompt will show it.
    "file": f"Set-Content -Path words.txt -Encoding utf8 -Value @'\n{WORDS}\n'@; vibe send file --text-file words.txt",
}
ORDER = list(ASK)
seen = []


def next_step(done):
    return (ORDER[done], ASK[ORDER[done]]) if done < len(ORDER) else (None, None)


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, kind="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def stream(self, events):
        self.reply("".join(f"event: {each['type']}\ndata: {json.dumps(each)}\n\n" for each in events).encode(), "text/event-stream")

    def do_GET(self):
        self.reply(b'{"models": [], "data": []}')

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        path = self.path.split("?")[0]
        if path.endswith("/responses"):
            return self.for_codex(body)
        if path.endswith("/messages"):
            return self.for_claude(body)
        self.reply(b'{"input_tokens": 9}')

    def for_codex(self, body):
        items = body["input"]
        done = [item for item in items if item.get("type") in ("function_call_output", "custom_tool_call_output")]
        note(done and done[-1].get("output"), len(done))
        name, command = next_step(len(done))
        n = len(seen)
        tools = {tool.get("name") or tool.get("type") for tool in body.get("tools") or ()}
        if command:
            tool = next((each for each in ("exec_command", "shell_command", "shell") if each in tools), "shell_command")
            item = {"type": "function_call", "id": f"fc_{n}", "call_id": f"call_{n}", "name": tool,
                    "arguments": json.dumps({"cmd": command} if tool == "exec_command" else {"command": command if tool == "shell_command" else ["powershell.exe", "-Command", command]})}
        else:
            item = {"type": "message", "id": f"msg_{n}", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "{}", "annotations": []}]}
        print("tools", sorted(tools) if not done else "", "->", name, flush=True)
        head = {"id": f"resp_{n}", "object": "response", "model": body.get("model"), "output": []}
        self.stream([{"type": "response.created", "response": {**head, "status": "in_progress"}}, {"type": "response.output_item.added", "output_index": 0, "item": item},
                     {"type": "response.output_item.done", "output_index": 0, "item": item},
                     {"type": "response.completed", "response": {**head, "status": "completed", "output": [item], "usage": {"input_tokens": 9, "output_tokens": 9, "total_tokens": 18}}}])

    def for_claude(self, body):
        results = [block for message in body["messages"] if isinstance(message["content"], list) for block in message["content"] if block.get("type") == "tool_result"]
        tools = {tool["name"]: tool for tool in body.get("tools") or () if "name" in tool}
        shell = next((tools[name] for name in ("PowerShell", "powershell", "Bash", "bash", "shell") if name in tools), None)
        if results and shell:
            note(results[-1].get("content"), len(results))
        name, command = next_step(len(results)) if shell else (None, None)
        print("tools", sorted(tools) if not results else "", "->", name, flush=True)
        part = {"type": "tool_use", "id": f"toolu_{len(seen)}_{time.time_ns()}", "name": shell["name"], "input": {"command": command, "description": "speak"}} if command else {"type": "text", "text": "{}"}
        head = {"id": f"msg_{time.time_ns()}", "type": "message", "role": "assistant", "model": body["model"], "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 9, "output_tokens": 1}}
        stop = "tool_use" if command else "end_turn"
        if not body.get("stream"):
            return self.reply(json.dumps({**head, "content": [part], "stop_reason": stop}).encode())
        delta = {"type": "input_json_delta", "partial_json": json.dumps(part["input"])} if command else {"type": "text_delta", "text": part["text"]}
        self.stream([{"type": "message_start", "message": head}, {"type": "content_block_start", "index": 0, "content_block": {**part, **({"input": {}} if command else {"text": ""})}},
                     {"type": "content_block_delta", "index": 0, "delta": delta}, {"type": "content_block_stop", "index": 0},
                     {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 8}}, {"type": "message_stop"}])


def note(output, count):
    if count > len(seen):
        seen.append(output)
        print(f"   {ORDER[count - 1]}: {json.dumps(output, ensure_ascii=True)[:500]}", flush=True)


def main():
    threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", PORT), Provider).serve_forever, daemon=True).start()
    home, work = OUT / "home", OUT / "work"
    for folder in (home, work):
        folder.mkdir(exist_ok=True)
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "VIBE_KEEPS": str(OUT), "NO_PROXY": "127.0.0.1", "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{PORT}",
           "ANTHROPIC_API_KEY": "stand-in", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "STANDIN_KEY": "x"}
    if PROGRAM == "codex":
        (home / ".codex").mkdir(exist_ok=True)
        (home / ".codex/config.toml").write_text(f'model = "gpt-5.5"\nmodel_provider = "standin"\n[model_providers.standin]\nname = "Stand-in"\n'
                                                 f'base_url = "http://127.0.0.1:{PORT}/v1"\nwire_api = "responses"\nenv_key = "STANDIN_KEY"\nsupports_websockets = false\n', encoding="utf-8")
        env["CODEX_HOME"] = str(home / ".codex")
        command = ["codex", "exec", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox", "Say it."]
    elif PROGRAM == "claude":
        command = ["claude", "-p", "Say it.", "--dangerously-skip-permissions", "--model", "claude-sonnet-4-6"]
    else:
        (work / "opencode.json").write_text(json.dumps({"$schema": "https://opencode.ai/config.json", "permission": "allow", "provider": {"anthropic": {
            "options": {"baseURL": f"http://127.0.0.1:{PORT}/v1", "apiKey": "stand-in"}}}, "model": "anthropic/claude-sonnet-4-6"}), encoding="utf-8")
        command = ["opencode", "run", "Say it."]
    command[0] = shutil.which(command[0]) or command[0]
    print("==", PROGRAM, subprocess.run([command[0], "--version"], capture_output=True, text=True, env=env).stdout.strip(), command[0], flush=True)
    done = subprocess.run(command, cwd=work, env=env, capture_output=True, timeout=400, stdin=subprocess.DEVNULL)
    print("exit", done.returncode, done.stdout[-600:], done.stderr[-900:], flush=True)
    for name in ORDER[1:]:
        kept = OUT / f"{name}.bin"
        got = kept.read_bytes() if kept.exists() else None
        for encoding in ("utf-8-sig", "utf-16"):
            try:
                text = got.decode(encoding).replace("\r\n", "\n").strip("\n") if got is not None else None
                break
            except UnicodeDecodeError:
                text = "NOT DECODABLE"
        verdict = "never came" if got is None else "WHOLE" if text == WORDS else "BROKEN"
        print(f"RESULT {PROGRAM} {name}: {verdict} {base64.b16encode((got or b'')[:60]).decode()} {ascii(text)[:200]}", flush=True)


main()
