//! Guards for the macOS notarization preflight contract.
//!
//! The bundle is accepted by Apple's notary service only when it is signed
//! with Developer ID, the hardened runtime is enabled, and the entitlements
//! cover what WKWebView needs. These facts live in configuration files that
//! compile-time tooling does not fully validate, so each is asserted here as
//! an invariant rather than left to review vigilance.

use std::path::{Path, PathBuf};

use serde_json::Value;

fn crate_dir() -> &'static Path {
    Path::new(env!("CARGO_MANIFEST_DIR"))
}

fn read_to_string(path: &Path) -> String {
    std::fs::read_to_string(path).unwrap_or_else(|error| panic!("{} is readable: {error}", path.display()))
}

fn config() -> Value {
    serde_json::from_str(&read_to_string(&crate_dir().join("tauri.conf.json")))
        .unwrap_or_else(|error| panic!("tauri.conf.json is valid JSON: {error}"))
}

fn entitlements_path() -> PathBuf {
    let path = crate_dir().join("Entitlements.plist");
    assert!(path.is_file(), "Entitlements.plist exists next to tauri.conf.json");
    path
}

#[test]
fn the_macos_bundle_declares_the_hardened_runtime_and_entitlements() {
    let binding = config();
    let macos = binding["bundle"]["macOS"]
        .as_object()
        .expect("bundle.macOS is configured");
    // Explicit, not inherited from tooling defaults: a future Tauri default
    // flip must be a deliberate decision, not a silent behavior change.
    assert_eq!(
        macos["hardenedRuntime"],
        Value::Bool(true),
        "hardened runtime must be explicitly enabled for notarization"
    );
    assert_eq!(
        macos["entitlements"],
        Value::String("Entitlements.plist".into()),
        "the bundle must sign with the checked-in entitlements"
    );
}

/// `<key>` names in a plist, ignoring XML comments so explanatory prose can
/// never satisfy or break an assertion.
fn plist_keys(plist: &str) -> Vec<String> {
    let mut body = String::new();
    let mut rest = plist;
    while let Some(start) = rest.find("<!--") {
        body.push_str(&rest[..start]);
        rest = rest[start..].split_once("-->").map_or("", |(_, tail)| tail);
    }
    body.push_str(rest);
    body.split("<key>")
        .skip(1)
        .filter_map(|chunk| chunk.split_once("</key>").map(|(key, _)| key.trim().to_owned()))
        .collect()
}

#[test]
fn entitlements_grant_only_microphone_input() {
    let keys = plist_keys(&read_to_string(&entitlements_path()));
    // WKWebView's JavaScript engine JITs inside WebKit-owned helper
    // processes; the embedding Tauri process itself needs no
    // executable-memory exception, and the notary does not require one.
    // Granting it would weaken the hardened runtime for the whole process.
    //
    // The single allowed entitlement is audio input: Workbench voice input
    // records through getUserMedia, and under the hardened runtime macOS
    // denies that capture unless the app holds it. Any further addition must
    // come with evidence that the app process itself needs it.
    assert_eq!(
        keys,
        vec!["com.apple.security.device.audio-input".to_owned()],
        "entitlements must grant exactly audio input; in particular no executable-memory exception"
    );
}

#[test]
fn the_bundle_declares_why_it_uses_the_microphone() {
    // Tauri merges `Info.plist` next to tauri.conf.json into the bundle's
    // generated one. Without this usage description macOS denies microphone
    // access outright — no prompt — so the Workbench's getUserMedia fails.
    let path = crate_dir().join("Info.plist");
    let plist = read_to_string(&path);
    let keys = plist_keys(&plist);
    assert_eq!(
        keys.iter()
            .filter(|key| key.ends_with("UsageDescription"))
            .collect::<Vec<_>>(),
        vec!["NSMicrophoneUsageDescription", "NSLocalNetworkUsageDescription"],
        "the microphone and the local network are the only privacy usages the bundle declares"
    );
    // Besides it, the plist carries exactly the "Ask Vibey" Service that
    // receives explicitly selected text, URLs and files, and the transport
    // exception for the Vault sandbox's host, and nothing else. An exception
    // for every host (`NSAllowsArbitraryLoads`) must never join it.
    assert_eq!(
        keys,
        [
            "CFBundleLocalizations",
            "NSServices",
            "NSMenuItem",
            "default",
            "NSMessage",
            "NSPortName",
            "NSSendTypes",
            "NSMicrophoneUsageDescription",
            "NSLocalNetworkUsageDescription",
            "NSAppTransportSecurity",
            "NSExceptionDomains",
            "sandbox.avibe.bot",
            "NSExceptionAllowsInsecureHTTPLoads"
        ]
        .map(str::to_owned)
        .to_vec(),
        "Info.plist carries only its localizations, the Ask Vibey Service, its two usage descriptions and \
         the transport exception for the one host whose page the app serves itself (`vault_page.rs`)"
    );
    let description = plist
        .split_once("<key>NSMicrophoneUsageDescription</key>")
        .and_then(|(_, tail)| tail.split_once("<string>"))
        .and_then(|(_, tail)| tail.split_once("</string>"))
        .map(|(value, _)| value.trim())
        .unwrap_or_default();
    assert!(!description.is_empty(), "the microphone usage description is non-empty");
}

/// The direct path dials another computer's instance on the same network.
/// macOS then asks for Local Network access and shows the bundle's
/// sentence for it: the iPhone App's own, in English and Simplified Chinese.
#[test]
fn the_bundle_says_why_it_uses_the_local_network_in_the_iphone_apps_words() {
    const KEY: &str = "NSLocalNetworkUsageDescription";
    let catalog: Value = serde_json::from_str(&read_to_string(
        &crate_dir().join("../../ios/Avibe/Resources/InfoPlist.xcstrings"),
    ))
    .expect("the iPhone App's catalog is JSON");
    let iphone = |language: &str| {
        catalog["strings"][KEY]["localizations"][language]["stringUnit"]["value"]
            .as_str()
            .unwrap_or_else(|| panic!("the iPhone App's {language} sentence"))
            .to_owned()
    };
    let (english, chinese) = (iphone("en"), iphone("zh-Hans"));
    assert!(!english.is_empty() && !chinese.is_empty() && english != chinese);

    // The plist's own value is what a system in any other language shows.
    let plist = read_to_string(&crate_dir().join("Info.plist"));
    assert_eq!(plist_string_after(&plist, KEY), english);
    // Each localization of the bundle carries the sentence under the key.
    for (language, sentence) in [("en", &english), ("zh-Hans", &chinese)] {
        let strings = read_to_string(&crate_dir().join(format!("macos/{language}.lproj/InfoPlist.strings")));
        let entries: Vec<&str> = strings.lines().filter(|line| line.starts_with('"')).collect();
        assert_eq!(entries, [format!("\"{KEY}\" = \"{sentence}\";")], "{language}");
    }
}

#[test]
fn the_dmg_script_never_re_signs_an_identity_signed_app() {
    let script = read_to_string(&crate_dir().join("..").join("scripts").join("create-macos-dmg.sh"));
    // The guard must bind to executable logic, not comment prose. The
    // ad-hoc re-sign may only run inside the branch whose `if` condition
    // tests the ad-hoc/absent signature markers; stripping that condition
    // to re-sign unconditionally must fail this test even with every
    // comment left intact.
    let if_line = script
        .lines()
        .find(|line| {
            let trimmed = line.trim_start();
            trimmed.starts_with("if ") && (trimmed.contains("adhoc") || trimmed.contains("signature"))
        })
        .expect("the script branches on signature state before re-signing");
    assert!(
        if_line.contains("adhoc") && if_line.contains("identity"),
        "the branch condition must test the ad-hoc/absent markers: {if_line}"
    );
    let if_offset = script.find(if_line.trim()).expect("if line offset");
    let helper_sign = script
        .find("\"$staging/Avibe.app/Contents/Helpers/cua-driver\"")
        .expect("the script signs the nested helper explicitly");
    let app_sign = script
        .rfind("\"$staging/Avibe.app\"")
        .expect("the script signs the outer app explicitly");
    assert!(
        if_offset < helper_sign && helper_sign < app_sign,
        "the ad-hoc branch must sign nested code before the outer app"
    );
    assert_eq!(
        script.matches("--sign ").count(),
        2,
        "only the helper and outer app are signed, both inside the ad-hoc branch"
    );
    assert_eq!(
        script
            .matches("--preserve-metadata=identifier,entitlements,flags,runtime")
            .count(),
        2,
        "both ad-hoc signatures preserve the existing security metadata"
    );
    assert!(
        !script.contains("--deep --sign"),
        "--deep selects nested code only for verification, never for signing"
    );
}

fn plist_string_after(plist: &str, key: &str) -> String {
    plist
        .split_once(&format!("<key>{key}</key>"))
        .and_then(|(_, tail)| tail.split_once("<string>"))
        .and_then(|(_, tail)| tail.split_once("</string>"))
        .map(|(value, _)| value.trim().to_owned())
        .unwrap_or_default()
}

#[test]
fn the_service_is_named_ask_vibey_and_localized_for_simplified_chinese() {
    let plist = read_to_string(&crate_dir().join("Info.plist"));
    assert_eq!(plist_string_after(&plist, "default"), "Ask Vibey");
    // The selector the provider implements; the Rust method name must match.
    assert_eq!(plist_string_after(&plist, "NSMessage"), "askVibey");
    let provider = read_to_string(&crate_dir().join("src/macos_services.rs"));
    assert!(provider.contains("#[unsafe(method(askVibey:userData:error:))]"));
    // macOS reads Services menu titles from ServicesMenu.strings, keyed by the
    // NSMenuItem default title, in each localization of the providing bundle.
    let zh = read_to_string(&crate_dir().join("macos/zh-Hans.lproj/ServicesMenu.strings"));
    assert!(zh.contains("\"Ask Vibey\" = \"问 Vibey\";"), "{zh}");
    let en = read_to_string(&crate_dir().join("macos/en.lproj/ServicesMenu.strings"));
    assert!(en.contains("\"Ask Vibey\" = \"Ask Vibey\";"), "{en}");
    // English must stay a bundle localization, or an English system would be
    // given the only one present (zh-Hans) for every AppKit and WebKit string.
    let localizations = plist
        .split_once("<key>CFBundleLocalizations</key>")
        .and_then(|(_, tail)| tail.split_once("</array>"))
        .map(|(array, _)| {
            array
                .split("<string>")
                .skip(1)
                .filter_map(|s| s.split_once("</string>"))
                .map(|(v, _)| v.trim().to_owned())
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();
    assert_eq!(localizations, ["en", "zh-Hans"]);
    let files = config()["bundle"]["macOS"]["files"].clone();
    assert_eq!(
        files,
        serde_json::json!({
            "Resources/en.lproj/InfoPlist.strings": "macos/en.lproj/InfoPlist.strings",
            "Resources/en.lproj/ServicesMenu.strings": "macos/en.lproj/ServicesMenu.strings",
            "Resources/zh-Hans.lproj/InfoPlist.strings": "macos/zh-Hans.lproj/InfoPlist.strings",
            "Resources/zh-Hans.lproj/ServicesMenu.strings": "macos/zh-Hans.lproj/ServicesMenu.strings"
        }),
        "the bundle carries exactly the en and zh-Hans Services menu titles and usage sentences"
    );
}
