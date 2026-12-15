import Foundation

enum Server {
    /// Built-in address, from Info.plist (SolarMonServer). Over Tailscale's MagicDNS this
    /// is the cloud VM. The app can override it in Settings; widgets always use this one.
    static var defaultURL: String {
        (Bundle.main.object(forInfoDictionaryKey: "SolarMonServer") as? String) ?? "http://solarmon-vm:8080"
    }

    static let overrideKey = "serverURL"

    static var current: URL {
        let saved = UserDefaults.standard.string(forKey: overrideKey)?.trimmingCharacters(in: .whitespaces)
        return URL(string: (saved?.isEmpty == false ? saved! : defaultURL)) ?? URL(string: defaultURL)!
    }
}

enum APIError: LocalizedError {
    case http(Int)
    var errorDescription: String? {
        switch self {
        case .http(let code): return "The server answered \(code)."
        }
    }
}

struct API {
    var base: URL = Server.current

    private static let session: URLSession = {
        let c = URLSessionConfiguration.default
        c.timeoutIntervalForRequest = 10
        c.requestCachePolicy = .reloadIgnoringLocalCacheData
        c.waitsForConnectivity = false
        return URLSession(configuration: c)
    }()

    private func get<T: Decodable>(_ path: String, _ query: [URLQueryItem] = []) async throws -> T {
        var c = URLComponents(url: base.appendingPathComponent(path), resolvingAgainstBaseURL: false)!
        if !query.isEmpty { c.queryItems = query }
        let (data, response) = try await Self.session.data(from: c.url!)
        if let h = response as? HTTPURLResponse, h.statusCode != 200 { throw APIError.http(h.statusCode) }
        return try JSONDecoder().decode(T.self, from: data)
    }

    func live() async throws -> LiveView { try await get("api/live") }

    func energy(days: Int) async throws -> EnergyReply {
        try await get("api/energy", [URLQueryItem(name: "days", value: String(days))])
    }
}
