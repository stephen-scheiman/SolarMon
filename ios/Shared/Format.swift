import SwiftUI

enum Fmt {
    /// 480 W, 1.25 kW
    static func watts(_ w: Double?) -> String {
        guard let w else { return "—" }
        let a = abs(w)
        return a >= 1000 ? String(format: "%.2f kW", a / 1000) : "\(Int(a.rounded())) W"
    }

    static func kwh(_ v: Double?) -> String {
        guard let v else { return "—" }
        return v >= 10 ? String(format: "%.0f kWh", v) : String(format: "%.1f kWh", v)
    }

    static func pct(_ v: Double?) -> String {
        guard let v else { return "—" }
        return "\(Int(v.rounded()))%"
    }

    static func hours(_ h: Double?) -> String {
        guard let h, h > 0 else { return "0 h" }
        if h < 1 { return "\(Int((h * 60).rounded())) min" }
        return String(format: "%.1f h", h)
    }

    static func ago(_ seconds: Double?) -> String {
        guard let s = seconds else { return "" }
        if s < 60 { return "\(Int(s)) s ago" }
        if s < 3600 { return "\(Int(s / 60)) min ago" }
        return String(format: "%.1f h ago", s / 3600)
    }

    static func time(_ d: Date?) -> String {
        guard let d else { return "" }
        if Calendar.current.isDateInToday(d) { return d.formatted(date: .omitted, time: .shortened) }
        return d.formatted(.dateTime.month(.abbreviated).day().hour().minute())
    }
}

enum Palette {
    static let solar = Color.orange
    static let battery = Color.green
    static let load = Color.blue
    static let generator = Color.purple

    /// SOC colour: matches the dashboard's battery bands, by SOC since LiFePO4 voltage is flat.
    static func soc(_ v: Double?) -> Color {
        guard let v else { return .gray }
        if v < 20 { return .red }
        if v < 40 { return .orange }
        return .green
    }
}
