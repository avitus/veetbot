import SwiftUI
import WebKit

#if os(iOS)
import UIKit
#endif

/// The device sign-in window reads the session only on confirmation (ADR-0128).
/// A saved Kindle login can use a dedicated WebKit store by choice (ADR-0393).
@MainActor
final class DeviceSignInWebSession: NSObject, ObservableObject {
    /// Reads `localStorage` as `[name, value]` pairs only in the expected origin.
    static let storageScript =
        "if (self.origin !== new URL(expectedOrigin).origin) return null;"
        + "const o=[];for(let i=0;i<localStorage.length;i++){const k=localStorage.key(i);o.push([k,localStorage.getItem(k)]);}return JSON.stringify(o);"

    @Published private(set) var currentURL: URL?
    @Published private(set) var isLoading = false
    @Published private(set) var blockedHost: String?
    @Published private(set) var allowedOrigins: [String]
    /// The origin a new profile adopted from its first load (D11), if any.
    @Published private(set) var adoptedOrigin: String?
    /// Another address of this website the page tried to open, held back
    /// unless the owner allows it (ADR-0287).
    @Published private(set) var offeredOrigin: String?
    /// The addresses the owner allowed in this window, in order.
    @Published private(set) var addedOrigins: [String] = []

    private(set) var webView: WKWebView?
    private var dataStore: WKWebsiteDataStore?
    private var adoptableOrigin: String?
    private let canAddOrigins: Bool
    private var offeredRequest: URLRequest?
    private var visitedOrigins: Set<String> = []
    private var navigationRevision = 0
    private var observations: [NSKeyValueObservation] = []

    init(request: DeviceSignInRequest, logins: KindleDeviceLogins? = nil) {
        allowedOrigins = request.allowedOrigins
        adoptableOrigin = request.profileID == nil ? request.adoptableOrigin : nil
        canAddOrigins = request.profileID == nil
        super.init()
        let store = Self.makeDataStore(request: request, logins: logins)
        let webView = WKWebView(frame: .zero, configuration: Self.makeConfiguration(dataStore: store))
        webView.navigationDelegate = self
        webView.uiDelegate = self
        observations = [
            webView.observe(\.url, options: [.initial, .new]) { [weak self] view, _ in
                let url = view.url
                Task { @MainActor in self?.currentURL = url }
            },
            webView.observe(\.isLoading, options: [.initial, .new]) { [weak self] view, _ in
                let loading = view.isLoading
                Task { @MainActor in self?.isLoading = loading }
            },
        ]
        dataStore = store
        self.webView = webView
        webView.load(URLRequest(url: request.startURL))
    }

    /// The window uses no user script or message handler, the
    /// platform's own user agent, and no window the page opens by itself
    /// (§2.5 item 1).
    static func makeConfiguration(dataStore: WKWebsiteDataStore) -> WKWebViewConfiguration {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = dataStore
        configuration.userContentController = WKUserContentController()
        configuration.preferences.javaScriptCanOpenWindowsAutomatically = false
        #if os(iOS)
        configuration.dataDetectorTypes = []
        #endif
        return configuration
    }

    static func makeDataStore(
        request: DeviceSignInRequest, logins: KindleDeviceLogins?
    ) -> WKWebsiteDataStore {
        guard let id = logins?.identifier(for: request) else {
            return WKWebsiteDataStore.nonPersistent()
        }
        return WKWebsiteDataStore(forIdentifier: id)
    }

    var canConfirm: Bool {
        DeviceSignInNavigationPolicy.canConfirm(
            currentURL: currentURL, isLoading: isLoading, allowedOrigins: Set(allowedOrigins)
        )
    }

    struct Confirmation {
        fileprivate let url: URL
        fileprivate let navigationRevision: Int
    }

    /// Capture the live page at the tap, before the collection task can suspend.
    func confirmation() -> Confirmation? {
        guard let webView, let url = webView.url,
            DeviceSignInNavigationPolicy.canConfirm(
                currentURL: url, isLoading: webView.isLoading, allowedOrigins: Set(allowedOrigins)
            )
        else { return nil }
        return Confirmation(url: url, navigationRevision: navigationRevision)
    }

    /// The in-scope cookies and the allowed origins' storage of the page the
    /// owner confirmed on (§2.5 item 4). Other visited allowed origins are read
    /// through a hidden web view on the same store; if that fails, only the
    /// current origin's storage is sent (D15).
    func collect(_ confirmation: Confirmation) async throws -> DeviceSessionHandoff {
        let current = confirmation.url
        let scope = WebsiteSessionScope(allowedOrigins: allowedOrigins)
        guard let webView, let dataStore, let origin = WebsiteSessionScope.origin(of: current),
            scope.allowedOrigins.contains(origin)
        else { throw WebsiteSessionScopeError.invalid("page") }

        func requireConfirmedPage() throws {
            guard self.webView === webView, !webView.isLoading, webView.url == current,
                navigationRevision == confirmation.navigationRevision
            else { throw WebsiteSessionScopeError.invalid("page") }
        }

        try requireConfirmedPage()
        let cookies = await dataStore.httpCookieStore.allCookies()
        try requireConfirmedPage()
        var storage = [origin: try await Self.readStorage(in: webView, expectedOrigin: origin, scope: scope)]
        try requireConfirmedPage()
        for origin in visitedOrigins.sorted()
        where storage[origin] == nil && scope.allowedOrigins.contains(origin) {
            storage[origin] = try? await readStorage(ofOrigin: origin, scope: scope, dataStore: dataStore)
            try requireConfirmedPage()
        }
        guard
            let handoff = scope.handoff(
                confirmedURL: current, cookies: cookies, localStorage: storage, now: Date()
            )
        else { throw WebsiteSessionScopeError.invalid("page") }
        return handoff
    }

    /// A remembered store is cleared by Forget. Always clear a private window.
    func destroy() async {
        observations.forEach { $0.invalidate() }
        observations = []
        offeredRequest = nil
        webView?.stopLoading()
        webView?.navigationDelegate = nil
        webView?.uiDelegate = nil
        webView = nil
        let store = dataStore
        dataStore = nil
        guard let store, !store.isPersistent else { return }
        await store.removeData(
            ofTypes: WKWebsiteDataStore.allWebsiteDataTypes(), modifiedSince: .distantPast
        )
    }

    private static func readStorage(
        in webView: WKWebView, expectedOrigin: String, scope: WebsiteSessionScope
    ) async throws -> [HandoffStorageItem] {
        let result = try await webView.callAsyncJavaScript(
            storageScript, arguments: ["expectedOrigin": expectedOrigin], in: nil, contentWorld: .defaultClient
        )
        guard let json = result as? String else { throw WebsiteSessionScopeError.invalid("storage") }
        return try scope.storageItems(fromJSON: json)
    }

    private func readStorage(
        ofOrigin origin: String, scope: WebsiteSessionScope, dataStore: WKWebsiteDataStore
    ) async throws -> [HandoffStorageItem] {
        guard let base = URL(string: origin + "/") else { throw WebsiteSessionScopeError.invalid("origin") }
        let hidden = WKWebView(frame: .zero, configuration: Self.makeConfiguration(dataStore: dataStore))
        let loader = BlankPageLoader()
        hidden.navigationDelegate = loader
        defer {
            hidden.stopLoading()
            hidden.navigationDelegate = nil
        }
        try await loader.load(in: hidden, baseURL: base)
        return try await Self.readStorage(in: hidden, expectedOrigin: origin, scope: scope)
    }

    /// The owner allowed the held-back address: the new profile will include
    /// it, and the window goes on to the page it held back.
    func addOfferedOrigin() {
        guard let origin = offeredOrigin, let request = offeredRequest else { return }
        allowedOrigins.append(origin)
        addedOrigins.append(origin)
        // Adoption replaces the list, which would lose this address.
        adoptableOrigin = nil
        offeredOrigin = nil
        offeredRequest = nil
        webView?.load(request)
    }

    private func adopt(_ origin: String) {
        allowedOrigins = [origin]
        adoptedOrigin = origin
        adoptableOrigin = nil
    }
}

extension DeviceSignInWebSession: WKNavigationDelegate, WKUIDelegate {
    /// Applies the navigation policy; a move to another address of the website
    /// waits for the owner (ADR-0287).
    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        let decision = DeviceSignInNavigationPolicy.decide(
            url: navigationAction.request.url,
            isMainFrame: navigationAction.targetFrame?.isMainFrame ?? true,
            allowedOrigins: Set(allowedOrigins),
            adoptableOrigin: adoptableOrigin,
            canAddOrigins: canAddOrigins
        )
        switch decision {
        case .allow:
            decisionHandler(.allow)
        case .adopt(let origin):
            adopt(origin)
            decisionHandler(.allow)
        case .askToAdd(let origin):
            offeredOrigin = origin
            offeredRequest = navigationAction.request
            blockedHost = nil
            decisionHandler(.cancel)
        case .cancel(let host):
            blockedHost = host
            offeredOrigin = nil
            offeredRequest = nil
            decisionHandler(.cancel)
        }
    }

    /// No downloads: a response the view cannot show is cancelled.
    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationResponse: WKNavigationResponse,
        decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
    ) {
        decisionHandler(navigationResponse.canShowMIMEType ? .allow : .cancel)
    }

    func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
        navigationRevision += 1
    }

    func webView(_ webView: WKWebView, didCommit navigation: WKNavigation!) {
        navigationRevision += 1
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        navigationRevision += 1
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        // Only the first load may adopt the bare or www origin (D11).
        adoptableOrigin = nil
        if let url = webView.url, let origin = WebsiteSessionScope.origin(of: url),
            allowedOrigins.contains(origin)
        {
            visitedOrigins.insert(origin)
            blockedHost = nil
        }
    }

    /// No popups.
    func webView(
        _ webView: WKWebView,
        createWebViewWith configuration: WKWebViewConfiguration,
        for navigationAction: WKNavigationAction,
        windowFeatures: WKWindowFeatures
    ) -> WKWebView? {
        nil
    }
}

/// Loads an empty page on an origin so its `localStorage` can be read.
@MainActor
private final class BlankPageLoader: NSObject, WKNavigationDelegate {
    private var continuation: CheckedContinuation<Void, Error>?

    func load(in webView: WKWebView, baseURL: URL) async throws {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            self.continuation = continuation
            webView.loadHTMLString("", baseURL: baseURL)
            Task { @MainActor [weak self] in
                try? await Task.sleep(nanoseconds: 5_000_000_000)
                self?.finish(WebsiteSessionScopeError.invalid("storage"))
            }
        }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        finish(nil)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        finish(WebsiteSessionScopeError.invalid("storage"))
    }

    func webView(
        _ webView: WKWebView,
        didFailProvisionalNavigation navigation: WKNavigation!,
        withError error: Error
    ) {
        finish(WebsiteSessionScopeError.invalid("storage"))
    }

    private func finish(_ error: Error?) {
        guard let continuation else { return }
        self.continuation = nil
        if let error {
            continuation.resume(throwing: error)
        } else {
            continuation.resume()
        }
    }
}

#if os(macOS)
struct DeviceSignInWebView: NSViewRepresentable {
    let webView: WKWebView?

    func makeNSView(context: Context) -> NSView {
        webView ?? NSView()
    }

    func updateNSView(_ nsView: NSView, context: Context) {}
}
#else
struct DeviceSignInWebView: UIViewRepresentable {
    let webView: WKWebView?

    func makeUIView(context: Context) -> UIView {
        webView ?? UIView()
    }

    func updateUIView(_ uiView: UIView, context: Context) {}
}
#endif

/// The owner confirms the website session before each handoff, even if
/// WebKit remembers this login.
struct DeviceSignInSheet: View {
    let model: ChatViewModel
    let request: DeviceSignInRequest
    @ObservedObject private var logins: KindleDeviceLogins

    init(model: ChatViewModel, request: DeviceSignInRequest) {
        self.model = model
        self.request = request
        logins = model.kindleLogins
    }

    var body: some View {
        // A change starts a fresh window. Never copy a private page into a
        // persistent store or keep showing a page after Forget.
        DeviceSignInWindow(model: model, request: request)
            .id(logins.identifier(for: request))
    }
}

private struct DeviceSignInWindow: View {
    @ObservedObject var model: ChatViewModel
    let request: DeviceSignInRequest
    @StateObject private var session: DeviceSignInWebSession
    @State private var isConfirming = false
    @State private var failure: DeviceSignInFailure?
    @Environment(\.horizontalSizeClass) private var sizeClass
    private var usesColumns: Bool {
        #if os(macOS)
        true
        #else
        sizeClass == .regular
        #endif
    }

    init(model: ChatViewModel, request: DeviceSignInRequest) {
        self.model = model
        self.request = request
        _session = StateObject(wrappedValue: DeviceSignInWebSession(request: request, logins: model.kindleLogins))
    }

    var body: some View {
        Group {
            if usesColumns {
                HStack(alignment: .top, spacing: 24) {
                    ScrollView {
                        VStack(alignment: .leading, spacing: 20) {
                            header
                            signInInstructions
                            footer
                        }
                    }.frame(width: 290)
                    browser.frame(maxWidth: .infinity, maxHeight: .infinity)
                }.padding(24)
            } else {
                VStack(spacing: 0) {
                    header.padding(16)
                    browser
                    footer.padding(16)
                }
            }
        }
        .background(AppTheme.paper)
        .tint(AppTheme.tealFill)
        // Sign-in stays open until the server check finishes.
        .interactiveDismissDisabled(isConfirming)
        .onDisappear { Task { await session.destroy() } }
    }

    private var signInInstructions: some View {
        VStack(alignment: .leading, spacing: 14) {
            Label("Sign in as you normally would.", systemImage: "1.circle")
            Label("Tell Veetbot you are signed in.", systemImage: "2.circle")
            Label("Veetbot checks the session and keeps it in its isolated browser.", systemImage: "3.circle")
            Text("Passkeys and sign-in through another website's identity provider may not work here. This window cannot be closed while the sign-in is being checked.")
                .veetType(.meta).foregroundColor(AppTheme.inkSoft)
        }
        .veetType(.ui)
        .accessibilityIdentifier("device-sign-in.instructions")
    }

    private var browser: some View {
        VStack(spacing: 0) {
            HStack {
                Image(systemName: "lock").foregroundColor(AppTheme.tealText)
                Text(session.currentURL?.host ?? request.startURL.host ?? "Website")
                    .veetMono().lineLimit(1)
                Spacer()
                if session.isLoading { ProgressView().controlSize(.small) }
            }.padding(10).background(AppTheme.paperDeep)
            if let blockedHost = session.blockedHost {
                Label(blockedHost.isEmpty
                      ? "That page is outside this website, so it was not opened."
                      : "\(blockedHost) is outside this website, so it was not opened.", systemImage: "hand.raised.fill")
                    .veetType(.meta).foregroundColor(AppTheme.amberText)
                    .padding(12).frame(maxWidth: .infinity, alignment: .leading)
                    .background(AppTheme.amberText.opacity(0.08))
                    .accessibilityIdentifier("device-sign-in.blocked")
            }
            if let offeredOrigin = session.offeredOrigin {
                let address = URL(string: offeredOrigin)?.host ?? offeredOrigin
                VStack(alignment: .leading, spacing: 8) {
                    Label(
                        "This website continues on \(address). Allow it if you expect this address; this login will then include it.",
                        systemImage: "arrow.triangle.branch"
                    )
                    .veetType(.meta).foregroundColor(AppTheme.amberText)
                    .fixedSize(horizontal: false, vertical: true)
                    Button("Allow \(address)") { session.addOfferedOrigin() }
                        .buttonStyle(SecondaryCapsuleButtonStyle())
                        .disabled(isConfirming)
                        .accessibilityIdentifier("device-sign-in.allow-address")
                }
                .padding(12).frame(maxWidth: .infinity, alignment: .leading)
                .background(AppTheme.amberText.opacity(0.08))
            }
            DeviceSignInWebView(webView: session.webView)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .clipShape(RoundedRectangle(cornerRadius: 12))
        .overlay(RoundedRectangle(cornerRadius: 12).stroke(AppTheme.hairlineStrong).allowsHitTesting(false))
    }

    private var remembered: Bool { model.kindleLogins.identifier(for: request) != nil }

    private var header: some View {
        HStack(alignment: .top, spacing: 12) {
            VStack(alignment: .leading, spacing: 3) {
                Label(remembered ? "Kindle on this device" : "Private sign-in window", systemImage: "lock")
                    .veetType(.meta, weight: .semibold).foregroundColor(AppTheme.inkSoft)
                Text("Sign in to \(session.currentURL?.host ?? request.startURL.host ?? "Website")")
                    .veetType(.display).fixedSize(horizontal: false, vertical: true)
                if let profile = request.profileID, model.kindleLogins.canRemember(request) {
                    Text(remembered
                        ? "This app keeps Amazon website data on this device. Check the account, then tap I’m signed in to share the session with Veetbot’s isolated browser."
                        : "This window clears when closed. To keep Amazon website data here even if you cancel, choose Remember before signing in. The page will reload.")
                        .veetType(.meta)
                        .foregroundStyle(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                    Button(remembered ? "Forget on this device" : "Remember on this device") {
                        guard model.deviceSignInRequest?.id == request.id else { return }
                        if remembered {
                            Task {
                                await session.destroy()
                                await model.kindleLogins.forget(profile)
                            }
                        } else {
                            model.kindleLogins.remember(request)
                        }
                    }
                    .buttonStyle(QuietCapsuleButtonStyle())
                    .disabled(isConfirming)
                    .accessibilityIdentifier("device-sign-in.remember-kindle")
                } else {
                    Text("Sign in to the website here. Veetbot does not see what you type. When you tap I’m signed in, only this website’s session goes to Veetbot’s isolated browser. This window then clears.")
                        .veetType(.meta)
                        .foregroundColor(.secondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer(minLength: 8)
            Button("Cancel") {
                Task {
                    await session.destroy()
                    await model.abandonDeviceSignIn()
                }
            }
            .disabled(isConfirming)
            .buttonStyle(QuietCapsuleButtonStyle())
            .accessibilityIdentifier("device-sign-in.cancel")
        }
    }

    private var footer: some View {
        VStack(alignment: .leading, spacing: 10) {
            if let failure {
                Label(failure.message, systemImage: "exclamationmark.triangle.fill")
                    .veetType(.meta)
                    .foregroundColor(.red)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("device-sign-in.error")

            }
            HStack(spacing: 12) {
                if isConfirming {
                    ProgressView().controlSize(.small)
                    Text(model.deviceSignInAttempt > 1
                        ? "Checking again (attempt \(model.deviceSignInAttempt) of 3)…"
                        : "Checking the sign-in…")
                        .veetType(.meta)
                        .foregroundColor(.secondary)
                }
                Spacer()
                Button("I'm signed in") {
                    confirm()
                }
                .primaryCapsule()
                .disabled(isConfirming || !DeviceSignInNavigationPolicy.canConfirm(
                    currentURL: session.currentURL,
                    isLoading: session.isLoading,
                    allowedOrigins: Set(session.allowedOrigins)
                ) || (failure.map { !$0.canRetry } ?? false))
                .accessibilityIdentifier("device-sign-in.confirm")
            }
            if failure == nil || failure?.offersRemoteBrowser == true {
                Button("Use Veetbot's remote browser") {
                    Task {
                        await session.destroy()
                        await model.switchDeviceSignInToRemoteBrowser(request)
                    }
                }
                .buttonStyle(QuietCapsuleButtonStyle())
                .disabled(isConfirming)
                .accessibilityIdentifier("device-sign-in.remote-browser")
            }
        }
    }

    /// The session exists only in this task's locals until the view model
    /// hands it over.
    private func confirm() {
        let confirmation = session.confirmation()
        isConfirming = true
        failure = nil
        Task {
            defer { isConfirming = false }
            let result: DeviceSignInResult
            do {
                guard let confirmation else { throw WebsiteSessionScopeError.invalid("page") }
                let handoff = try await session.collect(confirmation)
                result = await model.completeDeviceSignIn(
                    request, handoff: handoff, adoptedOrigin: session.adoptedOrigin,
                    addedOrigins: session.addedOrigins
                )
            } catch {
                result = .failed(
                    DeviceSignInFailure(
                        message: DeviceSignInMessage.couldNotStart,
                        canRetry: true,
                        offersRemoteBrowser: true
                    )
                )
            }
            switch result {
            case .signedIn:
                await session.destroy()
                model.finishDeviceSignIn(request)
            case .failed(let reason):
                failure = reason
            }
        }
    }
}

extension View {
    /// Presents the device sign-in window: full screen on iPhone, where the
    /// website needs the height; a large sheet on iPad; on the Mac a resizable
    /// sheet that opens at 1000 by 760 points and shrinks no smaller than 820
    /// by 680, so a website that needs more room can have it. Dismissing it
    /// abandons the sign-in.
    func deviceSignInPresentation(model: ChatViewModel, surface: DeviceSignInSurface = .websiteAccess) -> some View {
        modifier(DeviceSignInPresentation(model: model, surface: surface))
    }
}

private struct DeviceSignInPresentation: ViewModifier {
    @ObservedObject var model: ChatViewModel
    let surface: DeviceSignInSurface

    /// This surface's sign-in only; closing its window abandons the sign-in.
    private var request: Binding<DeviceSignInRequest?> {
        Binding(
            get: { model.deviceSignInRequest(for: surface) },
            set: { value in
                if value == nil, model.deviceSignInRequest(for: surface) != nil {
                    Task { await model.abandonDeviceSignIn() }
                }
            }
        )
    }

    func body(content: Content) -> some View {
        #if os(iOS)
        if UIDevice.current.userInterfaceIdiom == .phone {
            content.fullScreenCover(item: request) { request in
                DeviceSignInSheet(model: model, request: request)
            }
        } else {
            content.sheet(item: request) { request in
                DeviceSignInSheet(model: model, request: request)
            }
        }
        #else
        content.sheet(item: request) { request in
            DeviceSignInSheet(model: model, request: request)
                .sheetFrame(minWidth: 820, idealWidth: 1000, minHeight: 680, idealHeight: 760)
        }
        #endif
    }
}
