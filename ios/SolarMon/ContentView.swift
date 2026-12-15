import SwiftUI
import Charts

struct ContentView: View {
    @Environment(LiveStore.self) private var store
    @State private var showSettings = false

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(spacing: 14) {
                    StatusLine()
                    if let v = store.view {
                        if !store.alerts.isEmpty { AlertsCard(alerts: store.alerts) }
                        BatteryCard(view: v)
                        SolarCard(view: v)
                        GeneratorCard(generator: v.generator, today: store.today)
                        EventsCard(events: v.events ?? [])
                    } else if store.error == nil {
                        ProgressView().padding(.top, 80)
                    }
                }
                .padding(.horizontal)
                .padding(.bottom, 24)
            }
            .background(Color(.systemGroupedBackground))
            .refreshable { await store.refresh(force: true) }
            .navigationTitle("SolarMon")
            .toolbar {
                Button { showSettings = true } label: { Image(systemName: "gearshape") }
                    .accessibilityLabel("Settings")
            }
            .sheet(isPresented: $showSettings) { SettingsView() }
        }
    }
}

// MARK: - Pieces

struct Card<Content: View>: View {
    var title: String?
    var systemImage: String?
    var tint: Color = .secondary
    @ViewBuilder var content: Content

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            if let title {
                Label(title, systemImage: systemImage ?? "circle")
                    .font(.subheadline.weight(.semibold))
                    .foregroundStyle(tint)
            }
            content
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding()
        .background(Color(.secondarySystemGroupedBackground), in: RoundedRectangle(cornerRadius: 16))
    }
}

struct StatusLine: View {
    @Environment(LiveStore.self) private var store

    var body: some View {
        HStack(spacing: 6) {
            Circle().fill(color).frame(width: 8, height: 8)
            Text(text).font(.footnote).foregroundStyle(.secondary)
            Spacer()
        }
        .padding(.top, 4)
    }

    private var stale: Bool { store.view?.status?.stale == true }
    private var color: Color { store.error != nil ? .red : stale ? .orange : store.view == nil ? .gray : .green }
    private var text: String {
        if let e = store.error { return e }
        guard let s = store.view?.status else { return "Connecting…" }
        return stale ? "Stream stale · last data \(Fmt.ago(s.age_s))" : "Live · data \(Fmt.ago(s.age_s))"
    }
}

struct AlertsCard: View {
    var alerts: [LiveStore.Alert]

    var body: some View {
        Card(title: "Needs a look", systemImage: "exclamationmark.triangle.fill", tint: alerts.contains { $0.level == .error } ? .red : .orange) {
            ForEach(alerts) { a in
                Label(a.text, systemImage: a.level == .error ? "xmark.octagon.fill" : "exclamationmark.circle.fill")
                    .font(.callout)
                    .foregroundStyle(a.level == .error ? .red : .orange)
            }
        }
    }
}

// MARK: - Battery and power flow

struct BatteryCard: View {
    var view: LiveView

    var body: some View {
        let b = view.battery
        Card {
            HStack(spacing: 20) {
                SOCRing(soc: b?.soc_pct, lineWidth: 14)
                    .frame(width: 120, height: 120)
                VStack(alignment: .leading, spacing: 6) {
                    Text(stateText(b)).font(.title3.weight(.semibold))
                    if let w = b?.power_w {
                        Text("\(w >= 0 ? "In" : "Out") \(Fmt.watts(w))").font(.headline).foregroundStyle(w >= 0 ? .green : .primary)
                    }
                    if let eta = b?.eta { Text(eta).font(.subheadline).foregroundStyle(.secondary) }
                    if let v = b?.voltage_v {
                        Text(String(format: "%.1f V", v) + (b?.band.map { " · \($0.label)" } ?? ""))
                            .font(.footnote).foregroundStyle(.secondary)
                    }
                }
                Spacer(minLength: 0)
            }
            Divider()
            FlowRow(view: view)
        }
    }

    private func stateText(_ b: LiveView.Battery?) -> String {
        guard let s = b?.state, !s.isEmpty else { return "Battery" }
        return s.prefix(1).uppercased() + s.dropFirst()
    }
}

struct FlowRow: View {
    var view: LiveView

    var body: some View {
        let gen = view.generator
        HStack {
            node("Solar", "sun.max.fill", Palette.solar, view.solar?.total_pv_w)
            arrow(active: (view.solar?.total_pv_w ?? 0) > 0)
            node("Loads", "house.fill", Palette.load, view.loads?.power_w ?? view.inverter?.load_w)
            if gen?.present == true {
                arrow(active: gen?.running == true, reversed: true)
                node("Generator", "bolt.fill", Palette.generator, gen?.running == true ? gen?.power_w : nil, off: gen?.running != true)
            }
        }
    }

    private func node(_ name: String, _ icon: String, _ color: Color, _ w: Double?, off: Bool = false) -> some View {
        VStack(spacing: 4) {
            Image(systemName: icon).font(.title3).foregroundStyle(off ? .secondary : color)
            Text(off ? "Off" : Fmt.watts(w)).font(.callout.weight(.semibold)).monospacedDigit()
            Text(name).font(.caption).foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity)
    }

    private func arrow(active: Bool, reversed: Bool = false) -> some View {
        Image(systemName: reversed ? "arrow.left" : "arrow.right")
            .font(.caption.weight(.bold))
            .foregroundStyle(active ? Color.primary : Color.secondary.opacity(0.3))
    }
}

// MARK: - Solar

struct SolarCard: View {
    var view: LiveView

    var body: some View {
        let s = view.solar
        Card(title: "Solar", systemImage: "sun.max.fill", tint: Palette.solar) {
            HStack(alignment: .firstTextBaseline) {
                Text(Fmt.kwh(s?.kwh_today)).font(.system(size: 34, weight: .bold, design: .rounded)).monospacedDigit()
                Text("today").foregroundStyle(.secondary)
                Spacer()
                Text(Fmt.watts(s?.total_pv_w)).font(.title3.weight(.semibold)).monospacedDigit()
            }
            ForEach(s?.controllers ?? []) { c in
                HStack {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(c.name ?? "Port \(c.port)").font(.callout.weight(.medium))
                        Text([c.mode, c.peak_today_w.map { "peak \(Fmt.watts($0))" }].compactMap { $0 }.joined(separator: " · "))
                            .font(.caption).foregroundStyle(.secondary)
                    }
                    Spacer()
                    VStack(alignment: .trailing, spacing: 2) {
                        Text(Fmt.kwh(c.kwh_today)).font(.callout.weight(.medium)).monospacedDigit()
                        Text(Fmt.watts(c.pv_power_w)).font(.caption).foregroundStyle(.secondary).monospacedDigit()
                    }
                }
            }
            SolarChart(view: view)
        }
    }
}

struct SolarChart: View {
    var view: LiveView

    var body: some View {
        let series = (view.solar?.controllers ?? []).map { c in (c.name ?? "Port \(c.port)", view.trend("pv_w:\(c.port)")) }
        if series.contains(where: { !$0.1.isEmpty }) {
            Chart {
                ForEach(series, id: \.0) { name, points in
                    ForEach(points, id: \.0) { t, w in
                        AreaMark(x: .value("Time", t), y: .value("W", w), stacking: .standard)
                            .foregroundStyle(by: .value("Array", name))
                    }
                }
            }
            .chartForegroundStyleScale(range: [Palette.solar, Color.yellow])
            .chartLegend(position: .bottom, spacing: 4)
            .chartYAxis { AxisMarks(position: .leading) }
            .frame(height: 110)
            Text("Last 15 minutes").font(.caption2).foregroundStyle(.secondary)
        }
    }
}

// MARK: - Generator

struct GeneratorCard: View {
    var generator: LiveView.Generator?
    var today: EnergyReply.Day?

    var body: some View {
        if let g = generator, g.present == true {
            Card(title: "Generator", systemImage: "bolt.fill", tint: Palette.generator) {
                HStack {
                    Text(g.status ?? "—").font(.title3.weight(.semibold))
                        .foregroundStyle(g.running == true ? Palette.generator : .primary)
                    Spacer()
                    if g.running == true { Text(Fmt.watts(g.power_w)).font(.title3.weight(.semibold)).monospacedDigit() }
                }
                if let sub = subtitle(g) { Text(sub).font(.subheadline).foregroundStyle(.secondary) }
                if let d = today {
                    HStack {
                        stat("Run today", Fmt.hours(d.generator_hours))
                        stat("Starts", "\(d.generator_starts ?? 0)")
                        stat("Energy", Fmt.kwh(d.generator_kwh))
                    }
                }
            }
        }
    }

    private func subtitle(_ g: LiveView.Generator) -> String? {
        if g.running == true {
            let how = g.start == "auto" ? "Auto start" : g.start == "manual" ? "Manual start" : nil
            let amps = g.charging_a.map { String(format: "charging %.0f A", $0) }
            return [how, amps].compactMap { $0 }.joined(separator: " · ")
        }
        if g.start_requested == true { return "Auto start requested, waiting for AC" }
        return nil
    }

    private func stat(_ label: String, _ value: String) -> some View {
        VStack(alignment: .leading, spacing: 2) {
            Text(value).font(.callout.weight(.semibold)).monospacedDigit()
            Text(label).font(.caption).foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

// MARK: - Events

struct EventsCard: View {
    var events: [LiveView.Event]

    var body: some View {
        Card(title: "Recent events", systemImage: "list.bullet", tint: .secondary) {
            if events.isEmpty {
                Text("Nothing since the server started").font(.callout).foregroundStyle(.secondary)
            }
            ForEach(events.prefix(8)) { e in
                HStack(alignment: .top, spacing: 10) {
                    Circle().fill(color(e.severity)).frame(width: 7, height: 7).padding(.top, 6)
                    VStack(alignment: .leading, spacing: 2) {
                        Text(short(e.description ?? e.kind ?? "")).font(.callout)
                        Text(Fmt.time(e.date)).font(.caption).foregroundStyle(.secondary)
                    }
                }
            }
        }
    }

    /// "Shop Panels (charge controller, port 02): charger mode Silent → Bulk" → "Shop Panels: charger mode Silent → Bulk"
    private func short(_ text: String) -> String {
        text.replacingOccurrences(of: #" \([^)]*port \d+\)"#, with: "", options: .regularExpression)
    }

    private func color(_ severity: String?) -> Color {
        switch severity {
        case "error", "critical": return .red
        case "warning": return .orange
        default: return .secondary.opacity(0.5)
        }
    }
}
