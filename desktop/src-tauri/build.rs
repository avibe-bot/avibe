fn acceptance_web_inspector() -> bool {
    // The unsigned acceptance job supplies ACCEPTANCE_VERSION and stamps the
    // same version into Tauri's build overlay. Release and TEST RC builds use
    // the same Tauri profile, so its optimization level cannot select this.
    let Ok(version) = std::env::var("ACCEPTANCE_VERSION") else {
        return false;
    };
    let Some(serial) = version
        .split_once('-')
        .and_then(|(_, pre)| pre.strip_prefix("acceptance."))
    else {
        return false;
    };
    if serial.is_empty() || !serial.bytes().all(|byte| byte.is_ascii_digit()) {
        return false;
    }
    std::env::var("TAURI_CONFIG")
        .ok()
        .and_then(|raw| serde_json::from_str::<serde_json::Value>(&raw).ok())
        .is_some_and(|config| config["version"].as_str() == Some(version.as_str()))
}

fn main() {
    println!("cargo:rustc-check-cfg=cfg(acceptance_web_inspector)");
    println!("cargo:rerun-if-env-changed=ACCEPTANCE_VERSION");
    // tauri-build registers TAURI_CONFIG as a rebuild input below.
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("macos") {
        if acceptance_web_inspector() {
            println!("cargo:rustc-cfg=acceptance_web_inspector");
        }
        // main.swift last: it holds the program's top-level code.
        let sources = ["../show-entry/Lifecycle.swift", "../show-entry/main.swift"];
        let out_dir = std::path::PathBuf::from(std::env::var_os("OUT_DIR").expect("build output"));
        let output = out_dir.join("show-entry");
        for source in sources {
            println!("cargo:rerun-if-changed={source}");
        }
        let arch = match std::env::var("CARGO_CFG_TARGET_ARCH").as_deref() {
            Ok("aarch64") => "arm64",
            Ok("x86_64") => "x86_64",
            _ => panic!("unsupported macOS architecture"),
        };
        let status = std::process::Command::new("xcrun")
            .args(["swiftc", "-O", "-target", &format!("{arch}-apple-macosx12.0")])
            .args(sources)
            .arg("-o")
            .arg(&output)
            .status()
            .expect("build macOS Show entry launcher");
        assert!(status.success(), "macOS Show entry launcher compilation failed");

        let voice_src = "src/macos_voice_capture.m";
        println!("cargo:rerun-if-changed={voice_src}");
        let voice_obj = out_dir.join("macos_voice_capture.o");
        let voice_lib = out_dir.join("libavibe_macos_voice.a");
        let target = format!("{arch}-apple-macosx12.0");
        let clang_status = std::process::Command::new("xcrun")
            .args([
                "clang",
                "-c",
                "-fobjc-arc",
                "-O2",
                "-Wall",
                "-Wextra",
                "-Werror",
                "-target",
                &target,
                "-mmacosx-version-min=12.0",
                voice_src,
                "-o",
            ])
            .arg(&voice_obj)
            .status()
            .expect("compile macOS native voice capture");
        assert!(clang_status.success(), "macOS native voice capture compilation failed");
        let ar_status = std::process::Command::new("xcrun")
            .args(["ar", "rcs"])
            .arg(&voice_lib)
            .arg(&voice_obj)
            .status()
            .expect("archive macOS native voice capture");
        assert!(ar_status.success(), "macOS native voice capture archive failed");
        println!("cargo:rustc-link-search=native={}", out_dir.display());
        println!("cargo:rustc-link-lib=static=avibe_macos_voice");
        for framework in ["AVFoundation", "CoreAudio", "AudioToolbox", "Foundation"] {
            println!("cargo:rustc-link-lib=framework={framework}");
        }
    }
    // Packaging cannot enable the native authentication test peer, including a
    // release profile that happens to retain debug assertions.
    if std::env::var_os("CARGO_FEATURE_APP_LOCK_E2E").is_some() && std::env::var("PROFILE").as_deref() == Ok("release")
    {
        panic!("app-lock-e2e authentication substitutes must never ship in release builds");
    }
    if std::env::var_os("CARGO_FEATURE_SHOW_WINDOW_PROBE").is_some()
        && std::env::var("PROFILE").as_deref() == Ok("release")
    {
        panic!("show-window-probe must never ship in release builds");
    }
    println!("cargo:rerun-if-env-changed=AVIBE_DESKTOP_UPDATER_PUBLIC_KEY");
    // Application commands are ungated by default in Tauri v2: any page loaded in
    // any window could invoke them. Declaring them here makes `tauri-build`
    // generate per-command permissions, so the capability files become the only
    // thing that can hand them out: `bootstrap.json` gives the bootstrap
    // commands only to the shell's own local page, `pet.json` gives the pet
    // commands only to the pet window, `main-pet-bind.json` gives the
    // Workbench `pet_bind` alone, and `main-computer-use.json` gives it the
    // two Computer Use guide actions on macOS, `main-window-focus.json`
    // lets it bring its own window forward, `update-popover.json` lets the
    // update popup fit its own height, and `show-share.json` gives the
    // Workbench and Show app windows the one Show share command.
    let manifest = tauri_build::AppManifest::new().commands(&[
        "app_lock_status",
        "app_lock_set_policy",
        "desktop_client_request",
        "desktop_claim_review",
        "desktop_account_recovery",
        "desktop_read_paste_code",
        "update_popover_fit",
        "bootstrap_status",
        "bootstrap_retry",
        "open_install_docs",
        "open_support_mail",
        "open_app_window",
        "computer_use_enable",
        "computer_use_disable",
        "computer_use_open_permission",
        "desktop_update_panel_ready",
        "desktop_update_state",
        "desktop_update_check",
        "desktop_update_install",
        "desktop_update_skip",
        "desktop_update_prereleases_set",
        "desktop_update_auto_update_set",
        "desktop_update_rollback_dismiss",
        "pet_settings",
        "pet_set_enabled",
        "pet_set_shortcut",
        "pet_reset_shortcuts",
        "pet_set_voice_mode",
        "pet_reset_voice_shortcut",
        "desktop_notifications_state",
        "desktop_notifications_set_enabled",
        "desktop_notifications_authorization",
        "desktop_notifications_open_settings",
        "desktop_update_remote_decline",
        "pet_ready",
        "pet_context_menu",
        "pet_set_expanded",
        "pet_drag",
        "pet_frame_drawn",
        "pet_pointer",
        "pet_settle",
        "pet_hit_regions",
        "pet_set_dismissed",
        "pet_bind",
        "pet_unbind",
        "pet_open",
        "focus_main_window",
        "desktop_show_share",
        "desktop_show_install",
        "desktop_show_status",
        "desktop_voice_permission",
        "desktop_voice_prepare",
        "desktop_voice_start",
        "desktop_voice_adopt",
        "desktop_voice_stop",
        "desktop_voice_list_devices",
        "desktop_migration_status",
        "desktop_migration_dismiss",
        "desktop_migration_start",
        "desktop_migration_ack_outcome",
    ]);
    let mut attributes = tauri_build::Attributes::new().app_manifest(manifest);
    // tauri-build embeds its Windows application manifest, which binds Common
    // Controls v6, into the app binary only. A test binary that builds a Tauri
    // app then fails to load with STATUS_ENTRYPOINT_NOT_FOUND. The linker embeds
    // a verbatim copy into every binary this package links instead.
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("windows")
        && std::env::var("CARGO_CFG_TARGET_ENV").as_deref() == Ok("msvc")
    {
        let windows_manifest = std::path::Path::new(&std::env::var("CARGO_MANIFEST_DIR").expect("manifest dir"))
            .join("windows-app-manifest.xml");
        println!("cargo:rerun-if-changed={}", windows_manifest.display());
        println!("cargo:rustc-link-arg=/MANIFEST:EMBED");
        println!("cargo:rustc-link-arg=/MANIFESTINPUT:{}", windows_manifest.display());
        attributes = attributes.windows_attributes(tauri_build::WindowsAttributes::new_without_app_manifest());
    }
    tauri_build::try_build(attributes).expect("failed to run tauri-build");
}
