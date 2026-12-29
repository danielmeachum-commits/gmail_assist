import Foundation
#if canImport(FoundationNetworking)
import FoundationNetworking     // Linux, where the tests also run
#endif

struct DashboardError: LocalizedError, Equatable {
    var message: String
    var errorDescription: String? { message }
}

/// The dashboard's JSON API (see dashboard.py), as far as the watch needs it.
/// Runs on the iPhone, which is the one on the tailnet.
struct DashboardClient {
    let base: URL

    /// What someone types, as the dashboard's address: "host.tailnet.ts.net" is
    /// enough. Only https, which `tailscale serve` provides. Any path is dropped.
    static func address(from text: String) -> URL? {
        let typed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !typed.isEmpty,
              var parts = URLComponents(string: typed.contains("://") ? typed : "https://\(typed)"),
              parts.scheme?.lowercased() == "https", let host = parts.host, host.contains("."),
              parts.user == nil, parts.password == nil else { return nil }
        parts.scheme = "https"
        parts.host = host.lowercased()
        parts.path = "/"
        parts.query = nil
        parts.fragment = nil
        return parts.url
    }

    // MARK: Requests

    /// Answers one request from the watch: does it, then reads everything again.
    func handle(_ request: WatchRequest) async -> WatchReply {
        do {
            try await perform(request)
            return WatchReply(snapshot: try await snapshot(), error: nil)
        } catch {
            return WatchReply(snapshot: nil, error: Self.words(for: error))
        }
    }

    func perform(_ request: WatchRequest) async throws {
        switch request {
        case .refresh:
            break
        case .addTodo(let title):
            try await post("/api/todos", ["title": title])
        case .setTodo(let id, let done):
            try await post("/api/todos/change", ["id": id, "op": done ? "complete" : "reopen"])
        case .setItem(let checklist, let item, let done):
            try await post("/api/checklists/change", ["op": "tick", "id": checklist, "item": item, "done": done])
        }
    }

    /// Today and tomorrow. A part that fails is named in `problems`; it only
    /// throws when nothing could be read.
    func snapshot(now: Date = Date()) async throws -> Snapshot {
        let range = "start=\(WallClock.day(now))&end=\(WallClock.day(WallClock.shift(now, 2)))"
        async let calendar = result { try await get(API.CalendarRange.self, "/api/calendar/range?\(range)") }
        async let todos = result { try await get(API.Todos.self, "/api/todos") }
        async let lists = result { try await get(API.Checklists.self, "/api/checklists") }
        async let codes = result { try await get(API.Codes.self, "/api/codes") }
        return try Self.assemble(calendar: await calendar, todos: await todos, lists: await lists, codes: await codes, now: now)
    }

    private func result<T>(_ work: () async throws -> T) async -> Result<T, Error> {
        do { return .success(try await work()) } catch { return .failure(error) }
    }

    private func get<T: Decodable>(_ type: T.Type, _ path: String) async throws -> T {
        try JSONDecoder().decode(type, from: try await send(request(path)))
    }

    private func post(_ path: String, _ body: [String: Any]) async throws {
        var r = try request(path)
        r.httpMethod = "POST"
        r.setValue("application/json", forHTTPHeaderField: "Content-Type")
        r.setValue("1", forHTTPHeaderField: "X-Gmail-Assist")
        r.httpBody = try JSONSerialization.data(withJSONObject: body)
        _ = try await send(r)
    }

    private func request(_ path: String) throws -> URLRequest {
        guard let url = URL(string: path, relativeTo: base) else { throw DashboardError(message: "Bad address") }
        return URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 15)
    }

    private func send(_ request: URLRequest) async throws -> Data {
        let (data, response) = try await URLSession.shared.data(for: request)
        let status = (response as? HTTPURLResponse)?.statusCode ?? 0
        guard status == 200 else {
            let said = try? JSONDecoder().decode(API.Failure.self, from: data).error
            throw DashboardError(message: said ?? "The dashboard answered \(status)")
        }
        return data
    }

    static func words(for error: Error) -> String {
        if let error = error as? DashboardError { return error.message }
        if error is DecodingError { return "The dashboard sent something this app doesn't know. It may need updating." }
        if error is URLError { return "Can't reach the dashboard. Is Tailscale on, on your iPhone?" }
        return error.localizedDescription
    }

    // MARK: Putting it together

    /// The most to-dos sent: a message to the watch has to stay under 64 KB.
    static let maxTodos = 40
    static let maxItems = 90
    static let maxEvents = 40
    /// One checked off this recently still shows, so it can be un-checked.
    static let recentlyDone: TimeInterval = 3600

    static func assemble(calendar: Result<API.CalendarRange, Error>, todos: Result<API.Todos, Error>,
                         lists: Result<API.Checklists, Error>, codes: Result<API.Codes, Error>, now: Date) throws -> Snapshot {
        var out = Snapshot(madeAt: now, events: [], todos: [], checklists: [], codes: [], problems: [])
        var failures: [Error] = []
        func part<T>(_ name: String, _ result: Result<T, Error>, _ use: (T) -> Void) {
            switch result {
            case .success(let value): use(value)
            case .failure(let error):
                failures.append(error)
                out.problems.append("\(name): \(words(for: error))")
            }
        }
        part("Calendar", calendar) { c in
            if let error = c.error {
                out.problems.append(error == "signin" ? "Google Calendar needs signing in, on the dashboard" : error)
            }
            let google = c.events.enumerated().map { n, e in
                Snapshot.Event(id: "g\(e.id ?? String(n))", title: short(e.title), start: e.start, end: e.end,
                               location: e.location.map(short), family: false)
            }
            let family = c.ofw.events.enumerated().map { n, e in
                Snapshot.Event(id: "o\(n)", title: short(e.title), start: e.start, end: e.end,
                               location: e.location.map(short), family: true)
            }
            out.events = (google + family).sorted { ($0.start, $0.title) < ($1.start, $1.title) }.prefix(maxEvents).map { $0 }
        }
        part("To-dos", todos) { t in
            let shown = t.todos.filter { t in
                t.parent_id == nil && (t.status == "open" || date(t.done_at).map { now.timeIntervalSince($0) < recentlyDone } ?? false)
            }
            out.todos = shown.map {
                Snapshot.Todo(id: $0.id, title: short($0.title), due: $0.due, high: $0.priority == "high", done: $0.status != "open")
            }.sorted { a, b in
                if a.done != b.done { return !a.done }
                if a.due != b.due { return (a.due ?? "9999") < (b.due ?? "9999") }
                if a.high != b.high { return a.high }
                return a.id > b.id
            }.prefix(maxTodos).map { $0 }
        }
        part("Checklists", lists) { l in
            var room = maxItems
            for c in l.checklists where !c.finished && room > 0 {
                let items = c.items.prefix(room).map {
                    Snapshot.Checklist.Item(id: $0.id, text: short($0.text), done: $0.done, skipped: $0.skipped, sub: $0.sub, group: $0.subs > 0)
                }
                room -= items.count
                out.checklists.append(.init(id: c.id, name: short(c.name), items: items))
            }
        }
        part("Codes", codes) { c in
            // Sign-in links are no use on a watch.
            out.codes = c.codes.filter { $0.kind == "code" }.compactMap { c in
                date(c.expires).map { Snapshot.LoginCode(id: c.message_id, sender: name(c.sender, c.sender_email), value: c.value, expires: $0) }
            }
        }
        if failures.count == 4 { throw failures[0] }
        return out
    }

    private static func short(_ text: String) -> String { text.count > 120 ? text.prefix(119) + "…" : text }

    /// "GitHub" from "GitHub <noreply@github.com>".
    private static func name(_ sender: String?, _ email: String?) -> String {
        let shown = (sender ?? "").prefix { $0 != "<" }.trimmingCharacters(in: CharacterSet(charactersIn: " \""))
        return shown.isEmpty ? email ?? "Unknown" : shown
    }

    /// Python's isoformat(): fractions of a second only when there are any.
    static func date(_ text: String?) -> Date? {
        guard let text else { return nil }
        let whole = text.replacingOccurrences(of: #"\.\d+"#, with: "", options: .regularExpression)
        return ISO8601DateFormatter().date(from: whole)
    }
}

/// The parts of the server's answers that are used, named as they are there.
enum API {
    struct Failure: Decodable { var error: String }
    struct CalendarRange: Decodable {
        struct Event: Decodable { var id: String?; var title: String; var start: String; var end: String?; var location: String? }
        struct FamilyEvent: Decodable { var title: String; var start: String; var end: String?; var location: String? }
        struct Family: Decodable { var events: [FamilyEvent] }
        var events: [Event]
        var error: String?
        var ofw: Family
    }
    struct Todos: Decodable {
        struct Todo: Decodable {
            var id: Int; var parent_id: Int?; var title: String; var status: String
            var priority: String?; var due: String?; var done_at: String?
        }
        var todos: [Todo]
    }
    struct Checklists: Decodable {
        struct Item: Decodable { var id: String; var text: String; var done: Bool; var skipped: Bool; var sub: Bool; var subs: Int }
        struct List: Decodable { var id: Int; var name: String; var items: [Item]; var finished: Bool }
        var checklists: [List]
    }
    struct Codes: Decodable {
        struct Code: Decodable {
            var message_id: String; var kind: String; var value: String
            var sender: String?; var sender_email: String?; var expires: String
        }
        var codes: [Code]
    }
}
