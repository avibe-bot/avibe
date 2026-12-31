//! Deterministic native fake-Claude CLI stub for cross-platform `DSMOKE-003`.
//!
//! Used exclusively as `agents.claude.cli_path` in the isolated smoke runtime
//! so `claude_agent_sdk` spawns a real native executable on both macOS and
//! Windows while never making external network requests.

use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    io::{BufRead, Write},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    time::SystemTime,
};

const CONTROLLED_AGENT_ERROR: &str = "SMOKE_CONTROLLED_AGENT_ERROR";

fn sha256_prefix8(input: &str) -> String {
    let digest = Sha256::digest(input.as_bytes());
    digest.iter().take(4).map(|b| format!("{b:02x}")).collect()
}

fn extract_probe_token(user_text: &str) -> String {
    if let Some(start) = user_text.find("SMOKE_PROBE_") {
        let rest = &user_text[start..];
        let end = rest
            .char_indices()
            .find(|&(_, ch)| !(ch.is_ascii_alphanumeric() || matches!(ch, '_' | ':' | '-')))
            .map(|(idx, _)| idx)
            .unwrap_or(rest.len());
        return rest[..end].to_owned();
    }
    user_text.trim().to_owned()
}

fn expected_agent_reply(turn_seq: u64, prompt: &str) -> String {
    let token = extract_probe_token(prompt);
    let digest = sha256_prefix8(&token);
    format!("SMOKE_AGENT_REPLY::turn-{turn_seq}::{digest}")
}

/// As a real Claude speaks: with `vibe send`, from its own shell. What is left for the final message is an empty closing slip.
/// On Windows an ordinary chat still answers in its final message (``storage/turn_speech.py``).
fn say(state_dir: &Path, words: &str) -> String {
    if cfg!(windows) {
        return words.to_owned();
    }
    let vibe: Vec<String> = std::env::var("AVIBE_FAKE_CLAUDE_VIBE")
        .ok()
        .and_then(|raw| serde_json::from_str(&raw).ok())
        .unwrap_or_default();
    let session = std::env::var("AVIBE_SESSION_ID").unwrap_or_default();
    let sent = vibe
        .split_first()
        .ok_or_else(|| "AVIBE_FAKE_CLAUDE_VIBE is not set".to_owned())
        .and_then(|(program, args)| {
            let mut child = Command::new(program)
                .args(args)
                .args(["send", session.as_str()])
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped())
                .spawn()
                .map_err(|error| error.to_string())?;
            if let Some(mut stdin) = child.stdin.take() {
                stdin.write_all(words.as_bytes()).map_err(|error| error.to_string())?;
            }
            child.wait_with_output().map_err(|error| error.to_string())
        });
    let _ = std::fs::write(state_dir.join("send.log"), format!("{sent:?}"));
    "{}".to_owned()
}

fn emit_line(payload: &Value) {
    let mut out = std::io::stdout().lock();
    let _ = serde_json::to_writer(&mut out, payload);
    let _ = out.write_all(b"\n");
    let _ = out.flush();
}

fn read_mode(state_dir: &Path) -> String {
    let path = state_dir.join("mode.json");
    let Ok(raw) = std::fs::read_to_string(path) else {
        return "reply".to_owned();
    };
    let Ok(val) = serde_json::from_str::<Value>(&raw) else {
        return "reply".to_owned();
    };
    match val["mode"].as_str().map(|s| s.trim().to_ascii_lowercase()).as_deref() {
        Some("error") => "error".to_owned(),
        _ => "reply".to_owned(),
    }
}

fn next_turn_seq(state_dir: &Path) -> u64 {
    let _ = std::fs::create_dir_all(state_dir);
    let path = state_dir.join("turns.json");
    let prev = std::fs::read_to_string(&path)
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .and_then(|v| v["seq"].as_u64())
        .unwrap_or(0);
    let next = prev + 1;
    let _ = std::fs::write(&path, json!({ "seq": next }).to_string());
    next
}

fn extract_user_text(message: &Value) -> String {
    let content = &message["content"];
    if let Some(text) = content.as_str() {
        return text.to_owned();
    }
    if let Some(items) = content.as_array() {
        let mut parts = Vec::new();
        for item in items {
            if item["type"].as_str() == Some("text") {
                if let Some(text) = item["text"].as_str() {
                    parts.push(text.to_owned());
                }
            }
        }
        return parts.join("\n");
    }
    String::new()
}

fn main() {
    if std::env::args().skip(1).any(|a| a == "--version" || a == "-v") {
        println!("2.1.100 (Claude Code)");
        return;
    }

    let state_dir = match std::env::var_os("AVIBE_FAKE_CLAUDE_STATE_DIR") {
        Some(dir) => PathBuf::from(dir),
        None => std::process::exit(2),
    };
    let pid = std::process::id();
    let now_nanos = SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let session_id = format!("fake-claude-{:012x}", (now_nanos ^ u128::from(pid)) & 0xffff_ffff_ffff);
    let cwd = std::env::current_dir()
        .map(|p| p.to_string_lossy().into_owned())
        .unwrap_or_default();
    let mut initialized = false;
    let mut uuid_seq: u64 = 0;

    let stdin = std::io::stdin();
    for line in stdin.lock().lines().map_while(Result::ok) {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let Ok(frame) = serde_json::from_str::<Value>(trimmed) else {
            continue;
        };
        let Some(msg_type) = frame["type"].as_str() else {
            continue;
        };
        if msg_type == "control_request" {
            let req_id = frame["request_id"].as_str().unwrap_or_default();
            let subtype = frame["request"]["subtype"].as_str().unwrap_or_default();
            emit_line(&json!({
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": req_id,
                    "response": {
                        "commands": [],
                        "output_style": "default",
                        "available_output_styles": ["default"],
                    },
                },
            }));
            if subtype == "initialize" && !initialized {
                initialized = true;
                emit_line(&json!({
                    "type": "system",
                    "subtype": "init",
                    "session_id": session_id,
                    "cwd": cwd,
                    "model": "claude-smoke",
                    "tools": [],
                }));
            }
            continue;
        }
        if msg_type == "user" {
            if !initialized {
                initialized = true;
                emit_line(&json!({
                    "type": "system",
                    "subtype": "init",
                    "session_id": session_id,
                    "cwd": cwd,
                    "model": "claude-smoke",
                    "tools": [],
                }));
            }
            let user_text = extract_user_text(&frame["message"]);
            let mode = read_mode(&state_dir);
            if mode == "error" {
                uuid_seq += 1;
                emit_line(&json!({
                    "type": "result",
                    "subtype": "error_during_execution",
                    "is_error": true,
                    "duration_ms": 5,
                    "duration_api_ms": 5,
                    "num_turns": 1,
                    "session_id": session_id,
                    "result": CONTROLLED_AGENT_ERROR,
                    "uuid": format!("res-{pid}-{uuid_seq}"),
                }));
                continue;
            }
            let seq = next_turn_seq(&state_dir);
            let final_text = say(&state_dir, &expected_agent_reply(seq, &user_text));
            uuid_seq += 1;
            let msg_id = format!("msg-{pid}-{uuid_seq}");
            let ast_uuid = format!("ast-{pid}-{uuid_seq}");
            uuid_seq += 1;
            let res_uuid = format!("res-{pid}-{uuid_seq}");
            emit_line(&json!({
                "type": "assistant",
                "message": {
                    "id": msg_id,
                    "role": "assistant",
                    "model": "claude-smoke",
                    "content": [{ "type": "text", "text": final_text }],
                },
                "session_id": session_id,
                "uuid": ast_uuid,
            }));
            emit_line(&json!({
                "type": "result",
                "subtype": "success",
                "is_error": false,
                "duration_ms": 5,
                "duration_api_ms": 5,
                "num_turns": 1,
                "session_id": session_id,
                "result": final_text,
                "uuid": res_uuid,
            }));
        }
    }
}
