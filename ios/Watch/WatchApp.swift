import SwiftUI

@main
struct WatchApp: App {
    @StateObject private var store = WatchStore()
    @Environment(\.scenePhase) private var phase

    var body: some Scene {
        WindowGroup {
            TodayView().environmentObject(store)
        }
        .onChange(of: phase) { _, now in
            if now == .active { store.send(.refresh) }
        }
    }
}
