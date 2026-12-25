import Combine
import Foundation
import Testing

@testable import VeetbotCore

/// ADR-0128, 0128-design §2.5 and §5.2: the view model's device sign-in, begin
/// recovery, and the remote-ceremony refresh (D16). One stub serves both the
/// Veetbot API (`veetbot.test`) and the isolated service (`browser.example`).
@Suite(.serialized) @MainActor struct ChatViewModelDeviceSignInTests {
    nonisolated private static let capability = String(repeating: "A", count: 43)
    nonisolated private static let future = "2099-09-25T12:05:00Z"
    nonisolated private static let emptyPage = #"{"items":[],"next_cursor":null}"#

    // MARK: - Device sign-in

    @Test(arguments: ["profile", "new", "saved"], [true, false])
    func forgetStopsWebsiteStartsAndCancelsLateCeremonies(stage: String, devicesFirst: Bool) async throws {
        let id = UUID(), ceremony = UUID()
        let profile = "/v1/browser-profiles/\(id.uuidString)"
        let create = "POST veetbot.test /v1/browser-profiles"
        let begin = "POST veetbot.test \(profile)/authentication-ceremonies"
        let cancel = "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremony.uuidString)/cancel"
        let devices = "GET veetbot.test /v1/devices"
        let delete = "DELETE veetbot.test \(profile)"
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case devices: return (200, Self.emptyPage)
            case create: return (201, Self.profile(id, origins: ["https://example.org"], status: "authentication_required"))
            case begin: return (201, Self.ceremony(ceremony, profileID: id, launch: true, remote: true))
            case cancel: return (200, Self.ceremony(ceremony, profileID: id, status: "cancelled"))
            case "POST veetbot.test \(profile)/revoke":
                return (200, Self.profile(id, origins: ["https://example.org"], status: "revoked"))
            case delete: return (204, "")
            case "GET veetbot.test /v1/browser-profiles": return (200, Self.emptyPage)
            default: return nil
            }
        }
        let tokens = InMemoryTokenStore()
        let model = try await configuredModel(server, tokens: tokens, installation: UUID().uuidString)
        let route = stage == "profile" ? create : begin
        let pending = server.hold(route), revoking = server.hold(devices)
        defer { pending.open(); revoking.open() }
        let start = Task { () throws -> URL? in
            if stage == "saved" {
                let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(id)))
                return await model.switchDeviceSignInToRemoteBrowser(request)
            }
            return await model.createWebsiteAccess(websiteURL: "example.org")
        }
        try #require(await server.arrival(of: route))
        let forgetting = Task { await model.forgetCredentials() }
        try #require(await server.arrival(of: devices))
        if devicesFirst {
            revoking.open()
            for _ in 0..<100 {
                if await tokens.readToken() == nil { break }
                try await Task.sleep(nanoseconds: 10_000_000)
            }
            #expect(await tokens.readToken() == nil)
            #expect(model.isChangingConnection)
        }
        pending.open()
        #expect(try await start.value == nil)
        #expect(model.websiteAuthenticationLaunchURL == nil)
        #expect(model.browserAuthentication == nil)
        #expect(server.routes.contains(begin) == (stage != "profile"))
        #expect(server.routes.contains(delete) == (stage != "saved"))
        #expect(server.routes.filter { $0 == cancel }.count == (stage == "profile" ? 0 : 1))
        revoking.open()
        #expect(await forgetting.value)
    }

    @Test
    func forgetClosesChatButKeepsTheSavedTokenUntilDeviceRevocationResponds() async throws {
        let installation = UUID().uuidString.lowercased()
        let device = UUID()
        let revoke = "POST veetbot.test /v1/devices/\(device.uuidString)/revoke"
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "GET veetbot.test /v1/devices":
                return (200, """
                    {"items":[{"id":"\(device.uuidString)","client_device_id":"\(installation)",
                    "name":"Test phone","kind":"mobile","platform":"ios","app_bundle_id":"com.veetbot.apple",
                    "push_provider":"apns","push_environment":"sandbox","push_token_fingerprint":"abcdef",
                    "push_token_updated_at":"2026-08-22T12:00:00Z","push_token_invalidated_at":null,
                    "muted_kinds":[],"status":"active","revoked_at":null,"last_seen_at":"2026-08-22T12:00:00Z",
                    "created_at":"2026-08-22T12:00:00Z","updated_at":"2026-08-22T12:00:00Z"}],"next_cursor":null}
                    """)
            case revoke:
                return (503, #"{"error":{"code":"service_unavailable","message":"Unavailable.","details":{},"request_id":"t"}}"#)
            default: return nil
            }
        }
        let tokens = InMemoryTokenStore()
        let model = try await configuredModel(server, tokens: tokens, installation: installation)
        _ = try #require(model.beginDeviceSignIn(websiteURL: "example.org"))
        let held = server.hold(revoke)
        defer { held.open() }
        let forgetting = Task { await model.forgetCredentials() }
        try #require(await server.arrival(of: revoke))
        #expect(!model.isConfigured)
        #expect(model.deviceSignInRequest == nil)
        #expect(model.currentAPIClient == nil)
        #expect(model.settledAPIClient == nil)
        #expect(await tokens.readToken() == "test-token")
        held.open()
        #expect(await forgetting.value)
        #expect(await tokens.readToken() == nil)
        #expect(model.errorMessage != nil)
    }

    @Test
    func forgettingDoesNotWaitForThePostDeletionProfileList() async throws {
        let id = UUID()
        let list = "GET veetbot.test /v1/browser-profiles"
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(id.uuidString)/revoke":
                return (200, Self.profile(id, origins: ["https://example.org"], status: "revoked"))
            case "DELETE veetbot.test /v1/browser-profiles/\(id.uuidString)": return (204, "")
            case list: return (200, Self.emptyPage)
            default: return nil
            }
        }
        let tokens = InMemoryTokenStore()
        let model = try await configuredModel(server, tokens: tokens)
        let held = server.hold(list)
        defer { held.open() }
        let removal = try #require(model.beginBrowserProfileRemoval(id, generation: model.connectionGeneration))
        try #require(await server.arrival(of: list))
        let forgetting = Task { await model.forgetCredentials() }
        for _ in 0..<500 {
            if await tokens.readToken() == nil { break }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        #expect(await tokens.readToken() == nil)
        held.open()
        await removal.value
        #expect(await forgetting.value)
        #expect(!model.removalRefused)
    }

    @Test(arguments: [false, true])
    func changingConnectionKeepsAnAdmittedRemovalFailureVisible(forget: Bool) async throws {
        let id = UUID()
        let route = "POST veetbot.test /v1/browser-profiles/\(id.uuidString)/revoke"
        let server = DeviceFlowServer { request in
            guard Self.route(request) == route else { return nil }
            return (409, #"{"error":{"code":"conflict","message":"Unable to revoke."}}"#)
        }
        let model = try await configuredModel(server)
        let held = server.hold(route)
        defer { held.open() }
        let generation = model.connectionGeneration
        let removing = try #require(model.beginBrowserProfileRemoval(id, generation: generation))
        try #require(await server.arrival(of: route))
        let changing = Task {
            if forget { return await model.forgetCredentials() }
            return await model.configure(baseURLString: "https://veetbot.test", token: "test-token")
        }
        for _ in 0..<100 where !model.isChangingConnection && generation == model.connectionGeneration {
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        #expect(model.connectionGeneration == generation)
        held.open()
        await removing.value
        #expect(await changing.value)
        #expect(model.errorMessage != nil)
        model.clearError()
        #expect(model.removalRefused)
    }

    @Test
    func forgetCancelsAnOpenHostedSignInBeforeDeletingTheSavedToken() async throws {
        let id = UUID(), ceremony = UUID()
        let cancel = "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremony.uuidString)/cancel"
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(id.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremony, profileID: id, launch: true, remote: true))
            case cancel: return (200, Self.ceremony(ceremony, profileID: id, status: "cancelled"))
            case "GET veetbot.test /v1/browser-profiles": return (200, Self.emptyPage)
            default: return nil
            }
        }
        let tokens = InMemoryTokenStore()
        let model = try await configuredModel(server, tokens: tokens)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(id)))
        _ = try #require(await model.switchDeviceSignInToRemoteBrowser(request))
        let held = server.hold(cancel)
        defer { held.open() }
        let forgetting = Task { await model.forgetCredentials() }
        try #require(await server.arrival(of: cancel))
        #expect(model.websiteAuthenticationLaunchURL == nil)
        #expect(await tokens.readToken() == "test-token")
        held.open()
        #expect(await forgetting.value)
        #expect(await tokens.readToken() == nil)
        #expect(server.routes.filter { $0 == cancel }.count == 1)
    }

    @Test
    func forgettingCredentialsFinishesRemovalAfterCancellingAnOpenCeremony() async throws {
        let id = UUID(), ceremony = UUID()
        let cancel = "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremony.uuidString)/cancel"
        let revoke = "POST veetbot.test /v1/browser-profiles/\(id.uuidString)/revoke"
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(id.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremony, profileID: id, launch: true, remote: true))
            case cancel: return (200, Self.ceremony(ceremony, profileID: id, status: "cancelled"))
            case revoke: return (200, Self.profile(id, origins: ["https://example.org"], status: "revoked"))
            case "DELETE veetbot.test /v1/browser-profiles/\(id.uuidString)": return (204, "")
            case "GET veetbot.test /v1/browser-profiles": return (200, Self.emptyPage)
            default: return nil
            }
        }
        let tokens = InMemoryTokenStore()
        let model = try await configuredModel(server, tokens: tokens)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(id)))
        _ = try #require(await model.switchDeviceSignInToRemoteBrowser(request))
        let held = server.hold(cancel)
        defer { held.open() }
        let removal = try #require(model.beginBrowserProfileRemoval(id, generation: model.connectionGeneration))
        try #require(await server.arrival(of: cancel))
        try #require(await tokens.readToken() != nil)
        let forgetting = Task { await model.forgetCredentials() }
        for _ in 0..<100 where !model.isChangingConnection { try await Task.sleep(nanoseconds: 10_000_000) }
        #expect(!model.isConfigured)
        #expect(model.currentAPIClient == nil)
        for _ in 0..<100 {
            if await tokens.readToken() == nil { break }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        #expect(await tokens.readToken() == nil)
        held.open()
        await removal.value
        #expect(await forgetting.value)
        #expect(server.entry(of: revoke)?.authorization == "Bearer test-token")
        #expect(server.routes.filter { $0 == cancel }.count == 1)
        #expect(!model.removalRefused)
    }

    @Test
    func remoteSignInUsesTheSupersedingProfileRefresh() async throws {
        let id = UUID(), ceremony = UUID()
        let route = "GET veetbot.test /v1/browser-profiles"
        let replies = Counter()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(id.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremony, profileID: id, launch: true, remote: true))
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremony.uuidString)":
                return (200, Self.ceremony(ceremony, profileID: id, status: "ready"))
            case route:
                let status = replies.next() < 3 ? "needs_user" : "ready"
                return (200, Self.page([Self.profile(id, origins: ["https://example.org"], status: status)]))
            default: return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(id)))
        _ = try #require(await model.switchDeviceSignInToRemoteBrowser(request))
        server.clear()
        let older = server.hold(route)
        defer { older.open() }
        let checking = Task { await model.refreshBrowserAuthentication() }
        try #require(await server.arrival(of: route))
        server.clear()
        let newer = server.hold(route)
        defer { newer.open() }
        let refreshing = Task { await model.refreshBrowserProfiles() }
        try #require(await server.arrival(of: route))
        older.open()
        for _ in 0..<500 where replies.value < 2 { try await Task.sleep(nanoseconds: 10_000_000) }
        try #require(replies.value == 2)
        newer.open()
        await refreshing.value
        await checking.value
        #expect(model.selectedBrowserProfileID == id)
    }

    @Test
    func savingTheSameConnectionWaitsForRememberedLoginRemoval() async throws {
        let id = UUID()
        let origins = ["https://read.amazon.com"]
        let revoke = "POST veetbot.test /v1/browser-profiles/\(id.uuidString)/revoke"
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case revoke: return (200, Self.profile(id, origins: origins, status: "revoked"))
            case "DELETE veetbot.test /v1/browser-profiles/\(id.uuidString)": return (204, "")
            case "GET veetbot.test /v1/browser-profiles": return (200, Self.emptyPage)
            default: return nil
            }
        }
        let model = try await configuredModel(server)
        let profile = try JSONDecoder.server.decode(
            BrowserProfileView.self, from: Data(Self.profile(id, origins: origins, status: "ready").utf8)
        )
        let login = try #require(model.beginDeviceSignIn(profile: profile))
        model.kindleLogins.remember(login)
        try #require(model.kindleLogins.remembers(id))
        let generation = model.connectionGeneration
        let held = server.hold(revoke)
        defer { held.open() }
        let removal = Task { await model.removeBrowserProfile(id) }
        try #require(await server.arrival(of: revoke))
        let update = Task { await model.configure(baseURLString: "https://veetbot.test", token: "test-token") }
        for _ in 0..<30 where generation == model.connectionGeneration {
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        #expect(model.connectionGeneration == generation)
        held.open()
        await removal.value
        #expect(await update.value)
        #expect(!model.kindleLogins.remembers(id))
        #expect(!model.kindleLogins.canRemember(login))
    }

    @Test
    func aLateProfileRefreshCannotEraseANewerRememberedLogin() async throws {
        let id = UUID()
        let route = "GET veetbot.test /v1/browser-profiles"
        let profile = Self.profile(id, origins: ["https://read.amazon.com"], status: "ready")
        let replies = Counter()
        let server = DeviceFlowServer { request in
            guard Self.route(request) == route else { return nil }
            // The newer refresh answers first. The held response and the
            // subsequent authoritative removal both have empty lists.
            return (200, replies.next() == 1 ? Self.page([profile]) : Self.emptyPage)
        }
        let model = try await configuredModel(server)
        let older = server.hold(route)
        defer { older.open() }
        let first = Task { await model.refreshBrowserProfiles() }
        try #require(await server.arrival(of: route))
        server.hold(route).open()
        await model.refreshBrowserProfiles()
        let current = try #require(model.browserProfiles.first)
        let login = try #require(model.beginDeviceSignIn(profile: current))
        model.kindleLogins.remember(login)
        let store = try #require(model.kindleLogins.identifier(for: login))
        older.open()
        await first.value
        #expect(model.browserProfiles.first?.id == id)
        #expect(model.kindleLogins.identifier(for: login) == store)
        await model.refreshBrowserProfiles()
        #expect(model.browserProfiles.isEmpty)
        #expect(!model.kindleLogins.remembers(id))
    }

    @Test
    func revocationDisablesRememberEvenWhenDeletionFails() async throws {
        let id = UUID()
        let origins = ["https://read.amazon.com"]
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(id.uuidString)/revoke":
                return (200, Self.profile(id, origins: origins, status: "revoked"))
            case "DELETE veetbot.test /v1/browser-profiles/\(id.uuidString)":
                return (503, #"{"error":{"code":"unavailable","message":"Unavailable."}}"#)
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let profile = try JSONDecoder.server.decode(
            BrowserProfileView.self,
            from: Data(Self.profile(id, origins: origins, status: "needs_user").utf8)
        )
        let request = try #require(model.beginDeviceSignIn(profile: profile))
        #expect(model.kindleLogins.canRemember(request))
        await model.removeBrowserProfile(id)
        #expect(server.routes.contains("DELETE veetbot.test /v1/browser-profiles/\(id.uuidString)"))
        #expect(!model.kindleLogins.canRemember(request))
    }

    @Test(arguments: [true, false])
    func temporaryVerificationFailuresUseFreshCeremoniesAtMostThreeTimes(succeeds: Bool) async throws {
        let profileID = UUID()
        let ids = [UUID(), UUID(), UUID()]
        let capabilities = ["A", "B", "C"].map { String(repeating: $0, count: 43) }
        let begins = Counter()
        let server = DeviceFlowServer { request in
            let route = Self.route(request)
            if route == "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies" {
                let index = begins.next() - 1
                guard index < ids.count else { return (500, "too many attempts") }
                return (201, Self.ceremony(ids[index], profileID: profileID, launch: true)
                    .replacingOccurrences(of: Self.capability, with: capabilities[index]))
            }
            for (index, id) in ids.enumerated() {
                switch route {
                case "POST browser.example /authentication/\(id.uuidString)/handoff":
                    return succeeds && index == 2 ? (200, #"{"status":"ready"}"#)
                        : (409, #"{"error":{"code":"tool.browser.provider_unavailable","message":"Unavailable."}}"#)
                case "POST veetbot.test /v1/browser-authentication-ceremonies/\(id.uuidString)/cancel":
                    return (200, Self.ceremony(id, profileID: profileID, status: "cancelled"))
                case "GET veetbot.test /v1/browser-authentication-ceremonies/\(id.uuidString)":
                    return (200, Self.ceremony(id, profileID: profileID, status: "ready"))
                default: break
                }
            }
            if route == "GET veetbot.test /v1/browser-profiles" {
                return (200, Self.page([Self.profile(profileID, origins: ["https://example.org"], status: "ready")]))
            }
            return nil
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID)))
        let handoff = Self.handoff(confirmed: "https://example.org/learn")

        let result = await model.completeDeviceSignIn(request, handoff: handoff, adoptedOrigin: nil)

        #expect(begins.value == 3)
        let ordered = server.routes
        let beginRoute = "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies"
        let beginPositions = ordered.indices.filter { ordered[$0] == beginRoute }
        for index in 0..<2 {
            let cancelRoute = "POST veetbot.test /v1/browser-authentication-ceremonies/\(ids[index].uuidString)/cancel"
            let cancelPosition = try #require(ordered.firstIndex(of: cancelRoute))
            #expect(beginPositions[index] < cancelPosition && cancelPosition < beginPositions[index + 1])
        }
        #expect(result == (succeeds ? .signedIn(profileID: profileID)
            : .failed(DeviceSignInFailure(message: DeviceSignInMessage.couldNotCheck, canRetry: true))))
        for (index, id) in ids.enumerated() {
            let route = "POST browser.example /authentication/\(id.uuidString)/handoff"
            #expect(server.routes.filter { $0 == route }.count == 1)
            let sent = try #require(server.entry(of: route))
            #expect(sent.capability == capabilities[index])
            #expect(sent.authorization == nil)
            #expect(sent.body == (try WebsiteSessionScope(allowedOrigins: ["https://example.org"]).encode(handoff)))
        }
        #expect(model.selectedBrowserProfileID == (succeeds ? profileID : nil))
    }

    @Test(arguments: [
        (422, "session_signed_out", "cancelled"),
        (422, "session_unconfirmed", "cancelled"),
        (422, "session_empty", "cancelled"),
        (409, "tool.browser.profile_unavailable", "cancelled"),
        (422, "tool.browser.provider_unavailable", "cancelled"),
        (500, "tool.browser.provider_unavailable", "cancelled"),
        (409, "tool.browser.provider_unavailable", "authentication_required"),
        (409, "tool.browser.provider_unavailable", "ready"),
        (409, "tool.browser.provider_unavailable", "unreachable"),
        (409, "tool.browser.provider_unavailable", "wrong_ceremony"),
    ])
    func onlyAnExplicitTemporaryFailureAndConfirmedClosureCanRetry(
        httpStatus: Int, code: String, closure: String
    ) async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let begins = Counter()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                _ = begins.next()
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                return (httpStatus, "{\"error\":{\"code\":\"\(code)\",\"message\":\"Refused.\"}}")
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)/cancel":
                if closure == "unreachable" { throw URLError(.networkConnectionLost) }
                return (200, Self.ceremony(
                    closure == "wrong_ceremony" ? UUID() : ceremonyID,
                    profileID: profileID, status: closure == "wrong_ceremony" ? "cancelled" : closure
                ))
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "cancelled"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.emptyPage)
            default: return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID)))
        let result = await model.completeDeviceSignIn(
            request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
        )

        #expect(begins.value == 1)
        #expect(server.routes.filter { $0.hasSuffix("/handoff") }.count == 1)
        #expect(result != .signedIn(profileID: profileID))
        #expect(model.selectedBrowserProfileID == nil)
    }

    @Test
    func aRetryDoesNotCancelAnotherSignInThatWonTheProfile() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let begins = Counter()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return begins.next() == 1
                    ? (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
                    : (409, #"{"error":{"code":"conflict","message":"In use.","details":{},"request_id":"r"}}"#)
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                return (409, #"{"error":{"code":"tool.browser.provider_unavailable","message":"Unavailable."}}"#)
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)/cancel":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "cancelled"))
            default: return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID)))

        let result = await model.completeDeviceSignIn(
            request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
        )

        #expect(begins.value == 2)
        #expect(result == .failed(DeviceSignInFailure(message: DeviceSignInMessage.websiteInUse, canRetry: true)))
        #expect(!server.routes.contains { $0.hasPrefix("GET") && $0.hasSuffix("/authentication-ceremonies") })
        #expect(server.routes.filter { $0.hasSuffix("/cancel") }.count == 1)
        #expect(server.routes.filter { $0.hasSuffix("/handoff") }.count == 1)
    }

    @Test func replacementCredentialsWaitForCancelledCleanup() async throws {
        let profileID = UUID(), ceremonyID = UUID()
        let tokens = InMemoryTokenStore()
        let cancelRoute = "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)/cancel"
        let handoffRoute = "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff"
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case handoffRoute: return (422, #"{"error":{"code":"session_empty","message":"Empty."}}"#)
            case cancelRoute: return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "cancelled"))
            case "GET replacement.test /v1/sessions": return (200, Self.emptyPage)
            default: return nil
            }
        }
        let model = try await configuredModel(server, tokens: tokens)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID)))
        let handingOff = server.hold(handoffRoute), closing = server.hold(cancelRoute)
        defer { handingOff.open(); closing.open() }
        let confirming = Task { await model.completeDeviceSignIn(request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil) }
        #expect(await server.arrival(of: handoffRoute))
        confirming.cancel()
        handingOff.open()
        #expect(await server.arrival(of: cancelRoute))
        let changing = Task { await model.configure(baseURLString: "https://replacement.test", token: "replacement-token") }
        #expect(!(await server.arrival(of: "GET replacement.test /v1/sessions")))
        #expect(await tokens.readToken() == "test-token")
        closing.open()
        _ = await confirming.value
        #expect(await changing.value)
        #expect(await tokens.readToken() == "replacement-token")
        #expect(server.entry(of: cancelRoute)?.authorization == "Bearer test-token")
    }

    /// Settings reads rows only through the installed connection's client: none
    /// while a reconfiguration is still installing the generation it published.
    @Test func noSettledClientIsOfferedWhileAConnectionIsBeingInstalled() async throws {
        let server = DeviceFlowServer { request in
            Self.route(request).hasSuffix("/v1/sessions") ? (200, Self.emptyPage) : nil
        }
        let model = try await configuredModel(server)
        let before = model.connectionGeneration
        #expect(model.settledAPIClient != nil)
        let history = server.hold("GET replacement.test /v1/sessions")
        let changing = Task { await model.configure(baseURLString: "https://replacement.test", token: "replacement-token") }
        #expect(await server.arrival(of: "GET replacement.test /v1/sessions"))

        #expect(model.connectionGeneration != before)
        #expect(model.isReconfiguring)
        #expect(model.settledAPIClient == nil)
        await model.removeBrowserProfile(UUID())
        #expect(model.errorMessage?.contains("try removing the login again") == true)
        history.open()
        #expect(await changing.value)
        #expect(!model.isReconfiguring)
        #expect(model.settledAPIClient != nil)
        model.clearError()
        #expect(model.removalRefused)
        model.acknowledgeRemovalRefusal()
        #expect(!model.removalRefused)
        #expect(model.beginBrowserProfileRemoval(UUID(), generation: before) == nil)
        #expect(model.removalRefused)
    }

    @Test func cancellingAnEarlierAttemptPreservesTheClosedNewWindow() async throws {
        let firstProfile = UUID(), secondProfile = UUID(), firstCeremony = UUID(), secondCeremony = UUID()
        let server = DeviceFlowServer { request in
            let route = Self.route(request)
            if route == "POST veetbot.test /v1/browser-profiles" {
                return (201, Self.profile(secondProfile, origins: ["https://example.org"], status: "authentication_required"))
            }
            for (profile, ceremony) in [(firstProfile, firstCeremony), (secondProfile, secondCeremony)] {
                switch route {
                case "POST veetbot.test /v1/browser-profiles/\(profile.uuidString)/authentication-ceremonies":
                    return (201, Self.ceremony(ceremony, profileID: profile, launch: true))
                case "POST browser.example /authentication/\(ceremony.uuidString)/handoff":
                    return (422, #"{"error":{"code":"session_empty","message":"Empty."}}"#)
                case "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremony.uuidString)/cancel":
                    return (200, Self.ceremony(ceremony, profileID: profile, status: "cancelled"))
                case "POST veetbot.test /v1/browser-profiles/\(profile.uuidString)/revoke":
                    return (200, Self.profile(profile, origins: ["https://example.org"], status: "revoked"))
                case "DELETE veetbot.test /v1/browser-profiles/\(profile.uuidString)": return (204, "")
                default: break
                }
            }
            if route == "GET veetbot.test /v1/browser-profiles" { return (200, Self.emptyPage) }
            return nil
        }
        let model = try await configuredModel(server)
        let first = try #require(model.beginDeviceSignIn(profile: Self.profileView(firstProfile)))
        let firstRoute = "POST browser.example /authentication/\(firstCeremony.uuidString)/handoff"
        let secondRoute = "POST browser.example /authentication/\(secondCeremony.uuidString)/handoff"
        let firstGate = server.hold(firstRoute), secondGate = server.hold(secondRoute)
        defer { firstGate.open(); secondGate.open() }
        let earlier = Task { await model.completeDeviceSignIn(first, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil) }
        #expect(await server.arrival(of: firstRoute))
        let second = try #require(model.beginDeviceSignIn(websiteURL: "example.org"))
        let later = Task { await model.completeDeviceSignIn(second, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil) }
        #expect(await server.arrival(of: secondRoute))
        await model.abandonDeviceSignIn()
        earlier.cancel()
        firstGate.open()
        _ = await earlier.value
        secondGate.open()
        _ = await later.value
        #expect(server.routes.contains("DELETE veetbot.test /v1/browser-profiles/\(secondProfile.uuidString)"))
    }

    @Test(arguments: ["window", "connection", "task"], [false, true])
    func stoppingWhileATemporaryFailureClosesPreventsAnotherAttempt(stop: String, newProfile: Bool) async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let begins = Counter()
        let cancelRoute = "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)/cancel"
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                return (201, Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/revoke":
                return (200, Self.profile(profileID, origins: ["https://example.org"], status: "revoked"))
            case "DELETE veetbot.test /v1/browser-profiles/\(profileID.uuidString)":
                return (204, "")
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                _ = begins.next()
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                return (409, #"{"error":{"code":"tool.browser.provider_unavailable","message":"Unavailable."}}"#)
            case cancelRoute:
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "cancelled"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.emptyPage)
            default: return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(newProfile ? model.beginDeviceSignIn(websiteURL: "example.org") : model.beginDeviceSignIn(profile: Self.profileView(profileID)))
        let closing = server.hold(cancelRoute)
        let confirming = Task {
            await model.completeDeviceSignIn(
                request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
            )
        }
        #expect(await server.arrival(of: cancelRoute))
        switch stop {
        case "window": await model.abandonDeviceSignIn()
        case "connection":
            await model.configure(baseURLString: "https://veetbot.test", token: "different-owner")
        default: confirming.cancel()
        }
        closing.open()
        let result = await confirming.value

        #expect(begins.value == 1)
        #expect(result != .signedIn(profileID: profileID))
        #expect(model.selectedBrowserProfileID == nil)
        if newProfile && stop != "connection" {
            #expect(server.routes.contains { $0 == "DELETE veetbot.test /v1/browser-profiles/\(profileID.uuidString)" })
        }
    }

    @Test
    func aNewWebsiteIsCreatedBegunHandedOffCheckedAndSelectedInThatOrder() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                return (201, Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                return (200, #"{"status":"ready"}"#)
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "ready"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(profileID, origins: ["https://example.org"], status: "ready")]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)

        let request = try #require(model.beginDeviceSignIn(websiteURL: "example.org"))
        #expect(request.startURL.absoluteString == "https://example.org")
        #expect(request.allowedOrigins == ["https://example.org"])
        #expect(request.profileID == nil)
        #expect(request.adoptableOrigin == "https://www.example.org")
        #expect(model.deviceSignInRequest == request)

        let handoff = Self.handoff(confirmed: "https://example.org/learn?session=private#top")
        let result = await model.completeDeviceSignIn(request, handoff: handoff, adoptedOrigin: nil)

        #expect(result == .signedIn(profileID: profileID))
        #expect(server.routes == [
            "POST veetbot.test /v1/browser-profiles",
            "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies",
            "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff",
            "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)",
            "GET veetbot.test /v1/browser-profiles",
        ])
        let create = try #require(server.json(of: "POST veetbot.test /v1/browser-profiles"))
        #expect(create["allowed_origins"] as? [String] == ["https://example.org"])
        let begin = try #require(
            server.json(of: "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies")
        )
        #expect(begin["mode"] as? String == "device")
        #expect(begin["login_url"] as? String == "https://example.org/")
        let sent = try #require(server.entry(of: "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff"))
        #expect(sent.capability == Self.capability)
        #expect(sent.authorization == nil)
        #expect(sent.body == (try WebsiteSessionScope(allowedOrigins: ["https://example.org"]).encode(handoff)))
        #expect(model.selectedBrowserProfileID == profileID)
        #expect(model.browserProfiles.map(\.id) == [profileID])
    }

    @Test
    func signingInAgainToAnExistingProfileCreatesNoProfile() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let existing = Self.profile(profileID, origins: ["https://www.example.org"], status: "needs_user")
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                return (200, #"{"status":"ready"}"#)
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "ready"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(profileID, origins: ["https://www.example.org"], status: "ready")]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let view = try JSONDecoder.server.decode(BrowserProfileView.self, from: Data(existing.utf8))

        let request = try #require(model.beginDeviceSignIn(profile: view))
        #expect(request.startURL.absoluteString == "https://www.example.org/")
        #expect(request.profileID == profileID)
        #expect(request.adoptableOrigin == nil)
        let result = await model.completeDeviceSignIn(
            request,
            handoff: Self.handoff(confirmed: "https://www.example.org/learn", domain: "www.example.org"),
            adoptedOrigin: nil
        )

        #expect(result == .signedIn(profileID: profileID))
        #expect(!server.routes.contains("POST veetbot.test /v1/browser-profiles"))
        #expect(model.selectedBrowserProfileID == profileID)

        let revoked = try JSONDecoder.server.decode(
            BrowserProfileView.self,
            from: Data(Self.profile(profileID, origins: ["https://www.example.org"], status: "revoked").utf8)
        )
        #expect(model.beginDeviceSignIn(profile: revoked) == nil)
    }

    @Test
    func aNewProfileTakesTheAdoptedWWWOriginAndBeginsAtItsRoot() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                return (201, Self.profile(profileID, origins: ["https://www.example.org"], status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                return (200, #"{"status":"ready"}"#)
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "ready"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(profileID, origins: ["https://www.example.org"], status: "ready")]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)

        let request = try #require(model.beginDeviceSignIn(websiteURL: "https://example.org"))
        let result = await model.completeDeviceSignIn(
            request,
            handoff: Self.handoff(confirmed: "https://www.example.org/learn", domain: ".example.org"),
            adoptedOrigin: "https://www.example.org"
        )

        #expect(result == .signedIn(profileID: profileID))
        let create = try #require(server.json(of: "POST veetbot.test /v1/browser-profiles"))
        #expect(create["allowed_origins"] as? [String] == ["https://www.example.org"])
        let begin = try #require(
            server.json(of: "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies")
        )
        #expect(begin["login_url"] as? String == "https://www.example.org/")
    }

    // MARK: - A saved login through the remote browser (ADR-0288)

    /// Serves one saved login and one remote ceremony on it.
    private func remoteSignInServer(
        profileID: UUID, ceremonyID: UUID, status: Counter = Counter()
    ) -> DeviceFlowServer {
        DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true, remote: true))
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)/cancel":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "cancelled"))
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "ready"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(profileID, origins: ["https://example.org"], status: "ready")]))
            default:
                return nil
            }
        }
    }

    @Test
    func aSavedLoginSwitchesToTheRemoteBrowser() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = remoteSignInServer(profileID: profileID, ceremonyID: ceremonyID)
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID)))

        let launch = try #require(await model.switchDeviceSignInToRemoteBrowser(request))

        #expect(launch.absoluteString.hasPrefix("https://browser.example/authentication/\(ceremonyID.uuidString)"))
        #expect(model.websiteAuthenticationLaunchURL == launch)
        #expect(model.browserAuthentication?.profileID == profileID)
        #expect(model.deviceSignInRequest == nil)
        let begin = try #require(
            server.json(of: "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies")
        )
        // Remote is the server's default, so the body names only a device ceremony.
        #expect(begin["mode"] == nil)
        #expect(begin["login_url"] as? String == "https://example.org/")
    }

    /// The old client would carry the new credential, so the attempt sends
    /// nothing more and nothing of it shows on the new connection.
    @Test
    func aConnectionChangeDuringARemoteSignInSendsNothingMore() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = remoteSignInServer(profileID: profileID, ceremonyID: ceremonyID)
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID)))
        let begin = "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies"
        let beginning = server.hold(begin)
        let switching = Task { await model.switchDeviceSignInToRemoteBrowser(request) }
        #expect(await server.arrival(of: begin))

        #expect(await model.configure(baseURLString: "https://veetbot.test", token: "another-token"))
        server.clear()
        beginning.open()
        let launch = await switching.value

        #expect(launch == nil)
        #expect(server.routes.isEmpty)
        #expect(model.browserAuthentication == nil)
        #expect(model.websiteAuthenticationLaunchURL == nil)
    }

    /// The old connection's logins must not appear on the new one.
    @Test
    func aConnectionChangeDuringAProfileReloadPublishesNothing() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = remoteSignInServer(profileID: profileID, ceremonyID: ceremonyID)
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID)))
        let listing = "GET veetbot.test /v1/browser-profiles"
        let reloading = server.hold(listing)
        let switching = Task { await model.switchDeviceSignInToRemoteBrowser(request) }
        #expect(await server.arrival(of: listing))

        #expect(await model.configure(baseURLString: "https://veetbot.test", token: "another-token"))
        reloading.open()
        let launch = await switching.value

        #expect(launch == nil)
        #expect(model.browserProfiles.isEmpty)
    }

    /// A further page would carry the new credential to the old connection.
    @Test
    func aConnectionChangeStopsAProfileReloadBetweenPages() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true, remote: true))
            // The connection change itself ends this ceremony, before the credential changes.
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)/cancel":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "cancelled"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, #"{"items":[],"next_cursor":"more"}"#)
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID)))
        let listing = "GET veetbot.test /v1/browser-profiles"
        let reloading = server.hold(listing)
        let switching = Task { await model.switchDeviceSignInToRemoteBrowser(request) }
        #expect(await server.arrival(of: listing))

        #expect(await model.configure(baseURLString: "https://veetbot.test", token: "another-token"))
        server.clear()
        reloading.open()
        _ = await switching.value

        #expect(server.routes.isEmpty)
    }

    /// The same for a new website, whichever of its two requests was answering.
    @Test(arguments: [true, false])
    func aConnectionChangeWhileANewWebsiteStartsSendsNothingMore(whileCreating: Bool) async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                return (201, Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true, remote: true))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let route = whileCreating
            ? "POST veetbot.test /v1/browser-profiles"
            : "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies"
        let answering = server.hold(route)
        let creating = Task { await model.createWebsiteAccess(websiteURL: "example.org") }
        #expect(await server.arrival(of: route))

        #expect(await model.configure(baseURLString: "https://veetbot.test", token: "another-token"))
        server.clear()
        answering.open()
        let launch = await creating.value

        #expect(launch == nil)
        #expect(server.routes.isEmpty)
        #expect(model.browserAuthentication == nil)
        #expect(model.websiteAuthenticationLaunchURL == nil)
        #expect(model.errorMessage == nil)
    }

    /// Start over belongs to a new website's setup, where it removes the unused
    /// login. On a saved login it must only end the ceremony.
    @Test
    func startingOverARemoteSignInKeepsTheSavedLogin() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = remoteSignInServer(profileID: profileID, ceremonyID: ceremonyID)
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID)))
        _ = try #require(await model.switchDeviceSignInToRemoteBrowser(request))

        await model.cancelWebsiteAccessSetup()

        #expect(server.routes.contains("POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)/cancel"))
        #expect(!server.routes.contains("POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/revoke"))
        #expect(!server.routes.contains("DELETE veetbot.test /v1/browser-profiles/\(profileID.uuidString)"))
        #expect(model.browserAuthentication == nil)
        #expect(model.websiteAuthenticationLaunchURL == nil)
        #expect(model.browserProfiles.contains { $0.id == profileID })
    }

    @Test
    func aRemoteSignInThatCannotOpenKeepsTheSavedLogin() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = remoteSignInServer(profileID: profileID, ceremonyID: ceremonyID)
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID)))
        _ = try #require(await model.switchDeviceSignInToRemoteBrowser(request))

        await model.websiteAuthenticationLaunchFailed()

        #expect(!server.routes.contains("DELETE veetbot.test /v1/browser-profiles/\(profileID.uuidString)"))
        #expect(model.errorMessage?.contains("removed") == false)
        #expect(model.errorMessage?.contains("saved login") == true)
    }

    /// The chat's sign-in card has no launch link of its own: Website Access shows it.
    @Test
    func aChatsRemoteSignInOpensWebsiteAccess() async throws {
        let profileID = UUID()
        let server = remoteSignInServer(profileID: profileID, ceremonyID: UUID())
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID), from: .chat))

        _ = try #require(await model.switchDeviceSignInToRemoteBrowser(request))

        #expect(model.isWebsiteAccessPresented)
    }

    @Test
    func websiteAccessStaysOnItsOwnSurfaceForARemoteSignIn() async throws {
        let profileID = UUID()
        let server = remoteSignInServer(profileID: profileID, ceremonyID: UUID())
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID)))

        _ = try #require(await model.switchDeviceSignInToRemoteBrowser(request))

        #expect(!model.isWebsiteAccessPresented)
    }

    @Test
    func aFinishedRemoteSignInSelectsTheSavedLogin() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = remoteSignInServer(profileID: profileID, ceremonyID: ceremonyID)
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID)))
        _ = try #require(await model.switchDeviceSignInToRemoteBrowser(request))

        await model.refreshBrowserAuthentication()

        #expect(model.browserAuthentication?.status == .ready)
        #expect(model.selectedBrowserProfileID == profileID)
        #expect(!server.routes.contains("DELETE veetbot.test /v1/browser-profiles/\(profileID.uuidString)"))
    }

    /// A remote ceremony left open earlier must not block the next attempt.
    @Test
    func aRemoteSignInRecoversFromAnOpenCeremony() async throws {
        let profileID = UUID()
        let stale = UUID()
        let fresh = UUID()
        let begins = Counter()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                if begins.next() == 1 {
                    return (409, #"{"error":{"code":"conflict","message":"busy","details":{},"request_id":"r"}}"#)
                }
                return (201, Self.ceremony(fresh, profileID: profileID, launch: true, remote: true))
            case "GET veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (200, "[\(Self.ceremony(stale, profileID: profileID))]")
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(stale.uuidString)/cancel":
                return (200, Self.ceremony(stale, profileID: profileID, status: "cancelled"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required")]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID)))

        let launch = await model.switchDeviceSignInToRemoteBrowser(request)

        #expect(launch != nil)
        #expect(begins.value == 2)
        #expect(server.routes.contains("POST veetbot.test /v1/browser-authentication-ceremonies/\(stale.uuidString)/cancel"))
    }

    @Test
    func aRemoteSignInThatCannotBeginSaysSoAndKeepsTheSavedLogin() async throws {
        let profileID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (500, #"{"error":{"code":"internal_error","message":"no","details":{},"request_id":"r"}}"#)
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID), from: .chat))

        let launch = await model.switchDeviceSignInToRemoteBrowser(request)

        #expect(launch == nil)
        #expect(model.errorMessage == DeviceSignInMessage.couldNotStartRemote)
        #expect(!model.isWebsiteAccessPresented)
        #expect(!server.routes.contains("DELETE veetbot.test /v1/browser-profiles/\(profileID.uuidString)"))
    }

    /// ADR-0287: the website's sign-in moved to another address and the owner
    /// allowed it, so the profile has both and the begin names where they ended.
    @Test
    func aNewWebsitesProfileHasEveryAddressTheOwnerAllowed() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let origins = ["https://www.example.org", "https://secure.example.org"]
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                return (201, Self.profile(profileID, origins: origins, status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                return (200, #"{"status":"ready"}"#)
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "ready"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(profileID, origins: origins, status: "ready")]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)

        let request = try #require(model.beginDeviceSignIn(websiteURL: "https://www.example.org"))
        let result = await model.completeDeviceSignIn(
            request,
            handoff: Self.handoff(confirmed: "https://secure.example.org/dashboard", domain: ".example.org"),
            adoptedOrigin: nil,
            addedOrigins: ["https://secure.example.org"]
        )

        #expect(result == .signedIn(profileID: profileID))
        let create = try #require(server.json(of: "POST veetbot.test /v1/browser-profiles"))
        #expect(create["allowed_origins"] as? [String] == origins)
        let begin = try #require(
            server.json(of: "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies")
        )
        #expect(begin["login_url"] as? String == "https://secure.example.org/")
    }

    /// ADR-0287: the first attempt created a profile and the owner then allowed
    /// another address. A profile's origins never change, so the unused profile
    /// gives way to one with the whole list.
    @Test
    func anAddressAllowedAfterAFailedAttemptReplacesTheUnusedProfile() async throws {
        let firstProfile = UUID()
        let secondProfile = UUID()
        let firstCeremony = UUID()
        let secondCeremony = UUID()
        let origins = ["https://www.example.org", "https://secure.example.org"]
        let creates = Counter()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                return creates.next() == 1
                    ? (201, Self.profile(firstProfile, origins: ["https://www.example.org"], status: "authentication_required"))
                    : (201, Self.profile(secondProfile, origins: origins, status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(firstProfile.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(firstCeremony, profileID: firstProfile, launch: true))
            case "POST browser.example /authentication/\(firstCeremony.uuidString)/handoff":
                return (422, #"{"error":{"code":"session_unconfirmed","message":"Unconfirmed."}}"#)
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(firstCeremony.uuidString)/cancel":
                return (200, Self.ceremony(firstCeremony, profileID: firstProfile, status: "cancelled"))
            case "POST veetbot.test /v1/browser-profiles/\(firstProfile.uuidString)/revoke":
                return (200, Self.profile(firstProfile, origins: ["https://www.example.org"], status: "revoked"))
            case "DELETE veetbot.test /v1/browser-profiles/\(firstProfile.uuidString)":
                return (204, "")
            case "POST veetbot.test /v1/browser-profiles/\(secondProfile.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(secondCeremony, profileID: secondProfile, launch: true))
            case "POST browser.example /authentication/\(secondCeremony.uuidString)/handoff":
                return (200, #"{"status":"ready"}"#)
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(secondCeremony.uuidString)":
                return (200, Self.ceremony(secondCeremony, profileID: secondProfile, status: "ready"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(secondProfile, origins: origins, status: "ready")]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(websiteURL: "https://www.example.org"))

        let refused = await model.completeDeviceSignIn(
            request,
            handoff: Self.handoff(confirmed: "https://www.example.org/", domain: ".example.org"),
            adoptedOrigin: nil
        )
        #expect(refused == .failed(DeviceSignInFailure(message: DeviceSignInMessage.sessionUnconfirmed, canRetry: true)))

        let retried = await model.completeDeviceSignIn(
            request,
            handoff: Self.handoff(confirmed: "https://secure.example.org/dashboard", domain: ".example.org"),
            adoptedOrigin: nil,
            addedOrigins: ["https://secure.example.org"]
        )

        #expect(retried == .signedIn(profileID: secondProfile))
        #expect(server.routes.contains("DELETE veetbot.test /v1/browser-profiles/\(firstProfile.uuidString)"))
        #expect(creates.value == 2)
        let begin = try #require(
            server.json(of: "POST veetbot.test /v1/browser-profiles/\(secondProfile.uuidString)/authentication-ceremonies")
        )
        #expect(begin["login_url"] as? String == "https://secure.example.org/")
    }

    @Test
    func anUnconfirmedSessionCancelsAndARetryBeginsAgainOnTheSameProfile() async throws {
        let profileID = UUID()
        let first = UUID()
        let second = UUID()
        let begins = Counter()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                return (201, Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                let id = begins.next() == 1 ? first : second
                return (201, Self.ceremony(id, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(first.uuidString)/handoff":
                return (422, #"{"error":{"code":"session_unconfirmed","message":"Unconfirmed."}}"#)
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(first.uuidString)/cancel":
                return (200, Self.ceremony(first, profileID: profileID, status: "cancelled"))
            case "POST browser.example /authentication/\(second.uuidString)/handoff":
                return (200, #"{"status":"ready"}"#)
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(second.uuidString)":
                return (200, Self.ceremony(second, profileID: profileID, status: "ready"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(profileID, origins: ["https://example.org"], status: "ready")]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(websiteURL: "example.org"))
        let handoff = Self.handoff(confirmed: "https://example.org/")

        let refused = await model.completeDeviceSignIn(request, handoff: handoff, adoptedOrigin: nil)
        #expect(
            refused == .failed(
                DeviceSignInFailure(message: DeviceSignInMessage.sessionUnconfirmed, canRetry: true)
            )
        )
        #expect(server.routes.contains("POST veetbot.test /v1/browser-authentication-ceremonies/\(first.uuidString)/cancel"))
        #expect(model.deviceSignInRequest == request)

        let retried = await model.completeDeviceSignIn(request, handoff: handoff, adoptedOrigin: nil)
        #expect(retried == .signedIn(profileID: profileID))
        #expect(server.routes.filter { $0 == "POST veetbot.test /v1/browser-profiles" }.count == 1)
        #expect(begins.value == 2)
    }

    @Test
    func aLostHandoffAnswerIsResolvedByPollingTheStatus() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let reads = Counter()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                throw URLError(.networkConnectionLost)
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)":
                let status = reads.next() < 3 ? "authentication_required" : "ready"
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: status))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(profileID, origins: ["https://example.org"], status: "ready")]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(
            server, timing: DeviceSignInTiming(pollInterval: 0.01, pollLimit: 30)
        )
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID)))

        let result = await model.completeDeviceSignIn(
            request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
        )

        #expect(result == .signedIn(profileID: profileID))
        #expect(reads.value == 3)
        #expect(server.routes.filter { $0.contains("/handoff") }.count == 1)
        #expect(!server.routes.contains { $0.hasSuffix("/cancel") })
    }

    @Test
    func aHandoffAnswerThatNeverArrivesEndsWithCancelAfterTheLimit() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                throw URLError(.timedOut)
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "authentication_required"))
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)/cancel":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "cancelled"))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID)))

        let result = await model.completeDeviceSignIn(
            request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
        )

        #expect(result == .failed(DeviceSignInFailure(message: DeviceSignInMessage.couldNotConfirm, canRetry: true)))
        #expect(server.routes.last == "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)/cancel")
        #expect(model.selectedBrowserProfileID == nil)
    }

    @Test
    func aLostBeginIsRecoveredByListingCancellingTheNewestOpenCeremonyAndBeginningAgain() async throws {
        try await assertBeginRecovery(firstBegin: { throw URLError(.networkConnectionLost) })
    }

    @Test
    func aConflictWithAnOpenCeremonyIsRecoveredTheSameWay() async throws {
        try await assertBeginRecovery(firstBegin: {
            (409, #"{"error":{"code":"conflict","message":"An authentication ceremony is already open.","details":{},"request_id":"r"}}"#)
        })
    }

    @Test
    func aConflictWithNoOpenCeremonyIsTheLeaseMessageAndCancelsNothing() async throws {
        let profileID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (409, #"{"error":{"code":"conflict","message":"busy","details":{},"request_id":"r"}}"#)
            case "GET veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (200, "[\(Self.ceremony(UUID(), profileID: profileID, status: "cancelled"))]")
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)

        let result = await model.completeDeviceSignIn(
            try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID))),
            handoff: Self.handoff(confirmed: "https://example.org/learn"),
            adoptedOrigin: nil
        )

        #expect(result == .failed(DeviceSignInFailure(message: DeviceSignInMessage.websiteInUse, canRetry: true)))
        #expect(!server.routes.contains { $0.hasSuffix("/cancel") })
        #expect(server.routes.filter { $0.hasSuffix("/authentication-ceremonies") && $0.hasPrefix("POST") }.count == 1)
    }

    @Test
    func aSecondBeginFailureStopsWithTheGenericMessage() async throws {
        let profileID = UUID()
        let open = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (409, #"{"error":{"code":"conflict","message":"busy","details":{},"request_id":"r"}}"#)
            case "GET veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (200, "[\(Self.ceremony(open, profileID: profileID))]")
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(open.uuidString)/cancel":
                return (200, Self.ceremony(open, profileID: profileID, status: "cancelled"))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)

        let result = await model.completeDeviceSignIn(
            try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID))),
            handoff: Self.handoff(confirmed: "https://example.org/learn"),
            adoptedOrigin: nil
        )

        // ADR-0288: a saved login is offered the remote browser as well.
        #expect(
            result == .failed(
                DeviceSignInFailure(
                    message: DeviceSignInMessage.couldNotStart, canRetry: true, offersRemoteBrowser: true
                )
            )
        )
        #expect(server.routes.filter { $0.hasSuffix("/authentication-ceremonies") && $0.hasPrefix("POST") }.count == 2)
    }

    @Test
    func aRejectedBeginOffersTheRemoteBrowserForANewWebsite() async throws {
        let profileID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                return (201, Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (400, #"{"error":{"code":"malformed_request","message":"Extra inputs are not permitted.","details":{},"request_id":"r"}}"#)
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(websiteURL: "example.org"))

        let result = await model.completeDeviceSignIn(
            request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
        )

        #expect(
            result == .failed(
                DeviceSignInFailure(
                    message: DeviceSignInMessage.couldNotStart, canRetry: true, offersRemoteBrowser: true
                )
            )
        )
        #expect(!server.routes.contains { $0.hasPrefix("GET") && $0.hasSuffix("/authentication-ceremonies") })
    }

    @Test
    func choosingTheRemoteBrowserRemovesTheDeviceAttemptAndBeginsARemoteCeremony() async throws {
        let deviceProfile = UUID()
        let remoteProfile = UUID()
        let remoteCeremony = UUID()
        let creates = Counter()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                let id = creates.next() == 1 ? deviceProfile : remoteProfile
                return (201, Self.profile(id, origins: ["https://example.org"], status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(deviceProfile.uuidString)/authentication-ceremonies":
                return (400, #"{"error":{"code":"malformed_request","message":"Extra inputs are not permitted.","details":{},"request_id":"r"}}"#)
            case "POST veetbot.test /v1/browser-profiles/\(deviceProfile.uuidString)/revoke":
                return (200, Self.profile(deviceProfile, origins: ["https://example.org"], status: "revoked"))
            case "DELETE veetbot.test /v1/browser-profiles/\(deviceProfile.uuidString)":
                return (204, "")
            case "POST veetbot.test /v1/browser-profiles/\(remoteProfile.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(remoteCeremony, profileID: remoteProfile, launch: true, remote: true))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.emptyPage)
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(websiteURL: "example.org/login"))
        _ = await model.completeDeviceSignIn(
            request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
        )

        let launch = await model.switchDeviceSignInToRemoteBrowser(request)

        #expect(launch?.fragment == "capability=\(Self.capability)")
        #expect(model.deviceSignInRequest == nil)
        #expect(server.routes.contains("DELETE veetbot.test /v1/browser-profiles/\(deviceProfile.uuidString)"))
        let remoteBegin = try #require(
            server.json(of: "POST veetbot.test /v1/browser-profiles/\(remoteProfile.uuidString)/authentication-ceremonies")
        )
        #expect(remoteBegin["mode"] == nil)
        #expect(remoteBegin["login_url"] as? String == "https://example.org/login")
        #expect(model.browserAuthentication?.id == remoteCeremony)
    }

    @Test
    func tooMuchSiteDataIsRefusedBeforeAnythingIsSent() async throws {
        let server = DeviceFlowServer { _ in nil }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(websiteURL: "example.org"))
        let big = String(repeating: "x", count: WebsiteSessionScope.maximumBodyBytes)
        let handoff = DeviceSessionHandoff(
            confirmedURL: "https://example.org/learn",
            cookies: [],
            origins: [
                HandoffOrigin(origin: "https://example.org", localStorage: [HandoffStorageItem(name: "blob", value: big)])
            ]
        )

        let result = await model.completeDeviceSignIn(request, handoff: handoff, adoptedOrigin: nil)

        #expect(
            result == .failed(
                DeviceSignInFailure(message: DeviceSignInMessage.tooMuchData, canRetry: false, offersRemoteBrowser: true)
            )
        )
        #expect(server.routes.isEmpty)
    }

    @Test
    func theLaunchURLIsNeverPublishedDuringTheDeviceFlow() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                return (201, Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                return (200, #"{"status":"ready"}"#)
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "ready"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(profileID, origins: ["https://example.org"], status: "ready")]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        var launchURLs: [URL?] = []
        var ceremonies: [BrowserAuthenticationView?] = []
        let launchWatch = model.$websiteAuthenticationLaunchURL.sink { launchURLs.append($0) }
        let ceremonyWatch = model.$browserAuthentication.sink { ceremonies.append($0) }
        defer {
            launchWatch.cancel()
            ceremonyWatch.cancel()
        }

        let request = try #require(model.beginDeviceSignIn(websiteURL: "example.org"))
        let result = await model.completeDeviceSignIn(
            request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
        )

        #expect(result == .signedIn(profileID: profileID))
        #expect(!launchURLs.isEmpty)
        #expect(launchURLs.allSatisfy { $0 == nil })
        #expect(ceremonies.allSatisfy { $0 == nil })
    }

    @Test
    func closingTheWindowRemovesAProfileItCreatedThatNeverBecameReady() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                return (201, Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                return (422, #"{"error":{"code":"session_empty","message":"Empty."}}"#)
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)/cancel":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "cancelled"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/revoke":
                return (200, Self.profile(profileID, origins: ["https://example.org"], status: "revoked"))
            case "DELETE veetbot.test /v1/browser-profiles/\(profileID.uuidString)":
                return (204, "")
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.emptyPage)
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(websiteURL: "example.org"))
        let result = await model.completeDeviceSignIn(
            request, handoff: Self.handoff(confirmed: "https://example.org/"), adoptedOrigin: nil
        )
        #expect(result == .failed(DeviceSignInFailure(message: DeviceSignInMessage.sessionEmpty, canRetry: true)))

        await model.abandonDeviceSignIn()

        #expect(model.deviceSignInRequest == nil)
        #expect(server.routes.contains("POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/revoke"))
        #expect(server.routes.contains("DELETE veetbot.test /v1/browser-profiles/\(profileID.uuidString)"))
    }

    @Test
    func closingTheWindowAfterASignInRemovesNothing() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                return (201, Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                return (200, #"{"status":"ready"}"#)
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "ready"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(profileID, origins: ["https://example.org"], status: "ready")]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(websiteURL: "example.org"))
        _ = await model.completeDeviceSignIn(
            request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
        )

        model.finishDeviceSignIn(request)
        await model.abandonDeviceSignIn()

        #expect(model.deviceSignInRequest == nil)
        #expect(!server.routes.contains { $0.hasSuffix("/revoke") || $0.hasPrefix("DELETE") })
    }

    /// Sign in again over an open remote ceremony: begin recovery cancels
    /// that ceremony, so the app forgets it and its link, and Start over can
    /// no longer remove the profile that has just become ready.
    @Test
    func signingInAgainOverAnOpenRemoteCeremonyForgetsItAndKeepsTheProfile() async throws {
        let profileID = UUID()
        let remote = UUID()
        let device = UUID()
        let begins = Counter()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                return (201, Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                switch begins.next() {
                case 1: return (201, Self.ceremony(remote, profileID: profileID, launch: true, remote: true))
                case 2: return (409, #"{"error":{"code":"conflict","message":"Open.","details":{},"request_id":"r"}}"#)
                default: return (201, Self.ceremony(device, profileID: profileID, launch: true))
                }
            case "GET veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (200, "[\(Self.ceremony(remote, profileID: profileID))]")
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(remote.uuidString)/cancel":
                return (200, Self.ceremony(remote, profileID: profileID, status: "cancelled"))
            case "POST browser.example /authentication/\(device.uuidString)/handoff":
                return (200, #"{"status":"ready"}"#)
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(device.uuidString)":
                return (200, Self.ceremony(device, profileID: profileID, status: "ready"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(profileID, origins: ["https://example.org"], status: "ready")]))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/revoke":
                return (200, Self.profile(profileID, origins: ["https://example.org"], status: "revoked"))
            case "DELETE veetbot.test /v1/browser-profiles/\(profileID.uuidString)":
                return (204, "")
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        #expect(await model.createWebsiteAccess(websiteURL: "example.org") != nil)
        #expect(model.browserAuthentication?.id == remote)
        let profile = try JSONDecoder.server.decode(
            BrowserProfileView.self,
            from: Data(Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required").utf8)
        )

        let request = try #require(model.beginDeviceSignIn(profile: profile))
        let result = await model.completeDeviceSignIn(
            request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
        )

        #expect(result == .signedIn(profileID: profileID))
        #expect(server.routes.contains("POST veetbot.test /v1/browser-authentication-ceremonies/\(remote.uuidString)/cancel"))
        #expect(model.browserAuthentication == nil)
        #expect(model.websiteAuthenticationLaunchURL == nil)
        #expect(model.selectedBrowserProfileID == profileID)

        server.clear()
        await model.cancelWebsiteAccessSetup()

        #expect(!server.routes.contains { $0.hasSuffix("/revoke") || $0.hasPrefix("DELETE") })
        #expect(model.selectedBrowserProfileID == profileID)
    }

    /// The remote ceremony that begin recovery cancelled is forgotten even
    /// when the device attempt then fails.
    @Test
    func aRemoteCeremonyThatBeginRecoveryCancelledIsForgottenWhenTheAttemptFails() async throws {
        let profileID = UUID()
        let remote = UUID()
        let device = UUID()
        let begins = Counter()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                return (201, Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                switch begins.next() {
                case 1: return (201, Self.ceremony(remote, profileID: profileID, launch: true, remote: true))
                case 2: return (409, #"{"error":{"code":"conflict","message":"Open.","details":{},"request_id":"r"}}"#)
                default: return (201, Self.ceremony(device, profileID: profileID, launch: true))
                }
            case "GET veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (200, "[\(Self.ceremony(remote, profileID: profileID))]")
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(remote.uuidString)/cancel":
                return (200, Self.ceremony(remote, profileID: profileID, status: "cancelled"))
            case "POST browser.example /authentication/\(device.uuidString)/handoff":
                return (422, #"{"error":{"code":"session_empty","message":"Empty."}}"#)
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(device.uuidString)/cancel":
                return (200, Self.ceremony(device, profileID: profileID, status: "cancelled"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([
                    Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required")
                ]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        #expect(await model.createWebsiteAccess(websiteURL: "example.org") != nil)
        let profile = try JSONDecoder.server.decode(
            BrowserProfileView.self,
            from: Data(Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required").utf8)
        )

        let request = try #require(model.beginDeviceSignIn(profile: profile))
        let result = await model.completeDeviceSignIn(
            request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
        )

        #expect(result == .failed(DeviceSignInFailure(message: DeviceSignInMessage.sessionEmpty, canRetry: true)))
        #expect(model.browserAuthentication == nil)
        #expect(model.websiteAuthenticationLaunchURL == nil)
    }

    // MARK: - The window closes while I'm signed in is handled

    /// The iPad sheet can be swiped away while the profile is still being
    /// created. The attempt stops before any ceremony, removes the profile it
    /// created, and selects nothing, whatever the handoff would have said
    /// (0128-design §5.2).
    @Test(arguments: ["ready", "session_empty"])
    func closingTheWindowWhileTheProfileIsCreatedRemovesItAndSelectsNothing(handoff: String) async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let deleted = Counter()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                return (201, Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                return handoff == "ready"
                    ? (200, #"{"status":"ready"}"#)
                    : (422, #"{"error":{"code":"session_empty","message":"Empty."}}"#)
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)/cancel":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "cancelled"))
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "ready"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/revoke":
                return (200, Self.profile(profileID, origins: ["https://example.org"], status: "revoked"))
            case "DELETE veetbot.test /v1/browser-profiles/\(profileID.uuidString)":
                _ = deleted.next()
                return (204, "")
            case "GET veetbot.test /v1/browser-profiles":
                return (200, deleted.value > 0
                    ? Self.emptyPage
                    : Self.page([Self.profile(profileID, origins: ["https://example.org"], status: "ready")]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(websiteURL: "example.org"))
        let creating = server.hold("POST veetbot.test /v1/browser-profiles")
        let confirming = Task {
            await model.completeDeviceSignIn(
                request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
            )
        }
        #expect(await server.arrival(of: "POST veetbot.test /v1/browser-profiles"))

        await model.abandonDeviceSignIn()
        creating.open()
        let result = await confirming.value

        #expect(result != .signedIn(profileID: profileID))
        #expect(server.routes == [
            "POST veetbot.test /v1/browser-profiles",
            "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/revoke",
            "DELETE veetbot.test /v1/browser-profiles/\(profileID.uuidString)",
            "GET veetbot.test /v1/browser-profiles",
        ])
        #expect(model.selectedBrowserProfileID == nil)
        #expect(model.browserProfiles.isEmpty)
        #expect(model.deviceSignInRequest == nil)
        #expect(!model.isManagingWebsiteAccess)
    }

    /// Closed while the session is handed over for a new website: the attempt,
    /// not the closing window, cleans up, ending the ceremony before it
    /// revokes and deletes the profile.
    @Test
    func closingTheWindowDuringTheHandoffEndsTheCeremonyThenRemovesTheProfile() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                return (201, Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                return (422, #"{"error":{"code":"session_empty","message":"Empty."}}"#)
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)/cancel":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "cancelled"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/revoke":
                return (200, Self.profile(profileID, origins: ["https://example.org"], status: "revoked"))
            case "DELETE veetbot.test /v1/browser-profiles/\(profileID.uuidString)":
                return (204, "")
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.emptyPage)
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(websiteURL: "example.org"))
        let handingOff = server.hold("POST browser.example /authentication/\(ceremonyID.uuidString)/handoff")
        let confirming = Task {
            await model.completeDeviceSignIn(
                request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
            )
        }
        #expect(await server.arrival(of: "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff"))

        await model.abandonDeviceSignIn()
        handingOff.open()
        _ = await confirming.value

        #expect(server.routes == [
            "POST veetbot.test /v1/browser-profiles",
            "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies",
            "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff",
            "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)/cancel",
            "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/revoke",
            "DELETE veetbot.test /v1/browser-profiles/\(profileID.uuidString)",
            "GET veetbot.test /v1/browser-profiles",
        ])
        #expect(model.selectedBrowserProfileID == nil)
    }

    /// Signing in again, closed while the session is handed over: the
    /// existing profile stays, but nothing more is read and it is not chosen
    /// for new chats.
    @Test
    func closingASignInAgainWindowDuringTheHandoffSelectsNothing() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                return (200, #"{"status":"ready"}"#)
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "ready"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(profileID, origins: ["https://example.org"], status: "ready")]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: try Self.profileView(profileID)))
        let handingOff = server.hold("POST browser.example /authentication/\(ceremonyID.uuidString)/handoff")
        let confirming = Task {
            await model.completeDeviceSignIn(
                request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
            )
        }
        #expect(await server.arrival(of: "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff"))

        await model.abandonDeviceSignIn()
        handingOff.open()
        let result = await confirming.value

        #expect(result != .signedIn(profileID: profileID))
        #expect(server.routes == [
            "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies",
            "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff",
        ])
        #expect(model.selectedBrowserProfileID == nil)
    }

    /// A connection change during the handoff: the old client would carry
    /// the new credential, so the attempt sends nothing more.
    @Test
    func aConnectionChangeDuringTheHandoffSendsNothingMore() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                return (200, #"{"status":"ready"}"#)
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "ready"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(profileID, origins: ["https://example.org"], status: "ready")]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(profile: try Self.profileView(profileID)))
        let handingOff = server.hold("POST browser.example /authentication/\(ceremonyID.uuidString)/handoff")
        let confirming = Task {
            await model.completeDeviceSignIn(
                request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
            )
        }
        #expect(await server.arrival(of: "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff"))

        #expect(await model.configure(baseURLString: "https://veetbot.test", token: "another-token"))
        server.clear()
        handingOff.open()
        let result = await confirming.value

        #expect(result != .signedIn(profileID: profileID))
        #expect(server.routes.isEmpty)
        #expect(model.selectedBrowserProfileID == nil)
    }

    /// I'm signed in from a window that is no longer on screen starts nothing.
    @Test
    func anAttemptWhoseWindowClosedSendsNothing() async throws {
        let server = DeviceFlowServer { _ in nil }
        let model = try await configuredModel(server)
        let request = try #require(model.beginDeviceSignIn(websiteURL: "example.org"))
        await model.abandonDeviceSignIn()

        let result = await model.completeDeviceSignIn(
            request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
        )

        #expect(result != .signedIn(profileID: UUID()))
        #expect(server.routes.isEmpty)
        #expect(!model.isManagingWebsiteAccess)
    }

    @Test
    func finishingAnEarlierWindowLeavesTheCurrentSignInOpen() async throws {
        let server = DeviceFlowServer { _ in nil }
        let model = try await configuredModel(server)
        let earlier = try #require(model.beginDeviceSignIn(websiteURL: "example.org"))
        let current = try #require(model.beginDeviceSignIn(websiteURL: "example.net"))

        model.finishDeviceSignIn(earlier)
        #expect(model.deviceSignInRequest == current)

        model.finishDeviceSignIn(current)
        #expect(model.deviceSignInRequest == nil)
    }

    @Test
    func aConnectionChangeClosesTheWindow() async throws {
        let server = DeviceFlowServer { _ in nil }
        let model = try await configuredModel(server)
        #expect(model.beginDeviceSignIn(websiteURL: "example.org") != nil)

        #expect(await model.configure(baseURLString: "https://veetbot.test", token: "another-token"))

        #expect(model.deviceSignInRequest == nil)
    }

    @Test(arguments: ["", "http://example.org", "https://example.org:8443", "https://user@example.org"])
    func anInvalidWebsiteOpensNoWindow(input: String) async throws {
        let server = DeviceFlowServer { _ in nil }
        let model = try await configuredModel(server)

        #expect(model.beginDeviceSignIn(websiteURL: input) == nil)
        #expect(model.deviceSignInRequest == nil)
        #expect(model.errorMessage != nil)
    }

    // MARK: - Remote ceremonies (D16)

    @Test
    func becomingActiveRefreshesAnOpenRemoteCeremony() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles":
                return (201, Self.profile(profileID, origins: ["https://example.org"], status: "authentication_required"))
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true, remote: true))
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "ready"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(profileID, origins: ["https://example.org"], status: "ready")]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        #expect(await model.createWebsiteAccess(websiteURL: "example.org") != nil)
        server.clear()

        await model.refreshOpenRemoteAuthentication()

        #expect(server.routes.first == "GET veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)")
        #expect(model.browserAuthentication?.status == .ready)
        #expect(model.selectedBrowserProfileID == profileID)

        server.clear()
        await model.refreshOpenRemoteAuthentication()
        #expect(server.routes.isEmpty)
    }

    @Test
    func reconcileRefreshesTheNewestOpenCeremonyOfAProfileThatIsNotReady() async throws {
        let waiting = UUID()
        let ready = UUID()
        let older = UUID()
        let newest = UUID()
        let closed = UUID()
        let profileReads = Counter()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "GET veetbot.test /v1/browser-profiles":
                let status = profileReads.next() == 1 ? "authentication_required" : "ready"
                return (200, Self.page([
                    Self.profile(waiting, origins: ["https://example.org"], status: status),
                    Self.profile(ready, origins: ["https://news.example.org"], status: "ready"),
                ]))
            case "GET veetbot.test /v1/browser-profiles/\(waiting.uuidString)/authentication-ceremonies":
                return (200, "[\(Self.ceremony(older, profileID: waiting, expires: "2099-09-25T12:01:00Z")),\(Self.ceremony(newest, profileID: waiting, expires: "2099-09-25T12:04:00Z")),\(Self.ceremony(closed, profileID: waiting, status: "cancelled", expires: "2099-09-25T12:09:00Z"))]")
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(newest.uuidString)":
                return (200, Self.ceremony(newest, profileID: waiting, status: "ready"))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)

        await model.refreshBrowserProfiles()

        #expect(server.routes == [
            "GET veetbot.test /v1/browser-profiles",
            "GET veetbot.test /v1/browser-profiles/\(waiting.uuidString)/authentication-ceremonies",
            "GET veetbot.test /v1/browser-authentication-ceremonies/\(newest.uuidString)",
            "GET veetbot.test /v1/browser-profiles",
        ])
        #expect(model.browserProfiles.allSatisfy { $0.status == .ready })
        #expect(model.errorMessage == nil)
    }

    // MARK: - Helpers

    /// A short poll limit keeps the give-up case fast; a case that must
    /// succeed by polling passes a generous one, so a loaded machine cannot
    /// time it out.
    /// ADR-0280: the sign-in card opens the device sign-in for the waiting
    /// website, at the origin the run waits on, and only the chat presents it;
    /// it loads the saved logins first when the app has none yet.
    @Test(arguments: [
        ("https://portal.example.org", "https://portal.example.org/"),
        ("https://elsewhere.test", "https://example.org/"),
    ])
    func theSignInCardOpensSignInForTheWaitingWebsite(origin: String, start: String) async throws {
        let profileID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(
                    profileID, origins: ["https://example.org", "https://portal.example.org"], status: "needs_user"
                )]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        let prompt = try #require(Self.waitForSignIn(model, profileID: profileID, origin: origin))

        await model.signInToContinue(prompt)

        let request = try #require(model.deviceSignInRequest(for: .chat))
        #expect(request.profileID == profileID)
        #expect(request.startURL.absoluteString == start)
        #expect(model.deviceSignInRequest(for: .websiteAccess) == nil)
        #expect(!model.isWebsiteAccessPresented)

        let fromSettings = try #require(model.beginDeviceSignIn(websiteURL: "example.org"))
        #expect(model.deviceSignInRequest(for: .websiteAccess) == fromSettings)
        #expect(model.deviceSignInRequest(for: .chat) == nil)
    }

    // MARK: - A saved login signs in again the way it last did (ADR-0297)

    /// Serves one login whose latest sign-in began as `lastSignIn`, and one remote ceremony.
    private func rememberedLoginServer(
        profileID: UUID, ceremonyID: UUID, lastSignIn: String?
    ) -> DeviceFlowServer {
        DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true, remote: true))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(
                    profileID, origins: ["https://secure.example.org", "https://example.org"],
                    status: "needs_user", lastSignIn: lastSignIn
                )]))
            case "GET veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (200, "[]")
            default:
                return nil
            }
        }
    }

    @Test
    func aSignInCardOpensTheRemoteBrowserForALoginLastSignedInThatWay() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = rememberedLoginServer(profileID: profileID, ceremonyID: ceremonyID, lastSignIn: "remote")
        let model = try await configuredModel(server)
        let prompt = try #require(
            Self.waitForSignIn(model, profileID: profileID, origin: "https://example.org")
        )

        await model.signInToContinue(prompt)

        #expect(model.deviceSignInRequest == nil)
        #expect(model.isWebsiteAccessPresented)
        let launch = try #require(model.websiteAuthenticationLaunchURL)
        #expect(launch.absoluteString.hasPrefix("https://browser.example/authentication/\(ceremonyID.uuidString)"))
        let begin = try #require(
            server.json(of: "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies")
        )
        #expect(begin["mode"] == nil)
        #expect(begin["login_url"] as? String == "https://example.org/")
    }

    @Test(arguments: [nil, "device"] as [String?])
    func aSignInCardOpensTheDeviceWindowOtherwise(lastSignIn: String?) async throws {
        let profileID = UUID()
        let server = rememberedLoginServer(profileID: profileID, ceremonyID: UUID(), lastSignIn: lastSignIn)
        let model = try await configuredModel(server)
        let prompt = try #require(
            Self.waitForSignIn(model, profileID: profileID, origin: "https://example.org")
        )

        await model.signInToContinue(prompt)

        #expect(model.deviceSignInRequest(for: .chat)?.profileID == profileID)
        #expect(model.websiteAuthenticationLaunchURL == nil)
    }

    @Test
    func signInAgainInWebsiteAccessUsesTheRememberedWay() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = rememberedLoginServer(profileID: profileID, ceremonyID: ceremonyID, lastSignIn: "remote")
        let model = try await configuredModel(server)
        let profile = try JSONDecoder.server.decode(
            BrowserProfileView.self,
            from: Data(Self.profile(
                profileID, origins: ["https://example.org"], status: "needs_user", lastSignIn: "remote"
            ).utf8)
        )

        await model.beginSignIn(profile: profile)

        #expect(model.deviceSignInRequest == nil)
        #expect(model.websiteAuthenticationLaunchURL != nil)
        #expect(!model.isWebsiteAccessPresented, "the launch link is already on this screen")
        #expect(WebsiteAccessActions.offersDeviceSignIn(profile))
    }

    /// Beginning a device sign-in changed the remembered way on the server, so a
    /// row left showing the old one would reopen the way the owner just moved away from.
    @Test
    func aFailedDeviceSignInStillRemembersTheDeviceWay() async throws {
        let profileID = UUID()
        let ceremonyID = UUID()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(
                    profileID, origins: ["https://example.org"], status: "needs_user", lastSignIn: "remote"
                )]))
            case "GET veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (200, "[]")
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (201, Self.ceremony(ceremonyID, profileID: profileID, launch: true))
            case "POST browser.example /authentication/\(ceremonyID.uuidString)/handoff":
                return (422, #"{"error":{"code":"session_empty","message":"Empty."}}"#)
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(ceremonyID.uuidString)/cancel":
                return (200, Self.ceremony(ceremonyID, profileID: profileID, status: "cancelled"))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)
        await model.refreshBrowserProfiles()
        let profile = try #require(model.browserProfiles.first)
        #expect(profile.lastSignInMode == .remote)
        let request = try #require(model.beginDeviceSignIn(profile: profile))

        let result = await model.completeDeviceSignIn(
            request, handoff: Self.handoff(confirmed: "https://example.org/learn"), adoptedOrigin: nil
        )

        #expect(result == .failed(DeviceSignInFailure(message: DeviceSignInMessage.sessionEmpty, canRetry: true)))
        #expect(model.browserProfiles.first?.lastSignInMode == .device)
    }

    /// Opening the window begins nothing on the server, so closing it changes nothing.
    @Test
    func aDeviceWindowClosedUnusedKeepsTheRememberedWay() async throws {
        let profileID = UUID()
        let server = rememberedLoginServer(profileID: profileID, ceremonyID: UUID(), lastSignIn: "remote")
        let model = try await configuredModel(server)
        await model.refreshBrowserProfiles()
        let profile = try #require(model.browserProfiles.first)
        #expect(profile.lastSignInMode == .remote)
        _ = try #require(model.beginDeviceSignIn(profile: profile))

        await model.abandonDeviceSignIn()

        #expect(model.browserProfiles.first?.lastSignInMode == .remote)
    }

    @Test
    func aLoginWithNoRememberedWayNeedsNoSecondButton() throws {
        let profile = try JSONDecoder.server.decode(
            BrowserProfileView.self,
            from: Data(Self.profile(UUID(), origins: ["https://example.org"], status: "needs_user").utf8)
        )
        #expect(profile.lastSignInMode == nil)
        #expect(!WebsiteAccessActions.offersDeviceSignIn(profile), "Sign in again already opens it")
    }

    /// A card the run no longer waits on opens nothing: the owner may have
    /// moved on, or the run resumed or ended, while the saved logins loaded.
    @Test(arguments: ["another run", "resumed", "ended"])
    func aSignInCardTheRunNoLongerWaitsOnOpensNothing(change: String) async throws {
        let profileID = UUID()
        let server = DeviceFlowServer { request in
            Self.route(request) == "GET veetbot.test /v1/browser-profiles"
                ? (200, Self.page([Self.profile(profileID, origins: ["https://example.org"], status: "needs_user")]))
                : nil
        }
        let model = try await configuredModel(server)
        let prompt = try #require(Self.waitForSignIn(model, profileID: profileID, origin: "https://example.org"))
        switch change {
        case "another run":
            model.runState.begin(runID: UUID(), status: .running)
        case "resumed":
            model.runState.reduce(SSEFrame(id: 2, event: "run.resumed", data: [
                "run_id": .string(prompt.runID.uuidString),
            ]))
        default:
            model.runState.reduce(SSEFrame(id: 2, event: "run.cancelled", data: [
                "run_id": .string(prompt.runID.uuidString),
            ]))
        }

        await model.signInToContinue(prompt)

        #expect(model.deviceSignInRequest == nil)
        #expect(!model.isWebsiteAccessPresented)
    }

    /// The open chat's run pauses for sign-in to `profileID`, as the stream reports it.
    private static func waitForSignIn(
        _ model: ChatViewModel, profileID: UUID, origin: String, expiresAt: String = future
    ) -> ClarifyingQuestionPrompt? {
        let runID = UUID()
        model.runState.begin(runID: runID, status: .running)
        model.runState.reduce(SSEFrame(id: 1, event: "run.waiting_for_user", data: [
            "run_id": .string(runID.uuidString),
            "question_id": .string(UUID().uuidString),
            "suspension": .object([
                "kind": .string("user"),
                "sign_in": .object([
                    "browser_profile_id": .string(profileID.uuidString),
                    "origin": .string(origin),
                    "expires_at": .string(expiresAt),
                ]),
            ]),
        ]))
        return model.runState.clarifyingQuestion
    }

    /// Without a waiting website the card opens Website Access instead.
    @Test
    func aSignInCardWithoutAWebsiteOpensWebsiteAccess() async throws {
        let server = DeviceFlowServer { request in
            Self.route(request) == "GET veetbot.test /v1/browser-profiles" ? (200, Self.page([])) : nil
        }
        let model = try await configuredModel(server)
        let prompt = ClarifyingQuestionPrompt(
            questionID: UUID(), runID: UUID(), question: "Please sign in.",
            signIn: BrowserSignInPause(profileID: nil, origin: nil)
        )

        await model.signInToContinue(prompt)

        #expect(model.deviceSignInRequest == nil)
        #expect(model.isWebsiteAccessPresented)
    }

    /// ADR-0280: verified sign-in resumes a run that waits on a website, so no
    /// typed reply reaches the run; the composer's text is not consumed.
    @Test
    func aReplyCannotAnswerAPauseThatWaitsOnAWebsite() async throws {
        let server = Self.inputAcceptingServer()
        let model = try await configuredModel(server)
        let prompt = try #require(Self.waitForSignIn(model, profileID: UUID(), origin: "https://example.org"))

        let sent = await model.send("I signed in")
        let answered = await model.answerQuestion(prompt, answer: "I've signed in.")

        #expect(!sent)
        #expect(!answered)
        #expect(!server.routes.contains { $0.hasSuffix("/input") })
        #expect(model.runState.clarifyingQuestion?.questionID == prompt.questionID)
    }

    /// Once the wait expires the server no longer resumes the run by itself, so
    /// a reply is again the way to continue it.
    @Test(arguments: ["composer", "card"])
    func aReplyAnswersAPauseWhoseWaitHasExpired(path: String) async throws {
        let server = Self.inputAcceptingServer()
        let model = try await configuredModel(server)
        let prompt = try #require(Self.waitForSignIn(
            model, profileID: UUID(), origin: "https://example.org",
            expiresAt: "2020-01-01T00:00:00Z"
        ))
        #expect(!prompt.awaitsVerifiedSignIn())

        let delivered = path == "composer"
            ? await model.send("I signed in")
            : await model.answerQuestion(prompt, answer: "I've signed in.")

        #expect(delivered)
        #expect(server.routes.contains { $0.hasSuffix("/input") })
        #expect(!model.runState.docksAttention)
    }

    /// Past the run's own deadline a reply could only make it fail, so none is sent.
    @Test(arguments: [true, false])
    func aReplyCannotAnswerAPausePastItsRunDeadline(waitsOnAWebsite: Bool) async throws {
        let server = Self.inputAcceptingServer()
        let model = try await configuredModel(server)
        let runID = UUID()
        var signIn: [String: JSONValue] = ["run_deadline_at": .string("2020-01-01T00:00:00Z")]
        if waitsOnAWebsite {
            signIn["browser_profile_id"] = .string(UUID().uuidString)
            signIn["expires_at"] = .string("2020-01-01T00:00:00Z")
        }
        model.runState.begin(runID: runID, status: .running)
        model.runState.reduce(SSEFrame(id: 1, event: "run.waiting_for_user", data: [
            "run_id": .string(runID.uuidString),
            "question_id": .string(UUID().uuidString),
            "suspension": .object(["kind": .string("user"), "sign_in": .object(signIn)]),
        ]))
        let prompt = try #require(model.runState.clarifyingQuestion)

        let sent = await model.send("I signed in")
        let answered = await model.answerQuestion(prompt, answer: "I've signed in.")

        #expect(!sent)
        #expect(!answered)
        #expect(!server.routes.contains { $0.hasSuffix("/input") })
    }

    /// Without a waiting website nothing else can resume the run, so the card's
    /// fixed reply and the composer both still answer it.
    @Test(arguments: ["composer", "card"])
    func aReplyStillAnswersAPauseWithoutAWebsite(path: String) async throws {
        let server = Self.inputAcceptingServer()
        let model = try await configuredModel(server)
        let runID = UUID()
        model.runState.begin(runID: runID, status: .running)
        model.runState.reduce(SSEFrame(id: 1, event: "run.waiting_for_user", data: [
            "run_id": .string(runID.uuidString),
            "question_id": .string(UUID().uuidString),
            "suspension": .object(["kind": .string("user"), "sign_in": .object([:])]),
        ]))
        let prompt = try #require(model.runState.clarifyingQuestion)

        let delivered = path == "composer"
            ? await model.send("I signed in")
            : await model.answerQuestion(prompt, answer: "I've signed in.")

        #expect(delivered)
        #expect(server.routes.contains { $0.hasSuffix("/input") })
        #expect(!model.runState.docksAttention)
    }

    /// A stub that accepts any run's input, so only the client can hold a reply back.
    private static func inputAcceptingServer() -> DeviceFlowServer {
        DeviceFlowServer { request in
            guard let path = request.url?.path, path.hasSuffix("/input") else { return nil }
            let runID = path.split(separator: "/").dropLast().last.map(String.init) ?? ""
            return (202, "{\"run_id\":\"\(runID)\",\"status\":\"QUEUED\"}")
        }
    }

    private func configuredModel(
        _ server: DeviceFlowServer,
        timing: DeviceSignInTiming = DeviceSignInTiming(pollInterval: 0.01, pollLimit: 0.2),
        tokens: any TokenStore = InMemoryTokenStore(),
        installation: String? = nil
    ) async throws -> ChatViewModel {
        let suiteName = "com.veetbot.tests.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suiteName))
        defaults.removePersistentDomain(forName: suiteName)
        let model = ChatViewModel(
            tokenStore: tokens,
            configurationStore: ConnectionConfigurationStore(defaults: defaults),
            historyStore: VolatileSessionHistoryStore(),
            deviceRegistrationCoordinator: installation.map {
                DeviceRegistrationCoordinator(identityStore: InMemoryInstallationIdentityStore(installationID: $0))
            } ?? DeviceRegistrationCoordinator(),
            urlSession: URLSession(configuration: server.configuration(base: .ephemeral)),
            deviceHandoffClient: DeviceSignInHandoffClient(
                session: URLSession(
                    configuration: server.configuration(
                        base: DeviceSignInHandoffClient.makeSessionConfiguration()
                    ),
                    delegate: RejectRedirectsDelegate(),
                    delegateQueue: nil
                )
            ),
            deviceSignInTiming: timing
        )
        #expect(await model.configure(baseURLString: "https://veetbot.test", token: "test-token"))
        server.clear()
        return model
    }

    private func assertBeginRecovery(
        firstBegin: @escaping @Sendable () throws -> (Int, String)
    ) async throws {
        let profileID = UUID()
        let stale = UUID()
        let open = UUID()
        let fresh = UUID()
        let begins = Counter()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                if begins.next() == 1 { return try firstBegin() }
                return (201, Self.ceremony(fresh, profileID: profileID, launch: true))
            case "GET veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies":
                return (200, "[\(Self.ceremony(stale, profileID: profileID, expires: "2099-09-25T12:00:00Z")),\(Self.ceremony(open, profileID: profileID, status: "needs_user", expires: "2099-09-25T12:04:00Z")),\(Self.ceremony(UUID(), profileID: profileID, expires: "2020-01-01T00:00:00Z"))]")
            case "POST veetbot.test /v1/browser-authentication-ceremonies/\(open.uuidString)/cancel":
                return (200, Self.ceremony(open, profileID: profileID, status: "cancelled"))
            case "POST browser.example /authentication/\(fresh.uuidString)/handoff":
                return (200, #"{"status":"ready"}"#)
            case "GET veetbot.test /v1/browser-authentication-ceremonies/\(fresh.uuidString)":
                return (200, Self.ceremony(fresh, profileID: profileID, status: "ready"))
            case "GET veetbot.test /v1/browser-profiles":
                return (200, Self.page([Self.profile(profileID, origins: ["https://example.org"], status: "ready")]))
            default:
                return nil
            }
        }
        let model = try await configuredModel(server)

        let result = await model.completeDeviceSignIn(
            try #require(model.beginDeviceSignIn(profile: Self.profileView(profileID))),
            handoff: Self.handoff(confirmed: "https://example.org/learn"),
            adoptedOrigin: nil
        )

        #expect(result == .signedIn(profileID: profileID))
        #expect(Array(server.routes.prefix(4)) == [
            "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies",
            "GET veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies",
            "POST veetbot.test /v1/browser-authentication-ceremonies/\(open.uuidString)/cancel",
            "POST veetbot.test /v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies",
        ])
        #expect(!server.routes.contains { $0.contains(stale.uuidString) })
    }

    nonisolated private static func route(_ request: URLRequest) -> String {
        "\(request.httpMethod ?? "") \(request.url?.host ?? "") \(request.url?.path ?? "")"
    }

    nonisolated private static func handoff(confirmed: String, domain: String = "example.org") -> DeviceSessionHandoff {
        let origin = WebsiteSessionScope.origin(of: URL(string: confirmed)!)!
        return DeviceSessionHandoff(
            confirmedURL: confirmed.components(separatedBy: "#")[0],
            cookies: [
                HandoffCookie(
                    name: "session", value: "opaque-session-value", domain: domain, path: "/",
                    expires: 1_900_000_000, httpOnly: true, secure: true, sameSite: .lax
                )
            ],
            origins: [HandoffOrigin(origin: origin, localStorage: [HandoffStorageItem(name: "k", value: "v")])]
        )
    }

    nonisolated private static func profile(
        _ id: UUID, origins: [String], status: String, lastSignIn: String? = nil
    ) -> String {
        let list = origins.map { "\"\($0)\"" }.joined(separator: ",")
        let mode = lastSignIn.map { "\"\($0)\"" } ?? "null"
        return #"{"id":"\#(id.uuidString)","allowed_origins":[\#(list)],"status":"\#(status)","generation":3,"created_at":"2026-09-25T12:00:00Z","updated_at":"2026-09-25T12:00:00Z","last_used_at":null,"last_sign_in_mode":\#(mode)}"#
    }

    nonisolated private static func profileView(_ id: UUID) throws -> BrowserProfileView {
        try JSONDecoder.server.decode(
            BrowserProfileView.self,
            from: Data(profile(id, origins: ["https://example.org"], status: "needs_user").utf8)
        )
    }

    nonisolated private static func page(_ items: [String]) -> String {
        "{\"items\":[\(items.joined(separator: ","))],\"next_cursor\":null}"
    }

    nonisolated private static func ceremony(
        _ id: UUID, profileID: UUID, status: String = "authentication_required",
        expires: String = future, launch: Bool = false, remote: Bool = false
    ) -> String {
        let suffix = remote ? "" : "/handoff"
        let launchURL = launch
            ? "\"https://browser.example/authentication/\(id.uuidString)\(suffix)#capability=\(capability)\""
            : "null"
        return #"{"id":"\#(id.uuidString)","profile_id":"\#(profileID.uuidString)","status":"\#(status)","expires_at":"\#(expires)","launch_url":\#(launchURL)}"#
    }
}

/// A counter the stub's handler can advance from any thread.
final class Counter: @unchecked Sendable {
    private let lock = NSLock()
    private var count = 0

    var value: Int { lock.withLock { count } }

    func next() -> Int {
        lock.withLock {
            count += 1
            return count
        }
    }
}

/// Routes every request of one test, recording each after `configure`.
/// `GET /v1/sessions` answers an empty history; a nil answer is unexpected.
final class DeviceFlowServer: @unchecked Sendable {
    struct Entry {
        let route: String
        let body: Data
        let capability: String?
        let authorization: String?
        let url: String
    }

    typealias Handler = @Sendable (URLRequest) throws -> (Int, String)?

    let id = UUID().uuidString
    private let handler: Handler
    private let lock = NSLock()
    private var entries: [Entry] = []
    private var holds: [String: Gate] = [:]

    init(handler: @escaping Handler) {
        self.handler = handler
        DeviceFlowURLProtocol.register(self)
    }

    var routes: [String] { lock.withLock { entries.map(\.route) } }

    func clear() { lock.withLock { entries.removeAll() } }

    func entry(of route: String) -> Entry? { lock.withLock { entries.first { $0.route == route } } }

    func entryURL(of route: String) -> String? { entry(of: route)?.url }

    func json(of route: String) -> [String: Any]? {
        entry(of: route).flatMap { try? JSONSerialization.jsonObject(with: $0.body) as? [String: Any] }
    }

    func configuration(base: URLSessionConfiguration) -> URLSessionConfiguration {
        base.protocolClasses = [DeviceFlowURLProtocol.self]
        base.httpAdditionalHeaders = [DeviceFlowURLProtocol.serverHeader: id]
        return base
    }

    /// Holds every answer to `route` until the gate opens. The request is
    /// recorded when it arrives; the loading thread, which every stubbed
    /// session shares, stays free for other requests meanwhile.
    func hold(_ route: String) -> Gate {
        let gate = Gate()
        lock.withLock { holds[route] = gate }
        return gate
    }

    func gate(for request: URLRequest) -> Gate? {
        lock.withLock { holds[Self.route(of: request)] }
    }

    /// Waits up to five seconds for `route` to arrive.
    func arrival(of route: String) async -> Bool {
        for _ in 0..<500 {
            if routes.contains(route) { return true }
            try? await Task.sleep(nanoseconds: 10_000_000)
        }
        return routes.contains(route)
    }

    func answer(_ request: URLRequest, body: Data) throws -> (Int, String) {
        if Self.route(of: request) == "GET veetbot.test /v1/sessions" {
            return (200, #"{"items":[],"next_cursor":null}"#)
        }
        record(request, body: body)
        return try respond(to: request)
    }

    func record(_ request: URLRequest, body: Data) {
        lock.withLock {
            entries.append(
                Entry(
                    route: Self.route(of: request), body: body,
                    capability: request.value(forHTTPHeaderField: DeviceSignInHandoffClient.capabilityHeader),
                    authorization: request.value(forHTTPHeaderField: "Authorization"),
                    url: request.url?.absoluteString ?? ""
                )
            )
        }
    }

    func respond(to request: URLRequest) throws -> (Int, String) {
        guard let answer = try handler(request) else {
            Issue.record("unexpected request: \(Self.route(of: request))")
            return (500, #"{"error":{"code":"internal_error","message":"unexpected","details":{},"request_id":"t"}}"#)
        }
        return answer
    }

    private static func route(of request: URLRequest) -> String {
        "\(request.httpMethod ?? "") \(request.url?.host ?? "") \(request.url?.path ?? "")"
    }
}

/// Opens once; what waits on it then runs.
final class Gate: @unchecked Sendable {
    private let lock = NSLock()
    private var isOpen = false
    private var waiting: [() -> Void] = []

    func open() {
        let run: [() -> Void] = lock.withLock {
            isOpen = true
            defer { waiting = [] }
            return waiting
        }
        run.forEach { $0() }
    }

    func whenOpen(_ body: @escaping () -> Void) {
        let now: Bool = lock.withLock {
            if isOpen { return true }
            waiting.append(body)
            return false
        }
        if now { body() }
    }
}

final class DeviceFlowURLProtocol: URLProtocol {
    static let serverHeader = "X-Veetbot-Test-Device-Server"
    private static let lock = NSLock()
    nonisolated(unsafe) private static var servers: [String: DeviceFlowServer] = [:]

    static func register(_ server: DeviceFlowServer) {
        lock.withLock { servers[server.id] = server }
    }

    override static func canInit(with request: URLRequest) -> Bool { true }
    override static func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        guard
            let id = request.value(forHTTPHeaderField: Self.serverHeader),
            let server = Self.lock.withLock({ Self.servers[id] }),
            request.url != nil
        else {
            client?.urlProtocol(self, didFailWithError: URLError(.unknown))
            return
        }
        if let gate = server.gate(for: request) {
            // A held answer is delivered later on this loading thread, as
            // URLProtocol requires.
            server.record(request, body: readBody())
            heldServer = server
            let thread = Thread.current
            let modes = [RunLoop.current.currentMode?.rawValue ?? RunLoop.Mode.default.rawValue]
            gate.whenOpen { [self] in
                perform(#selector(deliverHeldAnswer), on: thread, with: nil, waitUntilDone: false, modes: modes)
            }
            return
        }
        deliver { try server.answer(request, body: readBody()) }
    }

    override func stopLoading() {}

    private var heldServer: DeviceFlowServer?

    @objc private func deliverHeldAnswer() {
        guard let server = heldServer else { return }
        deliver { try server.respond(to: request) }
    }

    private func deliver(_ answer: () throws -> (Int, String)) {
        do {
            let (status, body) = try answer()
            let response = HTTPURLResponse(
                url: request.url!, statusCode: status, httpVersion: nil,
                headerFields: ["Content-Type": "application/json"]
            )!
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Data(body.utf8))
            client?.urlProtocolDidFinishLoading(self)
        } catch {
            client?.urlProtocol(self, didFailWithError: error)
        }
    }

    private func readBody() -> Data {
        if let body = request.httpBody { return body }
        guard let stream = request.httpBodyStream else { return Data() }
        stream.open()
        defer { stream.close() }
        var collected = Data()
        var buffer = [UInt8](repeating: 0, count: 4_096)
        while stream.hasBytesAvailable {
            let count = stream.read(&buffer, maxLength: buffer.count)
            if count <= 0 { break }
            collected.append(buffer, count: count)
        }
        return collected
    }
}
