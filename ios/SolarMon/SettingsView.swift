import SwiftUI

struct SettingsView: View {
    @Environment(\.dismiss) private var dismiss
    @Environment(LiveStore.self) private var store
    @AppStorage(Server.overrideKey) private var serverURL = ""

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    TextField(Server.defaultURL, text: $serverURL)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                } header: {
                    Text("Server")
                } footer: {
                    Text("Leave empty for \(Server.defaultURL), the cloud VM over Tailscale. The phone needs the Tailscale app connected. Widgets always use the built-in address.")
                }
            }
            .navigationTitle("Settings")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                Button("Done") {
                    Task { await store.refresh(force: true) }
                    dismiss()
                }
            }
        }
    }
}
