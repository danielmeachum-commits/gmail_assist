import SwiftUI

struct TodayView: View {
    @EnvironmentObject private var store: WatchStore

    var body: some View {
        NavigationStack {
            // Every minute: events end and codes expire.
            TimelineView(.everyMinute) { time in
                list(now: time.date)
            }
            .navigationTitle("Today")
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    if store.busy { ProgressView() } else {
                        Button { store.send(.refresh) } label: { Image(systemName: "arrow.clockwise") }
                            .accessibilityLabel("Refresh")
                    }
                }
            }
        }
    }

    @ViewBuilder private func list(now: Date) -> some View {
        let clock = WallClock.text(now), today = WallClock.day(now)
        List {
            if let problem = store.problem {
                Label(problem, systemImage: "exclamationmark.triangle").font(.footnote).foregroundStyle(.orange)
            }
            if let s = store.snapshot {
                ForEach(s.codes.filter { $0.expires > now }) { code in
                    VStack(alignment: .leading) {
                        Text(code.sender).font(.caption2).foregroundStyle(.secondary)
                        Text(code.value).font(.system(.title2, design: .monospaced).bold()).minimumScaleFactor(0.5).lineLimit(1)
                    }
                    .privacySensitive()
                }
                Section("Next") {
                    let events = s.events.filter { !$0.isOver(at: clock) }
                    if events.isEmpty { Text("Nothing through tomorrow").foregroundStyle(.secondary) }
                    ForEach(events) { EventRow(event: $0, today: today, now: now) }
                }
                Section("To-dos") {
                    AddTodo()
                    ForEach(s.todos.filter { $0.isDue(on: today) }) { TodoRow(todo: $0, today: today, now: now) }
                    NavigationLink("All to-dos (\(s.todos.filter { !$0.done }.count))") { TodosView() }
                }
                if !s.checklists.isEmpty {
                    Section("Checklists") {
                        ForEach(s.checklists) { c in
                            NavigationLink { ChecklistView(id: c.id) } label: {
                                HStack { Text(c.name); Spacer(); Text("\(c.left)").foregroundStyle(.secondary) }
                            }
                        }
                    }
                }
                Section {
                    ForEach(s.problems, id: \.self) { Text($0).font(.caption2).foregroundStyle(.orange) }
                    Text("As of \(WallClock.dayName(WallClock.text(s.madeAt), now: now)) \(WallClock.time(WallClock.text(s.madeAt)) ?? "")")
                        .font(.caption2).foregroundStyle(.secondary)
                }
            } else if store.problem == nil {
                Text("Asking your iPhone…").foregroundStyle(.secondary)
            }
        }
    }
}

private struct EventRow: View {
    let event: Snapshot.Event
    let today: String
    let now: Date

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(when).font(.caption2).foregroundStyle(event.family ? Color.purple : Color.blue)
            Text(event.title).lineLimit(2)
            if let place = event.location, !place.isEmpty {
                Text(place).font(.caption2).foregroundStyle(.secondary).lineLimit(1)
            }
        }
    }

    private var when: String {
        // One that began earlier is on today.
        let day = event.start.prefix(10) <= today ? nil : WallClock.dayName(event.start, now: now)
        return [day, WallClock.time(event.start) ?? "All day"].compactMap { $0 }.joined(separator: ", ")
    }
}

/// Dictate, scribble or type one.
private struct AddTodo: View {
    @EnvironmentObject private var store: WatchStore
    var body: some View {
        TextFieldLink(prompt: Text("New to-do")) {
            Label("Add a to-do", systemImage: "plus")
        } onSubmit: { text in
            let title = text.trimmingCharacters(in: .whitespacesAndNewlines)
            if !title.isEmpty { store.send(.addTodo(title: title)) }
        }
    }
}

private struct TodoRow: View {
    @EnvironmentObject private var store: WatchStore
    let todo: Snapshot.Todo
    let today: String
    let now: Date

    var body: some View {
        TickRow(text: todo.title, done: todo.done) { store.send(.setTodo(id: todo.id, done: !todo.done)) } detail: {
            if let due = todo.due {
                Text([WallClock.dayName(due, now: now), WallClock.time(due)].compactMap { $0 }.joined(separator: ", "))
                    .font(.caption2).foregroundStyle(todo.isLate(on: today) && !todo.done ? Color.red : Color.secondary)
            }
            if todo.high { Text("High").font(.caption2).foregroundStyle(.orange) }
        }
    }
}

struct TodosView: View {
    @EnvironmentObject private var store: WatchStore
    var body: some View {
        let now = Date(), today = WallClock.day(now)
        List {
            AddTodo()
            ForEach(store.snapshot?.todos ?? []) { TodoRow(todo: $0, today: today, now: now) }
        }
        .navigationTitle("To-dos")
    }
}

struct ChecklistView: View {
    @EnvironmentObject private var store: WatchStore
    let id: Int

    var body: some View {
        let list = store.snapshot?.checklists.first { $0.id == id }
        List {
            if let list {
                ForEach(list.items) { item in
                    TickRow(text: item.text, done: item.done, skipped: item.skipped) {
                        store.send(.setItem(checklist: id, item: item.id, done: !item.done))
                    } detail: { EmptyView() }
                    .padding(.leading, item.sub ? 14 : 0)
                }
            } else {
                Label("Finished", systemImage: "checkmark.circle.fill").foregroundStyle(.green)
            }
        }
        .navigationTitle(list?.name ?? "Checklist")
    }
}

private struct TickRow<Detail: View>: View {
    let text: String
    let done: Bool
    var skipped = false
    let action: () -> Void
    @ViewBuilder let detail: () -> Detail

    var body: some View {
        Button(action: action) {
            HStack(alignment: .firstTextBaseline) {
                Image(systemName: done ? "checkmark.circle.fill" : skipped ? "minus.circle" : "circle")
                    .foregroundStyle(done ? Color.green : Color.secondary)
                VStack(alignment: .leading, spacing: 2) {
                    Text(text).strikethrough(done || skipped).foregroundStyle(done || skipped ? Color.secondary : Color.primary)
                    detail()
                }
            }
        }
        .accessibilityAddTraits(done ? .isSelected : [])
    }
}
