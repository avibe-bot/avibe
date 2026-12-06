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
