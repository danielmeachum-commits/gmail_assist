import SwiftUI

@main
struct PhoneApp: App {
    @AppStorage(Setup.addressKey) private var address = ""
    // Made at launch, also when iOS starts the app in the background for the watch.
    private let relay = WatchRelay.shared

    var body: some Scene {
        WindowGroup {
            if let url = DashboardClient.address(from: address) {
                DashboardScreen(url: url) { address = "" }.id(url)
            } else {
                SetupScreen { address = $0.absoluteString }
            }
        }
    }
}

enum Setup {
    static let addressKey = "dashboardAddress"
    static var client: DashboardClient? {
        DashboardClient.address(from: UserDefaults.standard.string(forKey: addressKey) ?? "").map(DashboardClient.init(base:))
    }
}

/// Asks for the dashboard's address, once, and checks that it answers.
struct SetupScreen: View {
    let done: (URL) -> Void
    @State private var text = ""
    @State private var problem: String?
    @State private var checking = false

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    TextField("host.tailnet.ts.net", text: $text)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                        .onSubmit(check)
                    Button(action: check) {
                        if checking { ProgressView() } else { Text("Connect") }
                    }
                    .disabled(checking || text.isEmpty)
                } header: {
                    Text("Dashboard address")
                } footer: {
                    Text(problem ?? "The name you open in a browser. Tailscale has to be on, on this iPhone.")
                        .foregroundStyle(problem == nil ? Color.secondary : Color.red)
                }
            }
            .navigationTitle("Assistant")
        }
    }

    private func check() {
        guard !checking else { return }
        guard let url = DashboardClient.address(from: text) else {
            problem = "That isn't an https address."
            return
        }
        checking = true
        problem = nil
        Task {
            do {
                _ = try await DashboardClient(base: url).snapshot()
                done(url)
            } catch {
                problem = DashboardClient.words(for: error)
            }
            checking = false
        }
    }
}
