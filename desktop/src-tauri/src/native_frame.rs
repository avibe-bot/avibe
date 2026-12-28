use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use avibe_runtime_host::window_frame::{clamp_window_frame, WindowFrame};
use tauri::plugin::{Builder, TauriPlugin};
use tauri::{Manager, PhysicalPosition, PhysicalSize, Runtime, Window, WindowEvent};
use tauri_plugin_window_state::{AppHandleExt, StateFlags};

use crate::MAIN_WINDOW;

pub fn state_flags() -> StateFlags {
    StateFlags::POSITION | StateFlags::SIZE | StateFlags::MAXIMIZED
}

pub fn clamp<R: Runtime>(window: &Window<R>) -> tauri::Result<()> {
    if window.is_maximized()? || window.is_fullscreen()? || window.is_minimized()? {
        return Ok(());
    }
    let position = window.outer_position()?;
    let size = window.inner_size()?;
    let frame = WindowFrame {
        x: position.x,
        y: position.y,
        width: size.width,
        height: size.height,
    };
    let scale_factor = window.scale_factor()?;
    let work_areas: Vec<_> = window
        .available_monitors()?
        .into_iter()
        .map(|monitor| {
            // macOS reports each display's pixels at that display's scale and
            // the window's at the window's, so a display at another scale is
            // brought into the window's pixels. Windows and Linux report every
            // display and window on one shared physical desktop.
            let ratio = if cfg!(target_os = "macos") {
                scale_factor / monitor.scale_factor()
            } else {
                1.0
            };
            let scaled = |value: f64| (value * ratio).round();
            let area = monitor.work_area();
            WindowFrame {
                x: scaled(f64::from(area.position.x)) as i32,
                y: scaled(f64::from(area.position.y)) as i32,
                width: scaled(f64::from(area.size.width)) as u32,
                height: scaled(f64::from(area.size.height)) as u32,
            }
        })
        .collect();
    let Some(config) = window
        .config()
        .app
        .windows
        .iter()
        .find(|config| config.label == MAIN_WINDOW)
    else {
        return Ok(());
    };
    let restored = clamp_window_frame(
        frame,
        scale_factor,
        &work_areas,
        (config.min_width.unwrap_or(0.0), config.min_height.unwrap_or(0.0)),
    );
    if restored.width != frame.width || restored.height != frame.height {
        window.set_size(PhysicalSize::new(restored.width, restored.height))?;
    }
    if restored.x != frame.x || restored.y != frame.y {
        window.set_position(PhysicalPosition::new(restored.x, restored.y))?;
    }
    Ok(())
}

/// Controls whether the first creation of `main` (and any background startup
/// remote-instance restoration before the user opens the window) reveals the
/// physical window on screen.
///
/// Login launches suppress the initial show and keep `is_background_startup()`
/// true until the user explicitly opens the window or a terminal startup error
/// reveals it.
#[derive(Clone, Default)]
pub struct InitialMainWindowGate {
    suppress_initial_show: Arc<AtomicBool>,
    stay_hidden_until_revealed: Arc<AtomicBool>,
    closed_to_tray: Arc<AtomicBool>,
}

impl InitialMainWindowGate {
    /// Creates the startup window gate once at the top of `run()`, before any
    /// early open/deep-link event can arrive.
    pub fn new(start_hidden: bool) -> Self {
        Self {
            suppress_initial_show: Arc::new(AtomicBool::new(start_hidden)),
            stay_hidden_until_revealed: Arc::new(AtomicBool::new(start_hidden)),
            closed_to_tray: Arc::new(AtomicBool::new(false)),
        }
    }

    /// Consumes the one-shot initial-hide flag and returns whether `main`
    /// should be shown on `on_window_ready`.
    pub fn should_show_on_ready(&self) -> bool {
        let show = !self.suppress_initial_show.swap(false, Ordering::SeqCst);
        if show {
            self.stay_hidden_until_revealed.store(false, Ordering::SeqCst);
            self.closed_to_tray.store(false, Ordering::SeqCst);
        }
        show
    }

    /// Whether Desktop started hidden at login and has not yet been revealed by
    /// the user or a terminal error.
    pub fn is_background_startup(&self) -> bool {
        self.stay_hidden_until_revealed.load(Ordering::SeqCst)
    }

    /// Whether the physical `main` window should remain hidden during
    /// background transitions (initial hidden login startup, or after the user
    /// closed `main` to the tray).
    pub fn should_stay_hidden(&self) -> bool {
        self.stay_hidden_until_revealed.load(Ordering::SeqCst) || self.closed_to_tray.load(Ordering::SeqCst)
    }

    /// Records that the user explicitly closed `main` to the tray so an
    /// in-flight restore or switch does not pop the hidden window back open.
    pub fn mark_closed_to_tray(&self) {
        self.closed_to_tray.store(true, Ordering::SeqCst);
    }

    /// Marks the main window as revealed so later transitions (such as
    /// remote-instance switches or late `on_window_ready` after an early open)
    /// show and focus normally.
    pub fn mark_revealed(&self) {
        self.suppress_initial_show.store(false, Ordering::SeqCst);
        self.stay_hidden_until_revealed.store(false, Ordering::SeqCst);
        self.closed_to_tray.store(false, Ordering::SeqCst);
    }
}

pub fn init<R: Runtime>() -> TauriPlugin<R> {
    Builder::new("native-frame")
        .on_window_ready(|window| {
            if window.label() != MAIN_WINDOW {
                return;
            }
            let _ = clamp(&window);
            let show = window
                .try_state::<InitialMainWindowGate>()
                .is_none_or(|gate| gate.should_show_on_ready());
            if show {
                let _ = window.show();
            }
            let generation = Arc::new(AtomicU64::new(0));
            let app = window.app_handle().clone();
            window.on_window_event(move |event| {
                if !matches!(event, WindowEvent::Moved(_) | WindowEvent::Resized(_)) {
                    return;
                }
                let observed = generation.fetch_add(1, Ordering::SeqCst) + 1;
                let generation = generation.clone();
                let app = app.clone();
                tauri::async_runtime::spawn(async move {
                    tokio::time::sleep(Duration::from_millis(400)).await;
                    if generation.load(Ordering::SeqCst) != observed {
                        return;
                    }
                    let save_app = app.clone();
                    let _ = app.run_on_main_thread(move || {
                        if generation.load(Ordering::SeqCst) == observed {
                            let _ = save_app.save_window_state(state_flags());
                        }
                    });
                });
            });
        })
        .build()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn initial_main_window_gate_hides_only_the_first_ready_on_login_launch() {
        let login_gate = InitialMainWindowGate::new(true);
        assert!(login_gate.is_background_startup());
        assert!(!login_gate.should_show_on_ready());
        // Remains in background startup for automatic instance restore until revealed.
        assert!(login_gate.is_background_startup());
        login_gate.mark_revealed();
        assert!(!login_gate.is_background_startup());
        assert!(login_gate.should_show_on_ready());

        // An early user open arriving before `on_window_ready` clears the initial hide.
        let early_open_gate = InitialMainWindowGate::new(true);
        early_open_gate.mark_revealed();
        assert!(!early_open_gate.is_background_startup());
        assert!(early_open_gate.should_show_on_ready());

        let manual_gate = InitialMainWindowGate::new(false);
        assert!(!manual_gate.is_background_startup());
        assert!(manual_gate.should_show_on_ready());
        assert!(!manual_gate.is_background_startup());
    }
}
