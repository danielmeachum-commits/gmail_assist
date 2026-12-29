import SwiftUI
import WebKit

struct DownloadedFile: Identifiable {
    let id = UUID()
    let url: URL
}

/// The dashboard's own page, with companion.css and companion.js laid over it.
struct DashboardView: UIViewRepresentable {
    let web: WKWebView

    func makeUIView(context: Context) -> WKWebView { web }
    func updateUIView(_ view: WKWebView, context: Context) {}
}

@MainActor
final class DashboardPage: NSObject, ObservableObject {
    @Published var problem: String?
    @Published var loaded = false
    @Published var file: DownloadedFile?

    let web: WKWebView
    private var home: URL?
    private var saving: [ObjectIdentifier: URL] = [:]

    override init() {
        let setup = WKWebViewConfiguration()
        for script in Self.scripts() { setup.userContentController.addUserScript(script) }
        web = WKWebView(frame: .zero, configuration: setup)
        super.init()
        web.navigationDelegate = self
        web.uiDelegate = self
        web.isOpaque = false
        web.backgroundColor = .systemBackground
        web.scrollView.contentInsetAdjustmentBehavior = .never
        let pull = UIRefreshControl()
        pull.addAction(UIAction { [weak self] _ in self?.reload() }, for: .valueChanged)
        web.scrollView.refreshControl = pull
        #if DEBUG
        web.isInspectable = true        // Safari on the Mac: Develop > your iPhone
        #endif
    }

    func start(_ url: URL) {
        if home == nil { load(url) }
    }

    func load(_ url: URL) {
        home = url
        problem = nil
        web.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 20))
    }

    private func reload() {
        if let home { load(home) }
    }

    private func settled(_ problem: String? = nil) {
        web.scrollView.refreshControl?.endRefreshing()
        self.problem = problem
        loaded = true
    }

    private func failed(_ error: Error) {
        let e = error as NSError
        // Replaced by another load, or handed to another app or a download.
        if e.domain == NSURLErrorDomain && e.code == NSURLErrorCancelled { return }
        if e.domain == "WebKitErrorDomain" && e.code == 102 { return }
        settled(DashboardClient.words(for: error))
    }

    private static func scripts() -> [WKUserScript] {
        func text(_ name: String, _ type: String) -> String {
            guard let url = Bundle.main.url(forResource: name, withExtension: type),
                  let text = try? String(contentsOf: url, encoding: .utf8) else {
                assertionFailure("\(name).\(type) is not in the app")
                return ""
            }
            return text
        }
        // The CSS goes in as a JSON string, which is also a JavaScript one.
        let css = (try? JSONEncoder().encode(text("companion", "css"))).flatMap { String(data: $0, encoding: .utf8) } ?? "\"\""
        let style = "document.head.append(Object.assign(document.createElement('style'), {textContent: \(css)}));"
        return [
            WKUserScript(source: text("companion", "js"), injectionTime: .atDocumentStart, forMainFrameOnly: true),
            WKUserScript(source: style, injectionTime: .atDocumentEnd, forMainFrameOnly: true),
        ]
    }

    private func isHome(_ url: URL) -> Bool {
        guard let home else { return false }
        return url.scheme == home.scheme && url.host()?.lowercased() == home.host()?.lowercased()
            && (url.port ?? 443) == (home.port ?? 443)
    }

    /// Everything but the dashboard opens outside: mail in Gmail, maps in Maps,
    /// and signing in to Google in Safari, as Google refuses it inside an app.
    /// The sign-in finishes on the server, so it counts here too.
    private func openOutside(_ url: URL) {
        guard ["https", "http", "mailto", "tel"].contains(url.scheme?.lowercased() ?? "") else { return }
        UIApplication.shared.open(url)
    }
}

extension DashboardPage: WKNavigationDelegate {
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping @MainActor (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { return decisionHandler(.cancel) }
        if action.shouldPerformDownload { return decisionHandler(url.scheme == "blob" || isHome(url) ? .download : .cancel) }
        // No target frame: a new window, which createWebViewWith below opens outside.
        if action.targetFrame == nil || isHome(url) { return decisionHandler(.allow) }
        decisionHandler(.cancel)
        if action.targetFrame?.isMainFrame == true { openOutside(url) }
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping @MainActor (WKNavigationResponsePolicy) -> Void) {
        if response.isForMainFrame, let status = (response.response as? HTTPURLResponse)?.statusCode, status >= 400 {
            decisionHandler(.cancel)
            // Tailscale answers 502 when nothing listens behind it.
            return settled(status == 502 ? "The server is up, but gmail-assist isn't running on it." : "The server answered \(status).")
        }
        decisionHandler(response.canShowMIMEType ? .allow : .download)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) { settled() }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { failed(error) }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { failed(error) }
    /// iOS takes the page's memory back while the app is in the background.
    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) { reload() }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) { download.delegate = self }
    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) { download.delegate = self }
}

extension DashboardPage: WKUIDelegate {
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url { openOutside(url) }
        return nil
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String, initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping @MainActor (Bool) -> Void) {
        var top = webView.window?.rootViewController
        while let next = top?.presentedViewController { top = next }
        guard let top else { return completionHandler(false) }
        let alert = UIAlertController(title: nil, message: message, preferredStyle: .alert)
        alert.addAction(UIAlertAction(title: "Cancel", style: .cancel) { _ in completionHandler(false) })
        alert.addAction(UIAlertAction(title: "OK", style: .default) { _ in completionHandler(true) })
        top.present(alert, animated: true)
    }
}

extension DashboardPage: WKDownloadDelegate {
    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse, suggestedFilename: String,
                  completionHandler: @escaping @MainActor (URL?) -> Void) {
        // A folder of its own: a download can't replace a file that's there.
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try? FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        let file = folder.appendingPathComponent((suggestedFilename as NSString).lastPathComponent)
        saving[ObjectIdentifier(download)] = file
        completionHandler(file)
    }

    func downloadDidFinish(_ download: WKDownload) {
        if let file = saving.removeValue(forKey: ObjectIdentifier(download)) { self.file = DownloadedFile(url: file) }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        saving[ObjectIdentifier(download)] = nil
    }
}
