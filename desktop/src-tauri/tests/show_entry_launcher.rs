//! The Mac App launcher's own lifetime rules (#4972), compiled from the same
//! Swift source the shipped launcher is built from. Hermetic: it watches only
//! processes it spawns and never touches LaunchServices or user state.
#![cfg(target_os = "macos")]

use std::{path::Path, process::Command};

#[test]
fn launcher_quits_with_its_host_and_hands_focus_off_once_per_activation() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../show-entry");
    let directory = tempfile::tempdir().expect("temporary directory");
    let binary = directory.path().join("lifecycle-tests");
    let arch = if cfg!(target_arch = "aarch64") {
        "arm64"
    } else {
        "x86_64"
    };
    let compiled = Command::new("xcrun")
        .args([
            "swiftc",
            "-parse-as-library",
            "-target",
            &format!("{arch}-apple-macosx12.0"),
        ])
        .arg(root.join("Lifecycle.swift"))
        .arg(root.join("LifecycleTests.swift"))
        .arg("-o")
        .arg(&binary)
        .status()
        .expect("run swiftc");
    assert!(compiled.success(), "launcher lifecycle tests did not compile");
    let output = Command::new(&binary).output().expect("run lifecycle tests");
    assert!(
        output.status.success(),
        "{}{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
}

fn plist_value(app: &Path, key: &str) -> Option<String> {
    let output = Command::new("/usr/bin/plutil")
        .args(["-extract", key, "raw", "-o", "-"])
        .arg(app.join("Contents/Info.plist"))
        .output()
        .expect("run plutil");
    output
        .status
        .success()
        .then(|| String::from_utf8_lossy(&output.stdout).trim().to_owned())
}

#[test]
fn installer_refreshes_an_outdated_launcher_without_changing_the_entry_or_creating_one() {
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../show-entry");
    let directory = tempfile::tempdir().expect("temporary directory");
    let work = directory.path();
    let launcher = work.join("show-entry");
    let arch = if cfg!(target_arch = "aarch64") {
        "arm64"
    } else {
        "x86_64"
    };
    let compiled = Command::new("xcrun")
        .args(["swiftc", "-O", "-target", &format!("{arch}-apple-macosx12.0")])
        .arg(root.join("Lifecycle.swift"))
        .arg(root.join("main.swift"))
        .arg("-o")
        .arg(&launcher)
        .status()
        .expect("run swiftc");
    assert!(compiled.success(), "launcher did not compile");
    let host = work.join("Host Avibe.app");
    std::fs::create_dir_all(host.join("Contents")).unwrap();
    std::fs::write(
        host.join("Contents/Info.plist"),
        r#"<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict><key>CFBundleIdentifier</key><string>bot.avibe.show-entry.test</string></dict></plist>"#,
    )
    .unwrap();
    let home = work.join("home");
    let install = |destination: &Path, key: &str, refresh: bool| {
        use std::io::Write;
        let request = serde_json::json!({
            "key": key, "title": "Synthetic Show", "hostApplication": host, "destination": destination,
            "icon": null, "failureTitle": "x", "failureBody": "y", "acknowledge": "OK", "refreshOnly": refresh,
        });
        let mut child = Command::new(&launcher)
            .arg("--install")
            .env("HOME", &home)
            .env("CFFIXED_USER_HOME", &home)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null())
            .spawn()
            .expect("run installer");
        child
            .stdin
            .take()
            .unwrap()
            .write_all(request.to_string().as_bytes())
            .unwrap();
        child.wait().unwrap().success()
    };
    let key = "c".repeat(64);
    let entry = work.join("Apps/Synthetic Show.app");
    assert!(install(&entry, &key, false));
    let digest = plist_value(&entry, "AvibeLauncherDigest").expect("new entries record their launcher");
    let verify = |app: &Path| {
        Command::new("/usr/bin/codesign")
            .args(["--verify", "--strict"])
            .arg(app)
            .status()
            .unwrap()
            .success()
    };
    // An entry sealed by an earlier Avibe: same identity, no launcher record.
    assert!(Command::new("/usr/bin/plutil")
        .args(["-remove", "AvibeLauncherDigest"])
        .arg(entry.join("Contents/Info.plist"))
        .status()
        .unwrap()
        .success());
    assert!(Command::new("/usr/bin/codesign")
        .args(["--force", "--sign", "-", "--options", "runtime"])
        .arg(&entry)
        .output()
        .unwrap()
        .status
        .success());
    let icon = std::fs::read(entry.join("Contents/Resources/Show.icns")).unwrap();
    assert!(install(&entry, &key, true));
    assert_eq!(
        plist_value(&entry, "AvibeLauncherDigest").as_deref(),
        Some(digest.as_str())
    );
    assert_eq!(
        plist_value(&entry, "CFBundleIdentifier").as_deref(),
        Some(format!("bot.avibe.show.{key}").as_str())
    );
    assert_eq!(plist_value(&entry, "CFBundleName").as_deref(), Some("Synthetic Show"));
    assert_eq!(std::fs::read(entry.join("Contents/Resources/Show.icns")).unwrap(), icon);
    assert!(verify(&entry));
    // A current entry is left byte-for-byte alone.
    let sealed = std::fs::read(entry.join("Contents/_CodeSignature/CodeResources")).unwrap();
    assert!(install(&entry, &key, true));
    assert_eq!(
        std::fs::read(entry.join("Contents/_CodeSignature/CodeResources")).unwrap(),
        sealed
    );
    // A refresh never creates an entry.
    let missing = work.join("Apps/Removed Show.app");
    assert!(!install(&missing, &"d".repeat(64), true));
    assert!(!missing.exists());
    assert!(std::fs::read_dir(work.join("Apps"))
        .unwrap()
        .flatten()
        .all(|item| !item.file_name().to_string_lossy().starts_with(".show-")));
}
