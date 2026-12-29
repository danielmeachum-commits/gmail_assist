import XCTest
@testable import Shared

final class SharedTests: XCTestCase {
    let now = DashboardClient.date("2026-12-29T18:00:00+00:00")!

    private func read<T: Decodable>(_ type: T.Type, _ json: String) -> Result<T, Error> {
        Result { try JSONDecoder().decode(type, from: Data(json.utf8)) }
    }
    private func assemble(calendar: String = #"{"events":[],"error":null,"ofw":{"events":[]}}"#, todos: String = #"{"todos":[]}"#,
                          lists: String = #"{"checklists":[]}"#, codes: String = #"{"codes":[]}"#) throws -> Snapshot {
        try DashboardClient.assemble(calendar: read(API.CalendarRange.self, calendar), todos: read(API.Todos.self, todos),
                                     lists: read(API.Checklists.self, lists), codes: read(API.Codes.self, codes), now: now)
    }

    func testAddress() {
        let want = "https://box.tail.ts.net/"
        for typed in ["box.tail.ts.net", " https://Box.tail.ts.net/#x ", "https://box.tail.ts.net/api?q=1"] {
            XCTAssertEqual(DashboardClient.address(from: typed)?.absoluteString, want, typed)
        }
        for typed in ["", "http://box.tail.ts.net", "box", "https://me:pw@box.tail.ts.net", "javascript://a.b"] {
            XCTAssertNil(DashboardClient.address(from: typed), typed)
        }
    }

    func testEventsFromBothCalendarsInOrder() throws {
        let s = try assemble(calendar: """
        {"events":[{"id":"a","title":"Late","start":"2026-12-29T19:00","end":"2026-12-29T20:00","location":null}],"error":null,
         "ofw":{"events":[{"id":7,"title":"Pickup","start":"2026-12-29T16:30","end":null,"location":"School"}]}}
        """)
        XCTAssertEqual(s.events.map(\.title), ["Pickup", "Late"])
        XCTAssertEqual(s.events.map(\.family), [true, false])
        XCTAssertTrue(s.events[0].isOver(at: "2026-12-29T16:30"))
        XCTAssertFalse(s.events[1].isOver(at: "2026-12-29T19:59"))
    }

    func testAllDayEventLastsThroughItsLastDay() {
        let e = Snapshot.Event(id: "a", title: "Trip", start: "2026-12-26", end: "2026-12-29", location: nil, family: false)
        XCTAssertFalse(e.isOver(at: "2026-12-29T23:00"))
        XCTAssertTrue(e.isOver(at: "2026-12-30T00:01"))
    }

    func testTodosOrderAndWhichShow() throws {
        func todo(_ id: Int, _ more: String = "") -> String { #"{"id":\#(id),"title":"t\#(id)","status":"open"\#(more)}"# }
        let s = try assemble(todos: #"{"todos":["# + [
            todo(1), todo(2, #","priority":"high""#), todo(3, #","due":"2026-12-30""#), todo(4, #","due":"2026-12-28T09:00""#),
            todo(5, #","parent_id":1"#),
            #"{"id":6,"title":"just done","status":"done","done_at":"2026-12-29T17:30:00.123456+00:00"}"#,
            #"{"id":7,"title":"done before","status":"done","done_at":"2026-12-29T12:00:00+00:00"}"#,
        ].joined(separator: ",") + "]}")
        XCTAssertEqual(s.todos.map(\.id), [4, 3, 2, 1, 6])
        XCTAssertTrue(s.todos[0].isLate(on: "2026-12-29"))
        XCTAssertFalse(s.todos[1].isDue(on: "2026-12-29"))
    }

    func testChecklistCountsStepsNotTheirHeading() throws {
        let s = try assemble(lists: """
        {"checklists":[{"id":1,"name":"Morning","finished":false,"items":[
          {"id":"h","text":"Pack","done":false,"skipped":false,"sub":false,"subs":2},
          {"id":"a","text":"Lunch","done":true,"skipped":false,"sub":true,"subs":0},
          {"id":"b","text":"Coat","done":false,"skipped":false,"sub":true,"subs":0}]},
         {"id":2,"name":"Old","finished":true,"items":[]}]}
        """)
        XCTAssertEqual(s.checklists.map(\.name), ["Morning"])
        XCTAssertEqual(s.checklists[0].left, 1)
    }

    func testCodesWithoutLinks() throws {
        let s = try assemble(codes: """
        {"codes":[{"message_id":"m","kind":"code","value":"123456","sender":"\\"GitHub\\" <a@b.c>","sender_email":"a@b.c","expires":"2026-12-29T18:20:00+00:00"},
                  {"message_id":"n","kind":"link","value":"https://x.y","sender":null,"sender_email":"d@e.f","expires":"2026-12-29T18:20:00+00:00"}]}
        """)
        XCTAssertEqual(s.codes.map(\.sender), ["GitHub"])
        XCTAssertEqual(s.codes[0].expires.timeIntervalSince(now), 1200)
    }

    func testOnePartFailingLeavesTheRest() throws {
        let s = try assemble(calendar: "{}", todos: #"{"todos":[{"id":1,"title":"a","status":"open"}]}"#)
        XCTAssertEqual(s.todos.count, 1)
        XCTAssertEqual(s.problems.count, 1)
        XCTAssertThrowsError(try assemble(calendar: "{}", todos: "{}", lists: "{}", codes: "{}"))
    }

    func testMessagesSurviveTheTripAndFit() throws {
        for r in [WatchRequest.refresh, .addTodo(title: "Milk"), .setTodo(id: 3, done: true), .setItem(checklist: 1, item: "x", done: false)] {
            XCTAssertEqual(Wire.unpack(WatchRequest.self, from: Wire.pack(r)), r)
        }
        let long = String(repeating: "é", count: 500)
        let todos = (0..<500).map { #"{"id":\#($0),"title":"\#(long)","status":"open"}"# }.joined(separator: ",")
        let items = (0..<500).map { #"{"id":"\#($0)","text":"\#(long)","done":false,"skipped":false,"sub":false,"subs":0}"# }.joined(separator: ",")
        let s = try assemble(todos: #"{"todos":[\#(todos)]}"#, lists: #"{"checklists":[{"id":1,"name":"n","finished":false,"items":[\#(items)]}]}"#)
        let body = Wire.pack(WatchReply(snapshot: s, error: nil))[Wire.key] as! Data
        XCTAssertLessThan(body.count, 64_000)
    }

    func testWallClock() {
        let zone = TimeZone(identifier: "America/New_York")!
        XCTAssertEqual(WallClock.text(now, zone: zone), "2026-12-29T13:00")
        XCTAssertEqual(WallClock.time("2026-12-29T00:05"), "12:05 AM")
        XCTAssertEqual(WallClock.time("2026-12-29T16:30"), "4:30 PM")
        XCTAssertNil(WallClock.time("2026-12-29"))
        XCTAssertEqual(WallClock.dayName("2026-12-30T10:00", now: now, zone: zone), "Tomorrow")
        XCTAssertEqual(WallClock.dayName("2026-12-31", now: now, zone: zone), "Thu, Dec 31")
    }

    /// Against a running dashboard, reading only: DASHBOARD=http://127.0.0.1:8090 swift test
    func testLiveDashboard() async throws {
        guard let text = ProcessInfo.processInfo.environment["DASHBOARD"], let url = URL(string: text) else {
            throw XCTSkip("set DASHBOARD to try a running one")
        }
        let s = try await DashboardClient(base: url).snapshot()
        XCTAssertEqual(s.problems, [])
        print("live: \(s.events.count) events, \(s.todos.count) to-dos, \(s.checklists.count) checklists, \(s.codes.count) codes")
    }
}
