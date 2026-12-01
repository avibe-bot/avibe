"""Observation-only archive instrumentation for the frozen 872d3f9b diagnosis.

No branch or return value is changed. JavaScript observations use a fixture IPC
command, never a navigation, and contain only lifecycle stages/numeric tokens.
"""

import hashlib
import json
from pathlib import Path


OBSERVER = r"""
(() => {
  if (window.self !== window.top) return;
  const name = 'avibe:desktop-present';
  const listeners = new Set();
  let sequence = 0;
  const report = (stage, extra = {}) => {
    window.__TAURI_INTERNALS__.invoke('fixture_show_observe', {
      observation: { stage, sequence: ++sequence, ...extra }
    }).catch(() => {});
  };
  const add = window.addEventListener;
  window.addEventListener = function(type, listener, options) {
    const result = add.call(this, type, listener, options);
    if (type === name) {
      listeners.add(listener);
      report('listener_added', { count: listeners.size });
    }
    return result;
  };
  const remove = window.removeEventListener;
  window.removeEventListener = function(type, listener, options) {
    const result = remove.call(this, type, listener, options);
    if (type === name) {
      listeners.delete(listener);
      report('listener_removed', { count: listeners.size });
    }
    return result;
  };
  const dispatch = window.dispatchEvent;
  window.dispatchEvent = function(event) {
    if (event.type !== name) return dispatch.call(this, event);
    const detail = event.detail || {};
    const fields = { count: listeners.size, token: detail.presentationToken,
      resumeShow: detail.resumeShow === true,
      recoveryVisible: document.body?.innerText.includes('fixture-recovery') === true };
    report('event_enter', fields);
    const result = dispatch.call(this, event);
    report('event_return', { ...fields, consumed: event.defaultPrevented });
    return result;
  };
  add.call(window, 'click', event => {
    const text = event.target.closest?.('button')?.textContent;
    if (text === 'I have saved these codes') report('saved_codes_click');
  }, true);
})();
"""


def observe_archive(source: Path):
    native = source / "desktop/src-tauri/src/instance_client.rs"
    example = source / "desktop/src-tauri/examples/instance_client_probe.rs"
    store = source / "desktop/src-tauri/src/instance_store.rs"
    manifest = source / "desktop/src-tauri/build.rs"
    capability = source / "desktop/src-tauri/capabilities/main-instance-client.json"
    paths = (native, example, store, manifest, capability)
    before = {str(p.relative_to(source)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    # The application manifest denies unknown commands. Permit only the new
    # observation sink, only for the same private Account fixture receivers.
    text = manifest.read_text()
    old = '        "desktop_client_request",'
    assert text.count(old) == 1
    manifest.write_text(text.replace(old, old + '\n        "fixture_show_observe",'))
    config = json.loads(capability.read_text())
    config["permissions"].append("allow-fixture-show-observe")
    capability.write_text(json.dumps(config, indent=2) + "\n")
    text = native.read_text()
    old = 'fn failure(_: impl std::fmt::Display) -> ClientError {\n'
    assert text.count(old) == 1
    text = text.replace(old, '''#[track_caller]
fn failure(error: impl std::fmt::Display) -> ClientError {
    let location = std::panic::Location::caller();
    println!("{}", serde_json::json!({"event":"diagnostic_window_error",
        "line":location.line(),"detail":error.to_string()}));
''')
    old = '.initialization_script(script)\n'
    assert text.count(old) == 1
    text = text.replace(old, old + '.initialization_script(r###"' + OBSERVER + '"###)\n')
    old = '    let Some((view, token, locale)) = presentation_destination(destination) else {\n'
    assert text.count(old) == 1
    text = text.replace(old, '''    if destination.scheme() == "avibe" && destination.host_str() == Some("desktop") {
        println!("{}", serde_json::json!({"event":"diagnostic_approval_arrived","label":label,
            "token":destination.query_pairs().find(|(key,_)|key=="native_request").map(|(_,value)|value.into_owned())}));
    }
''' + old)
    old = '            account.show_departure = Some(receipt);\n'
    assert text.count(old) == 1
    text = text.replace(old, '''            println!("{}",serde_json::json!({"event":"diagnostic_approval_accepted",
                "label":label,"token":attempt.token(),"serial":receipt.serial,"owner":receipt.owner}));
''' + old)
    start = text.index("    async fn replace_local(")
    end = text.index("    fn local_url(", start)
    part = text[start:end]
    for needle, phase in (
        ("                let candidate = self.build_candidate(", "build_candidate"),
        ("                if let Some(retired) = self.retire_current().await? {", "retire_current"),
        ("                    self.close_account().await?;", "close_account"),
        ("                    self.show(epoch.clone(), &candidate, &url).await?;", "reveal_candidate"),
        ("                views.runtime = runtime;", "publish_runtime"),
    ):
        assert part.count(needle) == 1
        part = part.replace(needle, '                println!("{}",serde_json::json!({"event":"diagnostic_replace_phase","phase":"' + phase + '"}));\n' + needle)
    text = text[:start] + part + text[end:]
    native.write_text(text)

    text = example.read_text()
    text += '''
#[tauri::command]
fn fixture_show_observe(window: tauri::Webview, observation: serde_json::Value) {
    emit(serde_json::json!({"event":"diagnostic_react","label":window.label(),"observation":observation}));
}
'''
    old = 'tauri::generate_handler![desktop_client_request]'
    assert text.count(old) == 1
    text = text.replace(old, 'tauri::generate_handler![desktop_client_request, fixture_show_observe]')
    old = 'if invoke.message.command() == "desktop_client_request" {'
    assert text.count(old) == 1
    text = text.replace(old, 'if matches!(invoke.message.command(), "desktop_client_request" | "fixture_show_observe") {')
    example.write_text(text)

    text = store.read_text()
    for operation in ("erase_completed", "destroy_completed"):
        old = f"    let {'erased' if operation == 'erase_completed' else 'destroyed'} = {operation}(window);"
        assert text.count(old) == 1
        variable = "erased" if operation == "erase_completed" else "destroyed"
        text = text.replace(old, old + '''
    println!("{}",serde_json::json!({"event":"diagnostic_store_result","label":window.label(),
        "operation":"''' + operation + '","error":' + variable + '.as_ref().err()}));')
    store.write_text(text)
    return {
        "observer_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "before": before,
        "after": {str(p.relative_to(source)): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths},
        "limits": "Observation only; no altered admission, waits, cleanup or result. No credential/cookie/body logging.",
    }
