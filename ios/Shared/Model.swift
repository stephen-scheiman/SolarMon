import Foundation

// The parts of the server's /api/live and /api/energy answers the app shows.
// Every field is optional so an older or newer server never stops the app decoding.

struct LiveView: Decodable {
    var status: Status?
    var solar: Solar?
    var battery: Battery?
    var inverter: Inverter?
    var generator: Generator?
    var loads: Loads?
    var events: [Event]?
    var trends: [String: [[Double]]]?

    struct Status: Decodable {
        var age_s: Double?
        var stale: Bool?
        var waiting: Bool?
    }

    struct Solar: Decodable {
        var controllers: [Controller]?
        var total_pv_w: Double?
        var total_charge_w: Double?
        var kwh_today: Double?
    }

    struct Controller: Decodable, Identifiable {
        var port: Int
        var name: String?
        var online: Bool?
        var mode: String?
        var pv_power_w: Double?
        var charge_power_w: Double?
        var kwh_today: Double?
        var peak_today_w: Double?
        var errors: [String]?
        var id: Int { port }
    }

    struct Battery: Decodable {
        var present: Bool?
        var soc_pct: Double?
        var voltage_v: Double?
        var current_a: Double?
        var power_w: Double?
        var state: String?
        var eta: String?
        var remaining_ah: Double?
        var capacity_ah: Double?
        var band: Band?
        struct Band: Decodable { var key: String; var label: String }
    }

    struct Inverter: Decodable {
        var present: Bool?
        var mode: String?
        var load_w: Double?
        var errors: [String]?
        var warnings: [String]?
        var temps: Temps?
        struct Temps: Decodable { var hottest_c: Double? }
    }

    struct Generator: Decodable {
        var present: Bool?
        var status: String?
        var running: Bool?
        var available: Bool?
        var start: String?
        var start_requested: Bool?
        var power_w: Double?
        var charging_a: Double?
    }

    struct Loads: Decodable {
        var power_w: Double?
        var kwh_today: Double?
        var peak_today_w: Double?
    }

    struct Event: Decodable, Identifiable, Hashable {
        var ts: String
        var kind: String?
        var description: String?
        var severity: String?
        var id: String { ts + (description ?? "") }
        var date: Date? { parseISO(ts) }
    }

    /// Points of one trend series (unix seconds, value), oldest first.
    func trend(_ key: String) -> [(Date, Double)] {
        (trends?[key] ?? []).compactMap { p in
            p.count >= 2 ? (Date(timeIntervalSince1970: p[0]), p[1]) : nil
        }
    }
}

struct EnergyReply: Decodable {
    var days: [Day]
    struct Day: Decodable {
        var day: String
        var solar_kwh: Double?
        var load_kwh: Double?
        var generator_hours: Double?
        var generator_kwh: Double?
        var generator_starts: Int?
        var soc_min: Double?
        var soc_max: Double?
    }
}

/// The server sends ISO 8601 times with microseconds, which ISO8601DateFormatter can't read.
func parseISO(_ s: String) -> Date? {
    var t = s
    if let dot = t.firstIndex(of: "."), let end = t[dot...].firstIndex(where: { $0 == "+" || $0 == "-" || $0 == "Z" }) {
        let frac = t[t.index(after: dot)..<end]
        t.replaceSubrange(dot..<end, with: "." + frac.prefix(3))
    }
    let f = ISO8601DateFormatter()
    f.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    if let d = f.date(from: t) { return d }
    f.formatOptions = [.withInternetDateTime]
    return f.date(from: t)
}
