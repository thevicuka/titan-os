import EventKit
import Foundation
// Prints today's events (all calendars in Calendar.app, incl. synced Google) as JSON. Read-only.
let store = EKEventStore()
let sem = DispatchSemaphore(value: 0)
var granted = false
if #available(macOS 14.0, *) {
    store.requestFullAccessToEvents { ok, _ in granted = ok; sem.signal() }
} else {
    store.requestAccess(to: .event) { ok, _ in granted = ok; sem.signal() }
}
_ = sem.wait(timeout: .now() + 60)
guard granted else { print("{\"ok\":false,\"error\":\"calendar access not granted\"}"); exit(0) }
let days = Int(CommandLine.arguments.dropFirst().first ?? "1") ?? 1
let cal = Calendar.current
let start = cal.startOfDay(for: Date())
let end = cal.date(byAdding: .day, value: days, to: start)!
let evs = store.events(matching: store.predicateForEvents(withStart: start, end: end, calendars: nil))
    .sorted { $0.startDate < $1.startDate }
let iso = ISO8601DateFormatter()
var out: [[String: Any]] = []
for e in evs {
    out.append(["summary": e.title ?? "", "start": iso.string(from: e.startDate), "end": iso.string(from: e.endDate),
                "all_day": e.isAllDay, "calendar": e.calendar.title, "location": e.location ?? "",
                "url": e.url?.absoluteString ?? "", "attendees": e.attendees?.count ?? 0])
}
let srcs = store.sources.map { $0.title }
let data = try! JSONSerialization.data(withJSONObject: ["ok": true, "events": out, "sources": srcs])
print(String(data: data, encoding: .utf8)!)
