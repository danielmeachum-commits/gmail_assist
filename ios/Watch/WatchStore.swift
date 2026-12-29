import Foundation
import WatchConnectivity

/// The last snapshot, and the way to the iPhone for a new one.
@MainActor
final class WatchStore: NSObject, ObservableObject {
    @Published private(set) var snapshot: Snapshot?
    @Published private(set) var busy = false
    @Published var problem: String?

    private static let key = "snapshot"
    private var waiting: [WatchRequest] = []
    private var running = 0
    private var latest = 0

    override init() {
        super.init()
        // Shown until the iPhone answers, or while it's out of reach.
        snapshot = UserDefaults.standard.data(forKey: Self.key).flatMap { try? JSONDecoder().decode(Snapshot.self, from: $0) }
        WCSession.default.delegate = self
        WCSession.default.activate()
    }

    func send(_ request: WatchRequest) {
        guard WCSession.default.activationState == .activated else {
            if !waiting.contains(request) { waiting.append(request) }
            return
        }
        show(request)
        latest += 1
        let number = latest
        running += 1
        busy = true
        WCSession.default.sendMessage(Wire.pack(request), replyHandler: { [weak self] message in
            let reply = Wire.unpack(WatchReply.self, from: message)
            Task { @MainActor in self?.answered(reply, to: request, number: number) }
        }, errorHandler: { [weak self] _ in
            let reply = WatchReply(snapshot: nil, error: "Can't reach your iPhone.")
            Task { @MainActor in self?.answered(reply, to: request, number: number) }
        })
    }

    private func answered(_ reply: WatchReply?, to request: WatchRequest, number: Int) {
        running -= 1
        busy = running > 0
        if let fresh = reply?.snapshot {
            problem = nil
            // Not one from before a later tick: it would flick back.
            if number == latest { keep(fresh) }
            return
        }
        problem = reply?.error ?? "Your iPhone's answer made no sense. Update both apps."
        // The change may not have happened: go back to what the server says.
        if request != .refresh { undo(request) }
    }

    private func keep(_ fresh: Snapshot) {
        snapshot = fresh
        var saved = fresh
        saved.codes = []        // login codes stay in memory
        UserDefaults.standard.set(try? JSONEncoder().encode(saved), forKey: Self.key)
    }

    /// Shows a tick at once, ahead of the answer.
    private func show(_ request: WatchRequest) {
        switch request {
        case .setTodo(let id, let done):
            if let n = snapshot?.todos.firstIndex(where: { $0.id == id }) { snapshot?.todos[n].done = done }
        case .setItem(let list, let item, let done):
            guard let c = snapshot?.checklists.firstIndex(where: { $0.id == list }),
                  let n = snapshot?.checklists[c].items.firstIndex(where: { $0.id == item }) else { return }
            snapshot?.checklists[c].items[n].done = done
        case .refresh, .addTodo:
            break
        }
    }

    private func undo(_ request: WatchRequest) {
        switch request {
        case .setTodo(let id, let done): show(.setTodo(id: id, done: !done))
        case .setItem(let list, let item, let done): show(.setItem(checklist: list, item: item, done: !done))
        case .refresh, .addTodo: break
        }
    }

    private func ready() {
        let requests = waiting
        waiting = []
        requests.forEach(send)
    }
}

extension WatchStore: WCSessionDelegate {
    nonisolated func session(_ session: WCSession, activationDidCompleteWith state: WCSessionActivationState, error: Error?) {
        Task { @MainActor in
            if state == .activated { self.ready() } else { self.problem = "Can't reach your iPhone." }
        }
    }
}
