// The code-limit widget. Draws the snapshot scripts/widget_refresh.py writes; it runs in a sandbox
// and can do nothing else. Which figure stands for a limit is decided there, not here: this file
// decides only what depends on the clock.

import AppIntents
import SwiftUI
import WidgetKit

// MARK: - Snapshot

struct Cell: Decodable { let percent: Double?; let resets_at: String?; let uncertain: Bool }
struct Voucher: Decodable { let count: Int; let expires_at: String? }
struct Account: Decodable { let name: String; let problem: String?; let cells: [Cell?]; var resets: [Voucher]? }
struct Vendor: Decodable { let title: String; let columns: [String]; let more_columns: Int; let rows: [Account] }
struct Snapshot: Decodable { let schema_version: Int; let observed_at: String; let sections: [Vendor] }

enum Store {
    // The sandbox reports its own container as the home directory, so ask the user database.
    static let home = String(cString: getpwuid(getuid()).pointee.pw_dir)
    static let directory = home + "/Library/Application Support/code-limit"
    static let snapshot = directory + "/snapshot.json"
    static let request = directory + "/refresh-request"

    static func load() -> Snapshot? {
        guard let data = FileManager.default.contents(atPath: snapshot),
              let value = try? JSONDecoder().decode(Snapshot.self, from: data),
              value.schema_version == 1, date(value.observed_at) != nil else { return nil }
        return value
    }

    static func written() -> Date? {
        try? FileManager.default.attributesOfItem(atPath: snapshot)[.modificationDate] as? Date
    }

    static func date(_ text: String?) -> Date? { text.flatMap(ISO8601DateFormatter().date) }
}

// MARK: - Refresh button

/// Asks launchd for a read by touching the file its agent watches, then waits for the result, so
/// the redraw macOS does when this returns already has the new figures.
///
/// macOS finds this action through Metadata.appintents, which is written by hand because only
/// Xcode can generate it. Rename the type or the module and the button stops working without an
/// error; tests/install_widget.test.py compares the two.
struct RefreshIntent: AppIntent {
    static let title: LocalizedStringResource = "Refresh"
    static let isDiscoverable = false

    func perform() async throws -> some IntentResult {
        let before = Store.written()
        try Data(String(Date.now.timeIntervalSince1970).utf8).write(to: URL(fileURLWithPath: Store.request))
        let deadline = Date.now.addingTimeInterval(25)
        while Store.written() == before && Date.now < deadline {
            try await Task.sleep(for: .milliseconds(300))
        }
        return .result()
    }
}

// MARK: - Timeline

struct Entry: TimelineEntry { let date: Date; let snapshot: Snapshot? }

struct Provider: TimelineProvider {
    func placeholder(in context: Context) -> Entry { Entry(date: .now, snapshot: nil) }
    func getSnapshot(in context: Context, completion: @escaping (Entry) -> Void) {
        completion(Entry(date: .now, snapshot: Store.load()))
    }
    /// Ninety minutes of entries reach past the point where a snapshot counts as old, so the
    /// warning shows even if nothing ever asks for another timeline.
    func getTimeline(in context: Context, completion: @escaping (Timeline<Entry>) -> Void) {
        let snapshot = Store.load(), now = Date.now
        completion(Timeline(entries: (0...18).map {
            Entry(date: now.addingTimeInterval(Double($0) * 300), snapshot: snapshot)
        }, policy: .atEnd))
    }
}

// MARK: - What a cell says at a given moment

enum Tone { static let good = Color(red: 0.04, green: 0.675, blue: 0.137)
    static let warning = Color(red: 0.984, green: 0.702, blue: 0.082)
    static let critical = Color(red: 0.863, green: 0.235, blue: 0.239) }

func remaining(_ from: Date, _ to: Date) -> String {
    let minutes = max(1, Int((to.timeIntervalSince(from) / 60).rounded(.up)))
    if minutes >= 1440 { return "\(minutes / 1440)d \(minutes % 1440 / 60)h" }
    if minutes >= 60 { return "\(minutes / 60)h" }
    return "\(minutes)m"
}

/// `1d 4h` -> `1d`, where there is no room for both.
func largestUnit(_ duration: String) -> String { String(duration.prefix { $0 != " " }) }

struct Reading {
    var text = "", reset = "", spoken = "", fill = 0.0, tone = Color.gray, muted = true

    init(_ cell: Cell, at now: Date) {
        let doubt = cell.uncertain ? "?" : ""
        guard let percent = cell.percent else { text = "?"; spoken = "not read"; return }
        let resets = Store.date(cell.resets_at)
        if let resets, resets <= now { text = "reset"; spoken = "limit has reset"; return }
        tone = percent >= 80 ? Tone.critical : percent >= 50 ? Tone.warning : Tone.good
        let left = resets.map { remaining(now, $0) }
        if percent >= 99.5 {
            text = (left.map { "in " + largestUnit($0) } ?? "full") + doubt
            spoken = "used up" + (left.map { ", back in \($0)" } ?? "")
        } else {
            muted = false
            fill = percent / 100
            text = "\(Int(percent.rounded()))%" + doubt
            reset = left ?? ""
            spoken = "\(Int(percent.rounded())) percent used" + (left.map { ", resets in \($0)" } ?? "")
        }
        if cell.uncertain { spoken += ", uncertain" }
    }
}

/// An account's one-shot resets: `3 · 25.12. 08:59` is three, the first of which lapses then. The
/// moment is written out because macOS shows no tooltip over a widget.
struct ResetCount {
    var text = "–", spoken = ""

    init(_ vouchers: [Voucher]?, at now: Date) {
        guard let vouchers else { return }
        let open = vouchers.filter { voucher in Store.date(voucher.expires_at).map { $0 > now } ?? true }
        let count = open.reduce(0) { $0 + $1.count }
        let first = open.compactMap { Store.date($0.expires_at) }.min().map {
            $0.formatted(.dateTime.day().month(.defaultDigits)) + " " + $0.formatted(date: .omitted, time: .shortened)
        }
        // One with no known expiry may lapse sooner than the date shown.
        let doubtful = open.contains { $0.expires_at == nil }
        text = "\(count)" + (first.map { " · " + $0 + (doubtful ? "?" : "") } ?? "")
        spoken = ", \(count) resets left" + (first.map { ", the first \(doubtful ? "known to expire" : "expires") \($0)" } ?? "")
    }
}

// MARK: - Pieces

struct Meter: View {
    let reading: Reading
    var body: some View {
        GeometryReader { space in
            ZStack(alignment: .leading) {
                Capsule().fill(reading.tone.opacity(0.22))
                if reading.fill > 0 {
                    Capsule().fill(reading.tone).frame(width: max(5, space.size.width * reading.fill)).widgetAccentable()
                }
            }
        }.frame(height: 5)
    }
}

struct CellView: View {
    let cell: Cell, now: Date, showsReset: Bool
    var body: some View {
        let reading = Reading(cell, at: now)
        HStack(spacing: 5) {
            Meter(reading: reading)
            Text(reading.text).font(.system(size: 11, weight: reading.muted ? .regular : .semibold).monospacedDigit())
                .foregroundStyle(reading.muted ? .secondary : .primary)
                .lineLimit(1).minimumScaleFactor(0.7).frame(width: 36, alignment: .trailing)
            if showsReset {
                Text(reading.reset).font(.system(size: 10).monospacedDigit()).foregroundStyle(.secondary)
                    .fixedSize().frame(width: 39, alignment: .trailing)
            }
        }
    }
}

struct AccountRow: View {
    let account: Account, now: Date, nameWidth: CGFloat, height: CGFloat
    var columns: [String] = [], showsReset = false, resetsWidth: CGFloat?

    var spoken: String {
        let cells = account.cells.enumerated().compactMap { index, cell in
            cell.map { (columns.indices.contains(index) ? columns[index] + " " : "") + Reading($0, at: now).spoken }
        }
        return account.name + ", " + (account.problem.map { "not read: \($0)" } ?? cells.joined(separator: ", "))
            + (resetsWidth == nil ? "" : ResetCount(account.resets, at: now).spoken)
    }

    var body: some View {
        HStack(spacing: 6) {
            Text(account.name).font(.system(size: 11, weight: .medium)).lineLimit(1).minimumScaleFactor(0.75).truncationMode(.middle)
                .frame(width: nameWidth, alignment: .leading)
            if let resetsWidth {
                Text(ResetCount(account.resets, at: now).text).font(.system(size: 10).monospacedDigit())
                    .foregroundStyle(.secondary).lineLimit(1).minimumScaleFactor(0.7)
                    .frame(width: resetsWidth, alignment: .leading)
            }
            if let problem = account.problem {
                Text(problem).font(.system(size: 10)).foregroundStyle(.secondary).lineLimit(1)
                    .frame(maxWidth: .infinity, alignment: .trailing)
            } else {
                ForEach(Array(account.cells.enumerated()), id: \.offset) { _, cell in
                    if let cell { CellView(cell: cell, now: now, showsReset: showsReset) } else { Color.clear }
                }
            }
        }
        .frame(height: height).accessibilityElement(children: .ignore).accessibilityLabel(spoken)
    }
}

struct Heading: View {
    let title: String
    var columns: [String] = [], more = 0, nameWidth: CGFloat = 0, resetsWidth: CGFloat?
    /// Puts the refresh control at the end, over the last column: beside the columns it would push
    /// their names away from the figures below.
    var control: RefreshControl?
    var body: some View {
        HStack(spacing: 6) {
            Text(title + (more > 0 ? " +\(more)" : "")).fixedSize()
                .frame(width: columns.isEmpty && resetsWidth == nil ? nil : nameWidth, alignment: .leading)
            if let resetsWidth { Text("Resets").fixedSize().frame(width: resetsWidth, alignment: .leading) }
            ForEach(columns, id: \.self) {
                Text($0).lineLimit(1).minimumScaleFactor(0.7)
                    .padding(.trailing, control != nil && $0 == columns.last ? 72 : 0)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            if columns.isEmpty { Spacer(minLength: 0) }
        }.font(.system(size: 10, weight: .semibold)).foregroundStyle(.secondary)
            .frame(maxHeight: .infinity).overlay(alignment: .trailing) { control }
    }
}

struct RefreshControl: View {
    let snapshot: Snapshot?, now: Date

    /// Without AM or PM: it is shown only while the read is about an hour old.
    func clock(_ date: Date) -> String {
        date.formatted(.dateTime.hour(.defaultDigits(amPM: .omitted)).minute())
    }

    var body: some View {
        HStack(spacing: 4) {
            if let observed = Store.date(snapshot?.observed_at) {
                let old = now.timeIntervalSince(observed) > 65 * 60
                if old { Image(systemName: "exclamationmark.triangle.fill").font(.system(size: 9)).foregroundStyle(Tone.warning) }
                Text(old ? largestUnit(remaining(observed, now)) + " ago" : clock(observed))
                    .font(.system(size: 10).monospacedDigit()).foregroundStyle(.secondary).fixedSize()
                    .accessibilityLabel(old ? "Old data, read \(remaining(observed, now)) ago" : "Read at \(clock(observed))")
            }
            Button(intent: RefreshIntent()) {
                Image(systemName: "arrow.clockwise").font(.system(size: 10, weight: .bold)).frame(width: 20, height: 18)
                    .background(.primary.opacity(0.1), in: RoundedRectangle(cornerRadius: 6))
            }.buttonStyle(.plain).accessibilityLabel("Refresh")
        }
    }
}

struct More: View {
    let count: Int, height: CGFloat
    var body: some View {
        Text("+\(count) more").font(.system(size: 10)).foregroundStyle(.secondary)
            .frame(maxWidth: .infinity, alignment: .leading).frame(height: height)
    }
}

// MARK: - Sizes

/// Splits rows to fit `capacity` lines, the last of which says how many were left out.
func fit<T>(_ rows: [T], _ capacity: Int) -> (shown: [T], left: Int) {
    rows.count <= capacity ? (rows, 0) : (Array(rows.prefix(capacity - 1)), rows.count - capacity + 1)
}

struct Column: View {
    let rows: [Account], now: Date, nameWidth: CGFloat, height: CGFloat, capacity: Int
    var columns: [String] = []
    var body: some View {
        let part = fit(rows, capacity)
        ForEach(Array(part.shown.enumerated()), id: \.offset) { _, row in
            AccountRow(account: row, now: now, nameWidth: nameWidth, height: height, columns: columns)
        }
        if part.left > 0 { More(count: part.left, height: height) }
    }
}

/// Where there is no room for columns, an account with two limits takes two lines, each with its name.
func lines(_ section: Vendor, _ account: Account) -> [Account] {
    guard !section.columns.isEmpty, account.problem == nil else { return [account] }
    return zip(section.columns, account.cells).compactMap { column, cell in
        cell.map { Account(name: account.name + " " + column, problem: nil, cells: [$0]) }
    }
}

struct SmallView: View {
    let snapshot: Snapshot, now: Date

    /// Whole accounts only: "+N more" counts accounts, and half of one would be in neither part.
    var plan: (shown: [Account], left: Int) {
        let groups = snapshot.sections.flatMap { section in section.rows.map { lines(section, $0) } }
        let capacity = groups.joined().count <= 8 ? 8 : 7
        var shown: [Account] = [], left = groups.count
        for group in groups {
            if shown.count + group.count > capacity { break }
            shown += group
            left -= 1
        }
        return (shown, left)
    }

    var body: some View {
        let part = plan, named = part.shown.contains { $0.name.contains(" ") }
        VStack(spacing: 0) {
            Heading(title: "Limits", control: RefreshControl(snapshot: snapshot, now: now)).frame(height: 18)
            ForEach(Array(part.shown.enumerated()), id: \.offset) { _, row in
                AccountRow(account: row, now: now, nameWidth: named ? 76 : 58, height: 15)
            }
            if part.left > 0 { More(count: part.left, height: 15) }
        }
    }
}

struct MediumView: View {
    let snapshot: Snapshot, now: Date
    var body: some View {
        // A vendor with named columns takes the right half; without one the accounts fill both.
        let split = snapshot.sections.last { !$0.columns.isEmpty }
        let others = snapshot.sections.filter { $0.title != split?.title }
            .flatMap { section in section.rows.flatMap { lines(section, $0) } }
        let left = split == nil ? Array(others.prefix(7)) : others
        let control = RefreshControl(snapshot: snapshot, now: now)
        HStack(alignment: .top, spacing: 14) {
            if !others.isEmpty {
                VStack(spacing: 0) {
                    Heading(title: "Limits", control: control).frame(height: 18)
                    Column(rows: left, now: now, nameWidth: 58, height: 17, capacity: 7)
                }
            }
            VStack(spacing: 0) {
                if let split {
                    Heading(title: split.title, columns: split.columns, more: split.more_columns, nameWidth: 29,
                            control: others.isEmpty ? control : nil).frame(height: 18)
                    Column(rows: split.rows, now: now, nameWidth: 29, height: 17, capacity: 7, columns: split.columns)
                } else {
                    Color.clear.frame(height: 18)
                    Column(rows: Array(others.dropFirst(7)), now: now, nameWidth: 58, height: 17, capacity: 7)
                }
            }
        }
    }
}

struct LargeView: View {
    let snapshot: Snapshot, now: Date

    /// Rows per section that fit the height, filled in reading order.
    func plan(_ height: CGFloat) -> (shown: [(Vendor, [Account])], left: Int) {
        let total = snapshot.sections.reduce(0) { $0 + $1.rows.count }
        let capacity = max(1, Int((height - CGFloat(snapshot.sections.count) * 24 + 4) / 16.5))
        let fitting = total <= capacity ? total : capacity - 1
        var budget = fitting, shown: [(Vendor, [Account])] = []
        for section in snapshot.sections where budget > 0 {
            let rows = Array(section.rows.prefix(budget))
            shown.append((section, rows))
            budget -= rows.count
        }
        return (shown, total - fitting)
    }

    var body: some View {
        GeometryReader { space in
            let part = plan(space.size.height)
            let control = RefreshControl(snapshot: snapshot, now: now)
            VStack(spacing: 0) {
                ForEach(Array(part.shown.enumerated()), id: \.offset) { index, item in
                    let (section, rows) = item
                    let resets: CGFloat? = rows.contains { $0.resets != nil } ? 82 : nil
                    Heading(title: section.title, columns: section.columns, more: section.more_columns, nameWidth: 62,
                            resetsWidth: resets, control: index == 0 ? control : nil)
                        .frame(height: 20).padding(.top, index == 0 ? 0 : 4)
                    ForEach(Array(rows.enumerated()), id: \.offset) { _, row in
                        AccountRow(account: row, now: now, nameWidth: 62, height: 16.5, columns: section.columns,
                                   showsReset: section.columns.isEmpty, resetsWidth: resets)
                    }
                }
                if part.left > 0 { More(count: part.left, height: 16.5) }
            }
        }
    }
}

struct RootView: View {
    @Environment(\.widgetFamily) var family
    let entry: Entry
    var body: some View {
        Group {
            if let snapshot = entry.snapshot, !snapshot.sections.isEmpty {
                switch family {
                case .systemSmall: SmallView(snapshot: snapshot, now: entry.date)
                case .systemMedium: MediumView(snapshot: snapshot, now: entry.date)
                default: LargeView(snapshot: snapshot, now: entry.date)
                }
            } else {
                VStack(spacing: 8) {
                    Text("No data yet").font(.system(size: 12)).foregroundStyle(.secondary)
                    RefreshControl(snapshot: nil, now: entry.date)
                }.frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .invalidatableContent()
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
        .padding(13)
        .containerBackground(.background, for: .widget)
    }
}

@main struct CodeLimitWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "code-limit", provider: Provider()) { RootView(entry: $0) }
            .configurationDisplayName("Code Limit")
            .description("Usage limits of your Claude Code, Codex and agy accounts.")
            .supportedFamilies([.systemSmall, .systemMedium, .systemLarge])
            .contentMarginsDisabled()
    }
}
