import Foundation
import Observation
import WidgetKit

/// Polls the server while the app is on screen: /api/live every 5 s, today's energy every minute.
/// The server gzips its answers, so a minute of polling costs about 50 KB of the VM's egress.
@MainActor @Observable
final class LiveStore {
    var view: LiveView?
    var today: EnergyReply.Day?
    var error: String?
    var lastUpdate: Date?

    private var task: Task<Void, Never>?
    private var lastEnergy: Date = .distantPast

    func start() {
        guard task == nil else { return }
        task = Task { [weak self] in
            while !Task.isCancelled {
                await self?.refresh()
                try? await Task.sleep(for: .seconds(5))
            }
        }
    }

    func stop() {
        task?.cancel()
        task = nil
        WidgetCenter.shared.reloadAllTimelines()
    }

    func refresh(force: Bool = false) async {
        let api = API()
        do {
            view = try await api.live()
            lastUpdate = .now
            error = nil
        } catch {
            self.error = Self.describe(error)
        }
        if force || Date.now.timeIntervalSince(lastEnergy) > 60 {
            if let e = try? await api.energy(days: 1) {
                today = e.days.last
                lastEnergy = .now
            }
        }
    }

    static func describe(_ error: Error) -> String {
        if let u = error as? URLError {
            switch u.code {
            case .cannotFindHost, .cannotConnectToHost, .timedOut, .notConnectedToInternet, .networkConnectionLost:
                return "Can't reach \(Server.current.host ?? "the server"). Is Tailscale connected?"
            default: break
            }
        }
        return error.localizedDescription
    }

    /// Things worth a look, worst first.
    var alerts: [Alert] {
        guard let v = view else { return [] }
        var out: [Alert] = []
        if let s = v.status, s.stale == true || s.waiting == true {
            out.append(Alert(level: .error, text: s.waiting == true
                ? "No data from the MATE3s yet"
                : "No data for \(Fmt.ago(s.age_s).replacingOccurrences(of: " ago", with: ""))"))
        }
        for e in v.inverter?.errors ?? [] { out.append(Alert(level: .error, text: "Inverter: \(e)")) }
        for c in v.solar?.controllers ?? [] {
            for e in c.errors ?? [] { out.append(Alert(level: .error, text: "\(c.name ?? "Controller"): \(e)")) }
            if c.online == false { out.append(Alert(level: .warning, text: "\(c.name ?? "Controller") is offline")) }
        }
        if let b = v.battery, b.present == true {
            if let soc = b.soc_pct, soc < 20 { out.append(Alert(level: .error, text: "Battery at \(Fmt.pct(soc))")) }
            else if let soc = b.soc_pct, soc < 40 { out.append(Alert(level: .warning, text: "Battery at \(Fmt.pct(soc))")) }
            if let band = b.band, band.key == "critical" || band.key == "over" {
                out.append(Alert(level: .error, text: "Battery voltage: \(band.label)"))
            }
        }
        for w in v.inverter?.warnings ?? [] { out.append(Alert(level: .warning, text: "Inverter: \(w)")) }
        if let g = v.generator, g.start_requested == true, g.running != true {
            out.append(Alert(level: .warning, text: "Generator start requested, waiting for AC"))
        }
        return out
    }

    struct Alert: Identifiable, Hashable {
        enum Level { case error, warning }
        var level: Level
        var text: String
        var id: String { text }
    }
}
