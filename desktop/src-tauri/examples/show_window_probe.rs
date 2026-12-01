//! Hermetic macOS Show-window launch probe for CI; compiled only under the
//! `show-window-probe` feature (forbidden in release builds).
fn main() {
    #[cfg(target_os = "macos")]
    avibe_desktop_lib::run_show_window_probe();
}
