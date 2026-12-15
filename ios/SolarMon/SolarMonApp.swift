import SwiftUI

@main
struct SolarMonApp: App {
    @State private var store = LiveStore()
    @Environment(\.scenePhase) private var phase

    var body: some Scene {
        WindowGroup {
            ContentView()
                .environment(store)
        }
        .onChange(of: phase, initial: true) { _, p in
            // Poll only while on screen: the VM's free tier allows 1 GB of egress a month
            if p == .active { store.start() } else { store.stop() }
        }
    }
}
