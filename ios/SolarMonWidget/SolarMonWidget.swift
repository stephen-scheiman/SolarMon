import SwiftUI
import WidgetKit

struct Snapshot {
    var soc: Double?
    var batteryW: Double?
    var solarW: Double?
    var solarKWh: Double?
    var loadW: Double?
    var generatorRunning: Bool = false
    var stale: Bool = false

    static let sample = Snapshot(soc: 72, batteryW: 1250, solarW: 3400, solarKWh: 8.4, loadW: 620)

    init(soc: Double?, batteryW: Double?, solarW: Double?, solarKWh: Double?, loadW: Double?) {
        self.soc = soc; self.batteryW = batteryW; self.solarW = solarW; self.solarKWh = solarKWh; self.loadW = loadW
    }

    init(_ v: LiveView) {
        soc = v.battery?.soc_pct
        batteryW = v.battery?.power_w
        solarW = v.solar?.total_pv_w
        solarKWh = v.solar?.kwh_today
        loadW = v.loads?.power_w ?? v.inverter?.load_w
        generatorRunning = v.generator?.running == true
        stale = v.status?.stale == true
    }
}

struct Entry: TimelineEntry {
    var date: Date
    var snapshot: Snapshot?
}

struct Provider: TimelineProvider {
    func placeholder(in context: Context) -> Entry { Entry(date: .now, snapshot: .sample) }

    func getSnapshot(in context: Context, completion: @escaping (Entry) -> Void) {
        if context.isPreview { return completion(placeholder(in: context)) }
        Task { completion(await fetch()) }
    }

    func getTimeline(in context: Context, completion: @escaping (Timeline<Entry>) -> Void) {
        Task {
            let entry = await fetch()
            // iOS allows a widget roughly 40-70 refreshes a day; every 15 min stays inside that
            completion(Timeline(entries: [entry], policy: .after(.now.addingTimeInterval(15 * 60))))
        }
    }

    private func fetch() async -> Entry {
        // Widgets can't see the app's settings without an App Group, which free signing lacks
        let v = try? await API(base: URL(string: Server.defaultURL)!).live()
        return Entry(date: .now, snapshot: v.map(Snapshot.init))
    }
}

struct WidgetView: View {
    @Environment(\.widgetFamily) private var family
    var entry: Entry

    var body: some View {
        Group {
            switch family {
            case .accessoryCircular: circular
            case .accessoryRectangular: rectangular
            case .accessoryInline: Text(inline)
            case .systemMedium: medium
            default: small
            }
        }
        .containerBackground(.fill.tertiary, for: .widget)
    }

    private var s: Snapshot? { entry.snapshot }

    private var updated: some View {
        Text(s == nil ? "Offline" : (s!.stale ? "Stale · " : "") + entry.date.formatted(date: .omitted, time: .shortened))
            .font(.caption2).foregroundStyle(s == nil || s!.stale ? .orange : .secondary)
    }

    private var small: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                SOCRing(soc: s?.soc, lineWidth: 7).frame(width: 64, height: 64)
                Spacer()
            }
            line("sun.max.fill", Palette.solar, Fmt.watts(s?.solarW))
            // The icon says charging or discharging; "Charging 1.25 kW" doesn't fit
            line(batteryIcon, Palette.battery, s?.batteryW.map { Fmt.watts($0) } ?? "—")
            Spacer(minLength: 0)
            updated
        }
    }

    private var medium: some View {
        HStack(spacing: 16) {
            SOCRing(soc: s?.soc, lineWidth: 10).frame(width: 100, height: 100)
            VStack(alignment: .leading, spacing: 6) {
                line("sun.max.fill", Palette.solar, "\(Fmt.watts(s?.solarW)) · \(Fmt.kwh(s?.solarKWh)) today")
                line(batteryIcon, Palette.battery, batteryText)
                line("house.fill", Palette.load, Fmt.watts(s?.loadW))
                if s?.generatorRunning == true { line("bolt.fill", Palette.generator, "Generator running") }
                Spacer(minLength: 0)
                updated
            }
            Spacer(minLength: 0)
        }
    }

    private var circular: some View {
        Gauge(value: (s?.soc ?? 0) / 100) {
            Image(systemName: "battery.75percent")
        } currentValueLabel: {
            Text(s?.soc.map { "\(Int($0))" } ?? "—")
        }
        .gaugeStyle(.accessoryCircularCapacity)
    }

    private var rectangular: some View {
        VStack(alignment: .leading) {
            Text("Battery \(Fmt.pct(s?.soc))").font(.headline)
            Text(batteryText)
            Text("Solar \(Fmt.watts(s?.solarW)) · \(Fmt.kwh(s?.solarKWh))")
        }
    }

    private var inline: String { "\(Fmt.pct(s?.soc)) · ☀︎ \(Fmt.watts(s?.solarW))" }

    private var batteryIcon: String { (s?.batteryW ?? 0) >= 0 ? "battery.100percent.bolt" : "battery.50percent" }
    private var batteryText: String {
        guard let w = s?.batteryW else { return "—" }
        return "\(w >= 0 ? "Charging" : "Using") \(Fmt.watts(w))"
    }

    private func line(_ icon: String, _ color: Color, _ text: String) -> some View {
        Label { Text(text).font(.caption.weight(.medium)).monospacedDigit().lineLimit(1) } icon: {
            Image(systemName: icon).foregroundStyle(color)
        }
    }
}

struct SolarMonWidget: Widget {
    var body: some WidgetConfiguration {
        StaticConfiguration(kind: "SolarMonWidget", provider: Provider()) { WidgetView(entry: $0) }
            .configurationDisplayName("SolarMon")
            .description("Battery charge, solar and loads.")
            .supportedFamilies([.systemSmall, .systemMedium, .accessoryCircular, .accessoryRectangular, .accessoryInline])
    }
}

@main
struct SolarMonWidgets: WidgetBundle {
    var body: some Widget { SolarMonWidget() }
}
