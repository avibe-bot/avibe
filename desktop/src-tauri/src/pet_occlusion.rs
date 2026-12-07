//! Project the shown Mini's hit regions into the current local Workbench.
//! This is presentation data; it never changes either native window.
use std::{
    cell::RefCell,
    sync::atomic::{AtomicBool, AtomicU64, Ordering},
    time::Duration,
};

use avibe_runtime_host::pet::HitRect;
use serde::Serialize;
use tauri::{AppHandle, Manager, Webview};

use crate::{app_windows::DownloadDocument, instance_client, pet};

pub(crate) const MARKER: &str =
    "if (window.self === window.top) Object.defineProperty(window, '__AVIBE_MINI_OCCLUSION__', {value:1});";

#[derive(Clone, Copy)]
struct ClientFrame {
    // AppKit: global points. Windows: global physical pixels.
    x: f64,
    y: f64,
    width: f64,
    height: f64,
    units_per_point: f64,
}

#[cfg(target_os = "macos")]
fn client_frame(view: &Webview) -> Option<ClientFrame> {
    use objc2::rc::Retained;
    use objc2_app_kit::NSView;

    // with_webview runs synchronously on the main thread in Tauri/Wry. Read
    // actual view bounds, including child/overlay offsets, in AppKit's single
    // screen point space instead of mixing each monitor's backing pixels.
    let (send, receive) = std::sync::mpsc::channel();
    view.with_webview(move |platform| {
        let frame = (|| {
            let view = unsafe { Retained::retain(platform.inner().cast::<NSView>()) }?;
            let window = view.window()?;
            let rect = window.convertRectToScreen(view.convertRect_toView(view.bounds(), None));
            (rect.size.width > 0.0 && rect.size.height > 0.0).then_some(ClientFrame {
                x: rect.origin.x,
                y: -rect.origin.y - rect.size.height, // upper-left, increasing down
                width: rect.size.width,
                height: rect.size.height,
                units_per_point: 1.0,
            })
        })();
        let _ = send.send(frame);
    })
    .ok()?;
    // No waiting across a native callback or holding a lock across the event loop.
    receive.try_recv().ok().flatten()
}

#[cfg(windows)]
fn client_frame(view: &Webview) -> Option<ClientFrame> {
    let window = view.window();
    let scale = window.scale_factor().ok()?;
    if !scale.is_finite() || scale <= 0.0 {
        return None;
    }
    let inner = window.inner_position().ok()?;
    let bounds = view.bounds().ok()?;
    // Win32 origins are already in the same desktop pixel space. Scale
    // the Mini's offsets by *its* DPI, not the Workbench's.
    let offset = bounds.position.to_physical::<f64>(scale);
    let size = bounds.size.to_physical::<f64>(scale);
    (size.width > 0.0 && size.height > 0.0).then_some(ClientFrame {
        x: f64::from(inner.x) + offset.x,
        y: f64::from(inner.y) + offset.y,
        width: size.width,
        height: size.height,
        units_per_point: scale,
    })
}

#[derive(Clone, Debug, PartialEq, Serialize)]
struct Projection {
    width: f64,
    rects: Vec<[f64; 4]>,
}

fn project(receiver: ClientFrame, source: ClientFrame, regions: &[HitRect]) -> Projection {
    let to_local = |value: f64| (value / receiver.units_per_point * 4.0).round() / 4.0;
    let convert = |rect: &HitRect| {
        let unit = source.units_per_point;
        let l = (rect.x * unit).clamp(0.0, source.width) + source.x - receiver.x;
        let t = (rect.y * unit).clamp(0.0, source.height) + source.y - receiver.y;
        let r = ((rect.x + rect.width) * unit).clamp(0.0, source.width) + source.x - receiver.x;
        let b = ((rect.y + rect.height) * unit).clamp(0.0, source.height) + source.y - receiver.y;
        let (l, t) = (to_local(l.max(0.0)), to_local(t.max(0.0)));
        let (r, b) = (to_local(r.min(receiver.width)), to_local(b.min(receiver.height)));
        (r > l && b > t).then_some([l, t, r, b])
    };
    let rects = regions.iter().filter_map(convert).collect::<Vec<_>>();
    Projection {
        width: to_local(receiver.width),
        rects,
    }
}

struct Published {
    document: DownloadDocument,
    runtime: instance_client::AppRuntime,
    origin: String,
    projection: Option<Projection>,
}

thread_local! {
    static LAST: RefCell<Option<Published>> = const { RefCell::new(None) };
}
static QUEUED: AtomicBool = AtomicBool::new(false);
static SEQUENCE: AtomicU64 = AtomicU64::new(0);

pub(crate) fn changed(app: &AppHandle) {
    if QUEUED.swap(true, Ordering::Relaxed) {
        return;
    }
    // Coalesce a window/layout burst. The existing cursor poll is independent
    // and neither feeds this calculation nor changes its cadence.
    let app = app.clone();
    tauri::async_runtime::spawn(async move {
        tokio::time::sleep(Duration::from_millis(16)).await;
        let owner = app.clone();
        if app
            .run_on_main_thread(move || {
                QUEUED.store(false, Ordering::Relaxed);
                publish(&owner);
            })
            .is_err()
        {
            QUEUED.store(false, Ordering::Relaxed);
        }
    });
}

fn publish(app: &AppHandle) {
    let capture = || {
        if !instance_client::local_selected(app) {
            return None;
        }
        let view = instance_client::displayed_webview(app)?;
        let current = view.url().ok()?;
        if current.path().trim_end_matches('/') == "/pet" || !crate::device_description::workbench_route(current.path())
        {
            return None;
        }
        let runtime = instance_client::app_runtime_at(app, view.label(), &current)?;
        let document = DownloadDocument::capture(&view)?;
        let host = view.window();
        let projection = pet::visible_occlusion(app, &current).and_then(|(mini, regions)| {
            if !host.is_visible().ok()? || host.is_minimized().ok()? {
                return None;
            }
            let projection = project(client_frame(&view)?, client_frame(&mini)?, &regions);
            (!projection.rects.is_empty()).then_some(projection)
        });
        let origin = current.origin().ascii_serialization();
        Some((
            view,
            Published {
                document,
                runtime,
                origin,
                projection,
            },
        ))
    };
    let Some((view, update)) = capture() else {
        LAST.with_borrow_mut(|last| *last = None);
        return;
    };
    let same = LAST.with_borrow(|last| {
        last.as_ref().is_some_and(|last| {
            last.document.same(&update.document)
                && last.runtime.same_document(&update.runtime)
                && last.origin == update.origin
                && last.projection == update.projection
        })
    });
    if same {
        return;
    }
    let sequence = SEQUENCE.fetch_add(1, Ordering::Relaxed);
    let origin = serde_json::json!(update.origin);
    let projection = serde_json::json!(update.projection);
    let document = update.document.clone();
    let runtime = update.runtime.clone();
    let receiver = view.clone();
    // Fence even a queued eval across a reload to the *same* trusted origin.
    if view
        .eval_with_callback("window.__AVIBE_APP_DOCUMENT__", move |raw| {
            let Ok(token) = serde_json::from_str::<String>(&raw) else {
                return;
            };
            if !document.current() || !runtime.receipt_current(receiver.app_handle()) {
                return;
            }
            let token = serde_json::json!(token);
            let _ = receiver.eval(format!(
                "if(window.self===window.top && location.origin==={origin} && window.__AVIBE_APP_DOCUMENT__==={token} \
             && window.__AVIBE_MINI_OCCLUSION__===1 && (window.__avibeMiniOcclusion?.sequence??-1)<{sequence}){{\
             window.__avibeMiniOcclusion={{sequence:{sequence},geometry:{projection}}};\
             window.dispatchEvent(new Event('avibe:mini-occlusion'));}}"
            ));
        })
        .is_ok()
    {
        LAST.with_borrow_mut(|last| *last = Some(update));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hit_regions_project_into_the_offset_client_at_its_own_dpi() {
        let receiver = ClientFrame {
            x: -1600.0,
            y: 160.0,
            width: 1200.0,
            height: 1000.0,
            units_per_point: 2.0,
        };
        let mini = ClientFrame {
            x: -790.0,
            y: 740.0,
            width: 500.0,
            height: 600.0,
            units_per_point: 1.0,
        };
        let hit = |x, y, width, height| HitRect {
            x,
            y,
            width,
            height,
            hover: false,
        };
        let result = project(
            receiver,
            mini,
            &[
                hit(100.0, 40.0, 280.0, 100.0),
                hit(200.0, 375.0, 115.0, 115.0),
                hit(420.0, 0.0, 40.0, 20.0),
                hit(0.0, 610.0, 40.0, 20.0),
            ],
        );
        assert_eq!(
            result,
            Projection {
                width: 600.0,
                rects: vec![[455.0, 310.0, 595.0, 360.0], [505.0, 477.5, 562.5, 500.0],]
            }
        );
    }
}
