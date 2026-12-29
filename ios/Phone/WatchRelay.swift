import UIKit
import WatchConnectivity

/// Answers the watch. The watch can't be on the tailnet, so it asks here, and
/// iOS starts this app in the background to answer if it isn't running.
final class WatchRelay: NSObject, WCSessionDelegate {
    static let shared = WatchRelay()

    private override init() {
        super.init()
        guard WCSession.isSupported() else { return }
        WCSession.default.delegate = self
        WCSession.default.activate()
    }

    func session(_ session: WCSession, didReceiveMessage message: [String: Any], replyHandler: @escaping ([String: Any]) -> Void) {
        guard let request = Wire.unpack(WatchRequest.self, from: message) else {
            return replyHandler(Wire.pack(WatchReply(snapshot: nil, error: "Update the app on your iPhone and watch.")))
        }
        guard let client = Setup.client else {
            return replyHandler(Wire.pack(WatchReply(snapshot: nil, error: "Open Assistant on your iPhone to set it up.")))
        }
        Task { @MainActor in
            // Ask iOS for time to finish, in case the app is in the background.
            var background = UIBackgroundTaskIdentifier.invalid
            let end = {
                guard background != .invalid else { return }
                UIApplication.shared.endBackgroundTask(background)
                background = .invalid
            }
            background = UIApplication.shared.beginBackgroundTask(withName: "watch") { end() }
            replyHandler(Wire.pack(await client.handle(request)))
            end()
        }
    }

    func session(_ session: WCSession, activationDidCompleteWith state: WCSessionActivationState, error: Error?) {}
    func sessionDidBecomeInactive(_ session: WCSession) {}
    /// You switched to another watch.
    func sessionDidDeactivate(_ session: WCSession) { session.activate() }
}
