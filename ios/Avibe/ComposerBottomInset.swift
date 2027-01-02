import CoreGraphics
import Foundation
import WebKit

/// Tracks the top edge of `[data-composer-root]` inside the runtime page's own
/// isolated `WKContentWorld` while a bottom overlay banner is shown, so the
/// banner sits 8 pt above the composer at any height (and with the keyboard
/// up), falling back to the tab-bar clearance (72 pt) whenever no visible
/// composer is present.
enum ComposerBottomInset {
    static let messageHandlerName = "avibeComposerBottomInset"
    static let gap: CGFloat = 8
    /// Matches `AvibeStyle.bottomChromeHeight` without depending on `RootView`
    /// (which is not compiled into `AvibeSheetFixture`).
    static let fallbackChromeHeight: CGFloat = 64
    static let fallbackBottomPadding: CGFloat = fallbackChromeHeight + gap
    /// Keeps the banner clear of the top bar even if a composer grows very tall.
    static let topReserve: CGFloat = 140
    /// Maximum gap between `[data-composer-root]`'s bottom edge and the layout
    /// viewport bottom for the composer to count as bottom-docked. In a chat,
    /// `ChatHeaderAndCompose` pads below the composer by
    /// `max(1rem, env(safe-area-inset-bottom))` (16–34 px); on the Home page
    /// (`MainBotHome`), the in-flow composer sits at least `--mobile-nav-clearance`
    /// (>= 110 px) above the bottom while the tab bar is shown.
    static let maxBottomGap: CGFloat = 48
    /// Tolerance between the JS layout viewport height and UIKit's WebView
    /// height; a wider mismatch means a keyboard/rotation layout frame is still
    /// in flight and we hold the previous padding to avoid a one-frame jump.
    static let viewportTolerance: CGFloat = 2

    static var contentWorld: WKContentWorld {
        WKContentWorld.world(name: "avibe.bottomInset")
    }

    struct Measurement: Equatable, Sendable {
        /// Distance in CSS px (= UIKit pt) from the WebView's layout viewport
        /// bottom (`window.innerHeight`) to `[data-composer-root]`'s top edge.
        let distanceFromViewportBottom: CGFloat
        /// `window.innerHeight` sampled in the same layout frame.
        let viewportHeight: CGFloat
    }

    enum Update: Equatable, Sendable {
        case composer(Measurement)
        case absent
    }

    static func allowsOrigin(
        isMainFrame: Bool,
        scheme: String,
        host: String,
        port: Int,
        instanceOrigin: WebOrigin
    ) -> Bool {
        guard isMainFrame else { return false }
        let origin = WebOrigin(
            scheme: scheme,
            host: host,
            port: port == 0 ? nil : port
        )
        return origin == instanceOrigin
    }

    static func parseMessage(_ body: Any) -> Update? {
        guard
            let dict = body as? [String: Any],
            let presentNumber = dict["present"] as? NSNumber,
            CFGetTypeID(presentNumber) == CFBooleanGetTypeID()
        else {
            return nil
        }
        guard presentNumber.boolValue else {
            return .absent
        }
        guard
            let distanceNumber = dict["distanceFromBottom"] as? NSNumber,
            let viewportNumber = dict["viewportHeight"] as? NSNumber,
            CFGetTypeID(distanceNumber) != CFBooleanGetTypeID(),
            CFGetTypeID(viewportNumber) != CFBooleanGetTypeID()
        else {
            return nil
        }
        let distance = CGFloat(distanceNumber.doubleValue)
        let viewportHeight = CGFloat(viewportNumber.doubleValue)
        guard
            distance.isFinite,
            viewportHeight.isFinite,
            viewportHeight > 0,
            distance > 0,
            distance < viewportHeight
        else {
            return nil
        }
        return .composer(
            Measurement(
                distanceFromViewportBottom: distance,
                viewportHeight: viewportHeight
            )
        )
    }

    /// Computes `.padding(.bottom, ...)` above SwiftUI's bottom safe area
    /// (Home indicator when keyboard is hidden; keyboard top when keyboard is
    /// up).
    static func bottomPadding(
        measurement: Measurement?,
        webViewSafeAreaBottom: CGFloat,
        availableHeight: CGFloat? = nil
    ) -> CGFloat {
        guard
            let measurement,
            measurement.distanceFromViewportBottom.isFinite,
            measurement.viewportHeight.isFinite,
            measurement.viewportHeight > 0,
            measurement.distanceFromViewportBottom > 0,
            measurement.distanceFromViewportBottom < measurement.viewportHeight
        else {
            return fallbackBottomPadding
        }
        let safeBottom = webViewSafeAreaBottom.isFinite ? max(0, webViewSafeAreaBottom) : 0
        let chromeAboveSafeArea = max(0, measurement.distanceFromViewportBottom - safeBottom)
        let raw = chromeAboveSafeArea + gap
        let ceilingHeight = availableHeight ?? max(0, measurement.viewportHeight - safeBottom)
        guard ceilingHeight.isFinite, ceilingHeight > topReserve else {
            return raw
        }
        return min(raw, ceilingHeight - topReserve)
    }

    /// Resolves the banner padding while avoiding a one-frame jump during
    /// keyboard/rotation transitions where UIKit has already updated
    /// `webView.bounds.height` / `webView.safeAreaInsets.bottom` ahead of
    /// WebKit's next layout pass.
    static func resolvedBottomPadding(
        measurement: Measurement?,
        webViewBoundsHeight: CGFloat,
        webViewSafeAreaBottom: CGFloat,
        previousPadding: CGFloat
    ) -> CGFloat {
        guard let measurement else {
            return fallbackBottomPadding
        }
        if webViewBoundsHeight.isFinite,
           webViewBoundsHeight > 0,
           abs(measurement.viewportHeight - webViewBoundsHeight) > viewportTolerance
        {
            return previousPadding
        }
        return bottomPadding(
            measurement: measurement,
            webViewSafeAreaBottom: webViewSafeAreaBottom
        )
    }

    /// Starts event-driven observation (no polling) in `contentWorld`.
    static let startScript = """
    (() => {
      "use strict";
      const handlerName = "\(messageHandlerName)";
      const post = (payload) => {
        try {
          const h = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers[handlerName];
          if (h) h.postMessage(payload);
        } catch (_) {}
      };
      if (window.__avibeComposerInset) {
        window.__avibeComposerInset.measure(true);
        return true;
      }
      let activeEl = null;
      let resizeObserver = null;
      let mutationObserver = null;
      let rafId = 0;
      let lastKey = "";

      const findVisibleComposer = (vh) => {
        const nodes = document.querySelectorAll("[data-composer-root]");
        let best = null;
        let bestRect = null;
        for (let i = 0; i < nodes.length; i += 1) {
          const el = nodes[i];
          const rect = el.getBoundingClientRect();
          if (!rect || rect.width <= 0 || rect.height <= 0 || rect.bottom <= 0 || rect.top >= vh) continue;
          if (vh - rect.bottom > \(Int(maxBottomGap)) || rect.bottom > vh + 2) continue;
          const style = window.getComputedStyle(el);
          if (style && (style.visibility === "hidden" || style.display === "none")) continue;
          if (!bestRect || rect.bottom > bestRect.bottom || (rect.bottom === bestRect.bottom && rect.top < bestRect.top)) {
            best = el;
            bestRect = rect;
          }
        }
        return best ? { el: best, rect: bestRect } : null;
      };

      const roundHalf = (v) => Math.round(v * 2) / 2;

      const syncResizeObserver = (el) => {
        if (el === activeEl) return;
        if (resizeObserver) {
          resizeObserver.disconnect();
          resizeObserver = null;
        }
        activeEl = el;
        if (activeEl && typeof ResizeObserver === "function") {
          resizeObserver = new ResizeObserver(() => schedule(false));
          resizeObserver.observe(activeEl);
        }
      };

      const measure = (force) => {
        rafId = 0;
        const vh = window.innerHeight || 0;
        if (!(vh > 0)) return;
        const found = findVisibleComposer(vh);
        syncResizeObserver(found ? found.el : null);
        if (!found) {
          const key = "none";
          if (force || key !== lastKey) {
            lastKey = key;
            post({ present: false });
          }
          return;
        }
        const distanceFromBottom = roundHalf(vh - found.rect.top);
        const viewportHeight = roundHalf(vh);
        if (!(distanceFromBottom > 0 && distanceFromBottom < viewportHeight)) {
          const key = "none";
          if (force || key !== lastKey) {
            lastKey = key;
            post({ present: false });
          }
          return;
        }
        const key = distanceFromBottom + "@" + viewportHeight;
        if (force || key !== lastKey) {
          lastKey = key;
          post({ present: true, distanceFromBottom, viewportHeight });
        }
      };

      const schedule = (force) => {
        if (force) {
          if (rafId) {
            window.cancelAnimationFrame(rafId);
            rafId = 0;
          }
          measure(true);
          return;
        }
        if (rafId) return;
        rafId = window.requestAnimationFrame(() => measure(false));
      };

      const onResize = () => schedule(false);
      window.addEventListener("resize", onResize, { passive: true });
      document.addEventListener("scroll", onResize, { passive: true, capture: true });
      if (window.visualViewport) {
        window.visualViewport.addEventListener("resize", onResize, { passive: true });
        window.visualViewport.addEventListener("scroll", onResize, { passive: true });
      }
      if (typeof MutationObserver === "function" && document.documentElement) {
        mutationObserver = new MutationObserver(() => schedule(false));
        mutationObserver.observe(document.documentElement, {
          childList: true,
          subtree: true,
          attributes: true,
          attributeFilter: ["hidden", "data-composer-root"]
        });
      }

      window.__avibeComposerInset = {
        measure: (force) => schedule(Boolean(force)),
        stop: () => {
          if (rafId) {
            window.cancelAnimationFrame(rafId);
            rafId = 0;
          }
          if (resizeObserver) {
            resizeObserver.disconnect();
            resizeObserver = null;
          }
          if (mutationObserver) {
            mutationObserver.disconnect();
            mutationObserver = null;
          }
          window.removeEventListener("resize", onResize);
          document.removeEventListener("scroll", onResize, true);
          if (window.visualViewport) {
            window.visualViewport.removeEventListener("resize", onResize);
            window.visualViewport.removeEventListener("scroll", onResize);
          }
          activeEl = null;
          lastKey = "";
          delete window.__avibeComposerInset;
        }
      };
      measure(true);
      return true;
    })();
    """

    static let measureScript = "Boolean(window.__avibeComposerInset && (window.__avibeComposerInset.measure(true), true));"
    static let stopScript = "Boolean(window.__avibeComposerInset && (window.__avibeComposerInset.stop(), true));"

    final class MessageHandler: NSObject, WKScriptMessageHandler {
        private let instanceOrigin: WebOrigin
        private let onUpdate: @MainActor (WKWebView, Update) -> Void

        init(
            instanceOrigin: WebOrigin,
            onUpdate: @escaping @MainActor (WKWebView, Update) -> Void
        ) {
            self.instanceOrigin = instanceOrigin
            self.onUpdate = onUpdate
        }

        func userContentController(
            _ userContentController: WKUserContentController,
            didReceive message: WKScriptMessage
        ) {
            guard
                message.name == ComposerBottomInset.messageHandlerName,
                let webView = message.webView,
                ComposerBottomInset.allowsOrigin(
                    isMainFrame: message.frameInfo.isMainFrame,
                    scheme: message.frameInfo.securityOrigin.protocol,
                    host: message.frameInfo.securityOrigin.host,
                    port: message.frameInfo.securityOrigin.port,
                    instanceOrigin: instanceOrigin
                ),
                let update = ComposerBottomInset.parseMessage(message.body)
            else {
                return
            }
            MainActor.assumeIsolated {
                onUpdate(webView, update)
            }
        }
    }
}
