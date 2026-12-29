import SwiftUI

struct DashboardScreen: View {
    let url: URL
    let changeAddress: () -> Void
    @StateObject private var page = DashboardPage()
    @Environment(\.scenePhase) private var phase

    var body: some View {
        ZStack {
            DashboardView(web: page.web)
                .ignoresSafeArea()      // the page keeps clear of the edges itself: companion.css
            if let problem = page.problem {
                ContentUnavailableView {
                    Label("Can't open the dashboard", systemImage: "wifi.exclamationmark")
                } description: {
                    Text(problem)
                } actions: {
                    Button("Try again") { page.load(url) }.buttonStyle(.borderedProminent)
                    Button("Change address", action: changeAddress)
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                .background(Color(uiColor: .systemBackground))
            } else if !page.loaded {
                ProgressView()
            }
        }
        .onAppear { page.start(url) }
        .onChange(of: phase) { _, now in
            // Often Tailscale was off, and was turned on meanwhile.
            if now == .active, page.problem != nil { page.load(url) }
        }
        .sheet(item: $page.file) { file in
            ShareSheet(file: file.url).presentationDetents([.medium, .large])
        }
    }
}

/// Where a file the page made (the journal's CSV) goes: Files, Numbers, AirDrop...
private struct ShareSheet: UIViewControllerRepresentable {
    let file: URL
    func makeUIViewController(context: Context) -> UIActivityViewController {
        UIActivityViewController(activityItems: [file], applicationActivities: nil)
    }
    func updateUIViewController(_ controller: UIActivityViewController, context: Context) {}
}
