import Foundation

/// What the watch shows: a small copy of the dashboard, made on the iPhone.
struct Snapshot: Codable, Equatable {
    var madeAt: Date
    var events: [Event]
    var todos: [Todo]
    var checklists: [Checklist]
    var codes: [LoginCode]
    /// Parts that could not be read, in words ("Calendar: ...").
    var problems: [String]

    struct Event: Codable, Equatable, Identifiable {
        var id: String
        var title: String
        /// Wall-clock times as the server sends them: "2026-10-22T19:00", or "2026-10-22" for all day.
        var start: String
        var end: String?
        var location: String?
        var family: Bool        // from OurFamilyWizard

        var allDay: Bool { start.count <= 10 }
        func isOver(at now: String) -> Bool {
            let last = end ?? start
            return last.count <= 10 ? last < now.prefix(10) : last <= now
        }
    }

    struct Todo: Codable, Equatable, Identifiable {
        var id: Int
        var title: String
        var due: String?
        var high: Bool
        var done: Bool

        func isDue(on day: String) -> Bool { due.map { $0.prefix(10) <= day } ?? false }
        func isLate(on day: String) -> Bool { due.map { $0.prefix(10) < day } ?? false }
    }

    struct Checklist: Codable, Equatable, Identifiable {
        var id: Int
        var name: String
        var items: [Item]
        var left: Int { items.filter { !$0.group && !$0.done && !$0.skipped }.count }

        struct Item: Codable, Equatable, Identifiable {
            var id: String
            var text: String
            var done: Bool
            var skipped: Bool
            var sub: Bool
            var group: Bool     // has others under it; ticking it ticks them
        }
    }

    struct LoginCode: Codable, Equatable, Identifiable {
        var id: String
        var sender: String
        var value: String
        var expires: Date
    }
}

/// What the watch asks the iPhone to do. The answer is always a fresh snapshot.
enum WatchRequest: Codable, Equatable {
    case refresh
    case addTodo(title: String)
    case setTodo(id: Int, done: Bool)
    case setItem(checklist: Int, item: String, done: Bool)
}

struct WatchReply: Codable {
    var snapshot: Snapshot?
    var error: String?
}

/// The messages between the two carry one JSON value under this key.
enum Wire {
    static let key = "body"
    static func pack<T: Encodable>(_ value: T) -> [String: Any] {
        guard let data = try? JSONEncoder().encode(value) else { return [:] }
        return [key: data]
    }
    static func unpack<T: Decodable>(_ type: T.Type, from message: [String: Any]) -> T? {
        (message[key] as? Data).flatMap { try? JSONDecoder().decode(type, from: $0) }
    }
}

/// Dates in the server's format: local wall-clock time, no zone.
enum WallClock {
    static func text(_ date: Date, zone: TimeZone = .current) -> String {
        let f = formatter("yyyy-MM-dd'T'HH:mm", zone)
        return f.string(from: date)
    }
    static func day(_ date: Date, zone: TimeZone = .current) -> String { String(text(date, zone: zone).prefix(10)) }

    /// "4:30 PM", or nil for a day without a time.
    static func time(_ text: String) -> String? {
        let parts = text.dropFirst(11).split(separator: ":").compactMap { Int($0) }
        guard text.count > 10, parts.count >= 2 else { return nil }
        let hour = parts[0] % 12 == 0 ? 12 : parts[0] % 12
        return "\(hour):\(parts[1] < 10 ? "0" : "")\(parts[1]) \(parts[0] < 12 ? "AM" : "PM")"
    }

    /// "Today", "Tomorrow", "Yesterday" or "Thu, Dec 31".
    static func dayName(_ text: String, now: Date = Date(), zone: TimeZone = .current) -> String {
        let key = String(text.prefix(10))
        for (offset, name) in [(0, "Today"), (1, "Tomorrow"), (-1, "Yesterday")] where day(shift(now, offset, zone), zone: zone) == key {
            return name
        }
        guard let date = formatter("yyyy-MM-dd", zone).date(from: key) else { return key }
        return formatter("EEE, MMM d", zone).string(from: date)
    }

    static func shift(_ date: Date, _ days: Int, _ zone: TimeZone = .current) -> Date {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = zone
        return calendar.date(byAdding: .day, value: days, to: date) ?? date
    }

    private static func formatter(_ format: String, _ zone: TimeZone) -> DateFormatter {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.timeZone = zone
        f.dateFormat = format
        return f
    }
}
