import UIKit

/// Lets a shake offer to undo typing only while the keyboard is up.
///
/// iOS answers a shake anywhere in an App by default, and WebKit keeps a
/// page's undo history after its field has lost the focus. So once something
/// had been typed, every shake brought up the Undo alert, on any page.
///
/// The keyboard stands for "typing": it covers fields in a page and native
/// ones alike, and WebKit tells the App nothing else about focus in a page.
/// With a hardware keyboard it may not come up; ⌘Z undoes there.
@MainActor
final class ShakeToUndo {
    static let shared = ShakeToUndo()

    private var observers: [NSObjectProtocol] = []

    func start(center: NotificationCenter = .default) {
        guard observers.isEmpty else { return }
        UIApplication.shared.applicationSupportsShakeToEdit = false
        observers = [
            (UIResponder.keyboardWillShowNotification, true),
            (UIResponder.keyboardWillHideNotification, false),
        ].map { name, enabled in
            // UIKit posts both on the main thread; no queue, so that the
            // setting is in place before the keyboard moves.
            center.addObserver(forName: name, object: nil, queue: nil) { notification in
                // Safari's window and the share sheet run in processes of their
                // own; their keyboard says nothing about typing in the App.
                let isLocal = notification.userInfo?[UIResponder.keyboardIsLocalUserInfoKey] as? Bool
                guard isLocal != false else { return }
                MainActor.assumeIsolated { UIApplication.shared.applicationSupportsShakeToEdit = enabled }
            }
        }
    }
}
