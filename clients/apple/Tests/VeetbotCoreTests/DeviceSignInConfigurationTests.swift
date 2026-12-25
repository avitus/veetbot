import Foundation
import Testing
import WebKit

@testable import VeetbotCore

/// Private sign-in by default (ADR-0128), with an opt-in Kindle store (ADR-0393).
@Suite(.serialized) @MainActor struct DeviceSignInConfigurationTests {
    @Test
    func theWindowUsesANonPersistentStoreAndNoInjectedCode() {
        let store = WKWebsiteDataStore.nonPersistent()
        let configuration = DeviceSignInWebSession.makeConfiguration(dataStore: store)

        #expect(configuration.websiteDataStore === store)
        #expect(!configuration.websiteDataStore.isPersistent)
        #expect(configuration.userContentController.userScripts.isEmpty)
        #expect(configuration.preferences.javaScriptCanOpenWindowsAutomatically == false)
        #expect(
            configuration.applicationNameForUserAgent
                == WKWebViewConfiguration().applicationNameForUserAgent
        )
        #if os(iOS)
        #expect(configuration.dataDetectorTypes == [])
        #endif
        // WebKit reports an unset custom user agent as nil or as empty text.
        let webView = WKWebView(frame: .zero, configuration: configuration)
        #expect((webView.customUserAgent ?? "").isEmpty)
    }

    @Test
    func theStorageScriptReadsOnlyTheExpectedDocumentOrigin() async throws {
        let webView = WKWebView(
            frame: .zero,
            configuration: DeviceSignInWebSession.makeConfiguration(
                dataStore: .nonPersistent()
            )
        )
        let documentURL = try #require(URL(string: "https://storage.sign-in.test:8443/"))
        webView.loadHTMLString("<title>Storage fixture</title>", baseURL: documentURL)
        for _ in 0..<100 where webView.url != documentURL || webView.isLoading {
            try await Task.sleep(nanoseconds: 50_000_000)
        }
        _ = try await webView.callAsyncJavaScript(
            "localStorage.setItem('fixture', 'value'); return true;",
            arguments: [:], in: nil, contentWorld: .defaultClient
        )

        let matching = try await webView.callAsyncJavaScript(
            DeviceSignInWebSession.storageScript,
            arguments: ["expectedOrigin": "https://storage.sign-in.test:8443"],
            in: nil, contentWorld: .defaultClient
        )
        #expect(matching as? String == #"[["fixture","value"]]"#)

        let mismatched = try await webView.callAsyncJavaScript(
            DeviceSignInWebSession.storageScript,
            arguments: ["expectedOrigin": "https://storage.sign-in.test"],
            in: nil, contentWorld: .defaultClient
        )
        #expect(mismatched as? String == nil)
    }

    @Test
    func theSessionSourceAddsNoScriptHandlerOrInspection() throws {
        let packageRoot = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        let source = try String(
            contentsOf: packageRoot.appendingPathComponent("Veetbot/Views/DeviceSignInSheet.swift"),
            encoding: .utf8
        )
        #expect(source.contains("WKWebsiteDataStore.nonPersistent()"))
        #expect(!source.contains("WKUserScript"))
        #expect(!source.contains("add(self"))
        #expect(!source.contains("addScriptMessageHandler"))
        #expect(!source.contains("customUserAgent ="))
        #expect(!source.contains("isInspectable"))
        #expect(!source.contains("print("))
        #expect(!source.contains("os_log"))
        #expect(!source.contains("Logger("))
    }
}

/// ADR-0287: the window holds back a move to another address of the website
/// until the owner allows it, then goes there.
@Suite(.serialized) @MainActor struct DeviceSignInOfferedAddressTests {
    private final class StubNavigationAction: WKNavigationAction {
        private let stubbedRequest: URLRequest

        init(_ raw: String) {
            stubbedRequest = URLRequest(url: URL(string: raw)!)
            super.init()
        }

        override var request: URLRequest { stubbedRequest }
        override var targetFrame: WKFrameInfo? { nil }
    }

    private let www = "https://www.sign-in.test"
    private let secure = "https://secure.sign-in.test"

    private func session(
        profileID: UUID? = nil, adoptable: String? = nil
    ) -> DeviceSignInWebSession {
        DeviceSignInWebSession(
            request: DeviceSignInRequest(
                startURL: URL(string: www + "/")!, allowedOrigins: [www],
                profileID: profileID, adoptableOrigin: adoptable
            )
        )
    }

    private func navigate(
        _ session: DeviceSignInWebSession, to raw: String
    ) throws -> WKNavigationActionPolicy {
        let webView = try #require(session.webView)
        var policy: WKNavigationActionPolicy?
        session.webView(webView, decidePolicyFor: StubNavigationAction(raw)) { policy = $0 }
        return try #require(policy)
    }

    @Test
    func theMoveIsHeldBackUntilTheOwnerAllowsIt() async throws {
        let session = session()
        defer { Task { await session.destroy() } }

        #expect(try navigate(session, to: secure + "/login?step=1") == .cancel)
        #expect(session.offeredOrigin == secure)
        #expect(session.blockedHost == nil)
        #expect(session.allowedOrigins == [www])
        #expect(session.addedOrigins.isEmpty)

        session.addOfferedOrigin()

        #expect(session.allowedOrigins == [www, secure])
        #expect(session.addedOrigins == [secure])
        #expect(session.offeredOrigin == nil)
        // The window goes on to the page it held back.
        let webView = try #require(session.webView)
        for _ in 0..<40 where webView.url?.host != "secure.sign-in.test" {
            try await Task.sleep(nanoseconds: 50_000_000)
        }
        #expect(webView.url?.absoluteString == secure + "/login?step=1")
        #expect(try navigate(session, to: secure + "/next") == .allow)
    }

    @Test
    func anExistingProfileGetsTheOldRefusal() throws {
        let session = session(profileID: UUID())
        defer { Task { await session.destroy() } }

        #expect(try navigate(session, to: secure + "/login") == .cancel)
        #expect(session.offeredOrigin == nil)
        #expect(session.blockedHost == "secure.sign-in.test")
        session.addOfferedOrigin()
        #expect(session.allowedOrigins == [www])
    }

    /// Adoption replaces the list, which would lose an address the owner allowed.
    @Test
    func anAllowedAddressEndsFirstLoadAdoption() throws {
        let session = session(adoptable: "https://sign-in.test")
        defer { Task { await session.destroy() } }

        _ = try navigate(session, to: secure + "/login")
        session.addOfferedOrigin()

        #expect(try navigate(session, to: "https://sign-in.test/") == .cancel)
        #expect(session.offeredOrigin == "https://sign-in.test")
        #expect(session.adoptedOrigin == nil)
        #expect(session.allowedOrigins == [www, secure])
    }

    @Test
    func aRefusedPageDoesNotLeaveAnOldOfferBehind() throws {
        let session = session()
        defer { Task { await session.destroy() } }

        _ = try navigate(session, to: secure + "/login")
        #expect(try navigate(session, to: "https://identity.example/") == .cancel)
        #expect(session.offeredOrigin == nil)
        #expect(session.blockedHost == "identity.example")
        session.addOfferedOrigin()
        #expect(session.allowedOrigins == [www])
    }

    /// ADR-0288: a website may refuse this window, as Chase does, so a saved
    /// login needs the remote browser here too.
    @Test
    func theWindowOffersTheRemoteBrowserForASavedLogin() throws {
        let packageRoot = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        let source = try String(
            contentsOf: packageRoot.appendingPathComponent("Veetbot/Views/DeviceSignInSheet.swift"),
            encoding: .utf8
        )
        #expect(source.contains("if failure == nil || failure?.offersRemoteBrowser == true {"))
        #expect(!source.contains("request.profileID == nil, failure == nil"))
    }

    @Test
    func theSheetOffersTheAddressByName() throws {
        let packageRoot = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        let source = try String(
            contentsOf: packageRoot.appendingPathComponent("Veetbot/Views/DeviceSignInSheet.swift"),
            encoding: .utf8
        )
        #expect(source.contains("device-sign-in.allow-address"))
        #expect(source.contains("session.addOfferedOrigin()"))
        #expect(source.contains("addedOrigins: session.addedOrigins"))
    }
}

extension DeviceSignInConfigurationTests {
    @Test
    func theSignInWindowOffersRememberAndForgetBeforeHandoff() throws {
        let root = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        let sheet = try String(
            contentsOf: root.appendingPathComponent("Veetbot/Views/DeviceSignInSheet.swift"),
            encoding: .utf8
        )
        #expect(sheet.contains("Remember on this device"))
        #expect(sheet.contains("Forget on this device"))
        let settings = try String(
            contentsOf: root.appendingPathComponent("Veetbot/Views/ConnectionSettingsView.swift"),
            encoding: .utf8
        )
        #expect(settings.contains("Forget on this device"))
        #expect(settings.contains("KindleCleanupStatus(logins: model.kindleLogins)"))
        #expect(settings.contains("website-access.kindle-cleanup"))
        // Register at confirmation, before a save can take the connection.
        #expect(settings.contains("model.beginBrowserProfileRemoval("))
        #expect(!settings.contains("Task { await model.removeBrowserProfile("))
        #expect(settings.contains("model.acknowledgeRemovalRefusal()"))
        #expect(settings.contains("!embedded && !model.removalRefused"))
    }

    private func request(
        id: UUID? = UUID(), hosts: [String] = ["read.amazon.com", "www.amazon.com"]
    ) -> DeviceSignInRequest {
        DeviceSignInRequest(
            startURL: URL(string: "https://read.amazon.com/")!,
            allowedOrigins: hosts.map { "https://" + $0 },
            profileID: id, adoptableOrigin: nil
        )
    }

    @Test
    func onlyAnExistingKindleLoginCanOptInAndForgetClearsItsCookies() async throws {
        let suite = UUID().uuidString
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let server = URL(string: "https://server.test")!
        let logins = KindleDeviceLogins(defaults: defaults)
        let login = request()
        await logins.bind(server: server, token: "first")
        #expect(logins.identifier(for: login) == nil)
        #expect(!DeviceSignInWebSession.makeDataStore(request: login, logins: logins).isPersistent)
        for other in [
            request(id: nil), request(hosts: ["www.amazon.com"]),
            request(hosts: ["read.amazon.com.attacker.test"]),
            request(hosts: ["read.amazon.com", "elsewhere.test"]),
        ] {
            logins.remember(other)
            #expect(logins.identifier(for: other) == nil)
        }
        logins.remember(login)
        let identifier = try #require(logins.identifier(for: login))
        #expect(logins.remembers(login.profileID!))
        #expect(logins.identifier(for: request()) == nil)
        let store = DeviceSignInWebSession.makeDataStore(request: login, logins: logins)
        #expect(store.identifier == identifier)
        #expect(store.isPersistent)
        let cookie = try #require(HTTPCookie(properties: [
            .name: "synthetic", .value: "fixture", .domain: "read.amazon.com",
            .path: "/", .secure: "TRUE", .expires: Date().addingTimeInterval(3600),
        ]))
        await store.httpCookieStore.setCookie(cookie)
        let reopened = KindleDeviceLogins(defaults: defaults)
        await reopened.bind(server: server, token: "first")
        #expect(reopened.identifier(for: login) == identifier)
        let sameStore = DeviceSignInWebSession.makeDataStore(request: login, logins: reopened)
        #expect(await sameStore.httpCookieStore.allCookies().count == 1)
        let separate = request()
        reopened.remember(separate)
        let otherStore = DeviceSignInWebSession.makeDataStore(request: separate, logins: reopened)
        #expect(otherStore.identifier != sameStore.identifier)
        #expect(await otherStore.httpCookieStore.allCookies().isEmpty)
        await reopened.forget(login.profileID!)
        #expect(!reopened.remembers(login.profileID!))
        #expect(reopened.identifier(for: login) == nil)
        #expect(await store.httpCookieStore.allCookies().isEmpty)
        reopened.remember(login)
        #expect(reopened.identifier(for: login) != identifier)
        await reopened.bind(server: server, token: "second")
        #expect(reopened.identifier(for: login) == nil)
        reopened.remember(login)
        await reopened.reconcile([])
        #expect(reopened.identifier(for: login) == nil)
        #expect(!reopened.canRemember(login))
        reopened.remember(login)
        #expect(!reopened.remembers(login.profileID!))
    }

    @Test
    func launchRetriesAnInterruptedForget() async throws {
        let suite = UUID().uuidString
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let id = UUID()
        // A restart releases the old process's WebKit handles. Keeping one
        // alive here would prevent WebKit from removing the container.
        do {
            let store = WKWebsiteDataStore(forIdentifier: id)
            let cookie = try #require(HTTPCookie(properties: [
                .name: "synthetic", .value: "fixture", .domain: "read.amazon.com", .path: "/",
                .expires: Date().addingTimeInterval(3600),
            ]))
            await store.httpCookieStore.setCookie(cookie)
            #expect(await store.httpCookieStore.allCookies().count == 1)
        }
        // Disk state after detaching a login, before WebKit finished erasing it.
        let key = "veetbot.kindle.deviceLogins"
        let interrupted = #"{"entries":[],"pendingStoreIDs":["\#(id.uuidString)"]}"#
        defaults.set(Data(interrupted.utf8), forKey: key)
        let reopened = KindleDeviceLogins(defaults: defaults)
        #expect(reopened.cleanupStatus?.contains("pending") == true)
        await reopened.bind(server: URL(string: "https://server.test")!, token: "first")
        #expect(reopened.cleanupStatus?.contains("complete") == true)
        #expect(KindleDeviceLogins(defaults: defaults).cleanupStatus == reopened.cleanupStatus)
        let store = WKWebsiteDataStore(forIdentifier: id)
        #expect(await store.httpCookieStore.allCookies().isEmpty)
        let saved = try #require(defaults.data(forKey: key))
        #expect(!String(decoding: saved, as: UTF8.self).contains(id.uuidString))
    }

    @Test
    func aClosingWindowCannotLeaveUntrackedDataAfterRevocation() async throws {
        let suite = UUID().uuidString
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let login = request()
        let server = URL(string: "https://server.test")!
        let logins = KindleDeviceLogins(defaults: defaults)
        await logins.bind(server: server, token: "first")
        logins.remember(login)
        let id = try #require(logins.identifier(for: login))
        do {
            let store = WKWebsiteDataStore(forIdentifier: id)
            let view = WKWebView(frame: .zero, configuration: DeviceSignInWebSession.makeConfiguration(dataStore: store))
            await logins.reconcile([])
            #expect(logins.identifier(for: login) == nil)
            #expect(logins.cleanupStatus?.contains("pending") == true)
            // SwiftUI may still retain the outgoing window during dismissal.
            let cookie = try #require(HTTPCookie(properties: [
                .name: "late", .value: "fixture", .domain: "read.amazon.com", .path: "/",
                .expires: Date().addingTimeInterval(3600),
            ]))
            await view.configuration.websiteDataStore.httpCookieStore.setCookie(cookie)
            #expect(await store.httpCookieStore.allCookies().count == 1)
            let saved = try #require(defaults.data(forKey: "veetbot.kindle.deviceLogins"))
            #expect(String(decoding: saved, as: UTF8.self).contains(id.uuidString))
        }
        let reopened = KindleDeviceLogins(defaults: defaults)
        await reopened.bind(server: server, token: "first")
        let cleared = WKWebsiteDataStore(forIdentifier: id)
        #expect(await cleared.httpCookieStore.allCookies().isEmpty)
    }

    @Test
    func revocationAndConnectionChangesEndTheLocalLogin() async throws {
        let suite = UUID().uuidString
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let logins = KindleDeviceLogins(defaults: defaults)
        let login = request()
        let id = try #require(login.profileID)
        func profile(_ status: BrowserProfileStatus) -> BrowserProfileView {
            BrowserProfileView(
                id: id, allowedOrigins: login.allowedOrigins, status: status, generation: 1,
                createdAt: Date(), updatedAt: Date(), lastUsedAt: nil, lastSignInMode: .device
            )
        }
        await logins.bind(server: URL(string: "https://first.test")!, token: "fixture")
        logins.remember(login)
        await logins.reconcile([profile(.needsUser)])
        #expect(logins.identifier(for: login) != nil)
        #expect(logins.identifier(for: request(id: id, hosts: ["read.amazon.com"])) == nil)
        await logins.reconcile([profile(.revoked)])
        #expect(logins.identifier(for: login) == nil)
        #expect(!logins.canRemember(login))
        logins.remember(login)
        #expect(!logins.remembers(id))
        await logins.bind(server: URL(string: "https://second.test")!, token: "fixture")
        #expect(logins.identifier(for: login) == nil)
        await logins.reconcile([profile(.needsUser)])
        let stale = request(id: id, hosts: ["read.amazon.com"])
        #expect(!logins.canRemember(stale))
        logins.remember(stale)
        #expect(!logins.remembers(id))
        logins.remember(login)
        #expect(logins.remembers(id))
        await logins.disconnect()
        #expect(!logins.canRemember(login))
        #expect(logins.identifier(for: login) == nil)
    }
}
