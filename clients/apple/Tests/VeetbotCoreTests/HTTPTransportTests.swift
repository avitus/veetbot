import Foundation
import Security
import Testing

@testable import VeetbotCore

@Suite(.serialized) struct HTTPTransportTests {
    @Test
    func testHTTPSIsRequired() throws {
        do {
            _ = try ConnectionConfiguration(baseURLString: "http://host:8000")
            Issue.record("expected plaintext URL to be rejected")
        } catch let error as ConnectionConfigurationError {
            #expect(error == .httpsRequired)
        } catch {
            Issue.record("unexpected error: \(error)")
        }
        _ = try ConnectionConfiguration(baseURLString: "https://host:8000")
    }

    @Test
    func testConnectionRejectsEveryDocumentedUnsafeBaseURLShape() {
        let cases: [(String, ConnectionConfigurationError)] = [
            ("https://user:password@host.example", .credentialsNotAllowed),
            ("https://host.example?token=secret", .baseURLMustNotContainQueryOrFragment),
            ("https://host.example#credentials", .baseURLMustNotContainQueryOrFragment),
        ]

        for (value, expected) in cases {
            do {
                _ = try ConnectionConfiguration(baseURLString: value)
                Issue.record("expected \(value) to be rejected")
            } catch let error as ConnectionConfigurationError {
                #expect(error == expected)
            } catch {
                Issue.record("unexpected error for \(value): \(error)")
            }
        }
    }

    @Test
    func testRoutePathCharactersArePercentEncoded() throws {
        let configuration = try ConnectionConfiguration(
            baseURLString: "https://host.example/base%20path"
        )
        let url = try configuration.url(path: "/v1/artifacts/a value")

        #expect(url.absoluteString == "https://host.example/base%20path/v1/artifacts/a%20value")
    }

    @Test
    func testInMemoryTokenStoreMatchesKeychainNormalization() async throws {
        let store = InMemoryTokenStore()
        await store.saveToken("  secret\n")
        #expect(await store.readToken() == "secret")
        await store.saveToken(" \n ")
        #expect(await store.readToken() == nil)
    }

    @Test
    func testSessionTokenStoreDoesNotReopenKeychainForEveryRequest() async throws {
        let durable = OneSuccessfulReadTokenStore(token: "device-token")
        let store = SessionTokenStore(durable: durable)

        #expect(try await store.readToken() == "device-token")
        #expect(try await store.readToken() == "device-token")
        #expect(await durable.readCount == 1)
    }

    @Test
    func testWebsiteAccessUsesProfileIdentifiersAndDirectAuthenticationCeremonies() async throws {
        defer { StubURLProtocol.handler = nil }
        let profileID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-0000000000a1")
        )
        let authenticationID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-0000000000a2")
        )
        let lock = NSLock()
        var requests: [URLRequest] = []
        StubURLProtocol.handler = { request in
            lock.withLock { requests.append(request) }
            let path = request.url?.path ?? ""
            let body: String
            let statusCode: Int
            switch (request.httpMethod, path) {
            case ("POST", "/v1/browser-profiles"):
                statusCode = 201
                body = #"{"id":"\#(profileID.uuidString)","allowed_origins":["https://example.org"],"status":"authentication_required","generation":1,"created_at":"2026-08-22T12:00:00Z","updated_at":"2026-08-22T12:00:00Z","last_used_at":null}"#
            case ("POST", "/v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies"):
                statusCode = 201
                body = #"{"id":"\#(authenticationID.uuidString)","profile_id":"\#(profileID.uuidString)","status":"authentication_required","expires_at":"2026-08-22T12:05:00Z","launch_url":"https://browser.example/authentication/\#(authenticationID.uuidString)#capability=opaque"}"#
            case ("POST", "/v1/sessions"):
                statusCode = 201
                body = #"{"id":"00000000-0000-0000-0000-0000000000a3","status":"ACTIVE","agent_id":"general","agent_version":"1","title":null,"metadata":{"browser_profile_id":"\#(profileID.uuidString)"},"created_at":"2026-08-22T12:00:00Z","updated_at":"2026-08-22T12:00:00Z","active_run_id":null,"last_run_id":null}"#
            default:
                Issue.record("unexpected request: \(request.httpMethod ?? "") \(path)")
                statusCode = 500
                body = "{}"
            }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: statusCode,
                    httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            return (response, Data(body.utf8))
        }

        let client = try makeClient(token: "valid")
        let profile = try await client.createBrowserProfile(
            allowedOrigins: ["https://example.org"],
            idempotencyKey: "profile-create"
        )
        let ceremony = try await client.beginBrowserAuthentication(
            profileID: profile.id,
            loginURL: "https://example.org/login"
        )
        _ = try await client.createSession(browserProfileID: profile.id)

        #expect(ceremony.launchURL?.fragment == "capability=opaque")
        let captured = lock.withLock { requests }
        #expect(captured.count == 3)
        #expect(
            captured[0].value(forHTTPHeaderField: "Idempotency-Key") == "profile-create"
        )
        let profileJSON = try requestJSONObject(captured[0])
        #expect(profileJSON["allowed_origins"] as? [String] == ["https://example.org"])
        let ceremonyJSON = try requestJSONObject(captured[1])
        #expect(ceremonyJSON["login_url"] as? String == "https://example.org/login")
        let sessionJSON = try requestJSONObject(captured[2])
        #expect(sessionJSON["browser_profile_id"] as? String == profileID.uuidString)
        #expect(sessionJSON["username"] == nil)
        #expect(sessionJSON["password"] == nil)
    }

    /// ADR-0128: begin recovery and the remote reconcile read a profile's
    /// ceremonies; a device begin names its mode on the wire.
    @Test
    func listsBrowserAuthenticationsForAProfile() async throws {
        defer { StubURLProtocol.handler = nil }
        let profileID = try #require(UUID(uuidString: "00000000-0000-0000-0000-0000000000a1"))
        let openID = try #require(UUID(uuidString: "00000000-0000-0000-0000-0000000000a4"))
        let cancelledID = try #require(UUID(uuidString: "00000000-0000-0000-0000-0000000000a5"))
        let lock = NSLock()
        var requests: [URLRequest] = []
        StubURLProtocol.handler = { request in
            lock.withLock { requests.append(request) }
            let body: String
            let statusCode: Int
            switch (request.httpMethod, request.url?.path) {
            case ("GET", "/v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies"):
                statusCode = 200
                body = #"[{"id":"\#(openID.uuidString)","profile_id":"\#(profileID.uuidString)","status":"authentication_required","expires_at":"2026-09-25T12:05:00Z","launch_url":null},{"id":"\#(cancelledID.uuidString)","profile_id":"\#(profileID.uuidString)","status":"cancelled","expires_at":"2026-09-25T12:00:00Z"}]"#
            case ("POST", "/v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies"):
                statusCode = 201
                body = #"{"id":"\#(openID.uuidString)","profile_id":"\#(profileID.uuidString)","status":"authentication_required","expires_at":"2026-09-25T12:05:00Z","launch_url":"https://browser.example/authentication/\#(openID.uuidString)/handoff#capability=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"}"#
            default:
                Issue.record("unexpected request: \(request.httpMethod ?? "") \(request.url?.path ?? "")")
                statusCode = 500
                body = "{}"
            }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!, statusCode: statusCode, httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            return (response, Data(body.utf8))
        }

        let client = try makeClient(token: "valid")
        let ceremonies = try await client.listBrowserAuthentications(profileID: profileID)
        let begun = try await client.beginBrowserAuthentication(
            profileID: profileID, loginURL: "https://www.example.org/", mode: .device
        )

        #expect(ceremonies.map(\.id) == [openID, cancelledID])
        #expect(ceremonies.map(\.status) == [.authenticationRequired, .cancelled])
        #expect(ceremonies.allSatisfy { $0.launchURL == nil })
        #expect(begun.launchURL?.path.hasSuffix("/handoff") == true)
        let captured = lock.withLock { requests }
        #expect(captured.count == 2)
        #expect(captured.first?.httpMethod == "GET")
        #expect(captured.first?.httpBody == nil)
        let beginJSON = try requestJSONObject(try #require(captured.last))
        #expect(beginJSON["mode"] as? String == "device")
        #expect(beginJSON["login_url"] as? String == "https://www.example.org/")
    }

    // MARK: - ADR-0129 task grants (0129-design section 15)

    private static let grantID = UUID(uuidString: "ecb511f1-2976-5326-9f73-9748dc26211f")!
    private static let taskApprovalID = UUID(uuidString: "6a1c3f0e-2b4d-4c8e-9f10-0000000000a1")!
    private static let taskSessionID = UUID(uuidString: "6a1c3f0e-2b4d-4c8e-9f10-000000000001")!

    private func contractJSON(_ list: String, _ name: String, key: String) throws -> String {
        String(
            decoding: try JSONSerialization.data(
                withJSONObject: try WireModelsTests.contractExample(list, name, key: key)
            ),
            as: UTF8.self
        )
    }

    private func stubRecording(
        _ recorder: WebsiteLoginRequestRecorder,
        answer: @escaping @Sendable (URLRequest) throws -> (Int, String)
    ) {
        StubURLProtocol.handler = { request in
            recorder.record(request)
            let (status, body) = try answer(request)
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!, statusCode: status, httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            return (response, Data(body.utf8))
        }
    }

    @Test
    func resolveBodiesMatchTheTaskGrantContract() async throws {
        defer { StubURLProtocol.handler = nil }
        let recorder = WebsiteLoginRequestRecorder()
        let resolved = try contractJSON("approval_views", "resolved_for_task", key: "approval")
        stubRecording(recorder) { _ in (200, resolved) }
        let client = try makeClient(token: "valid")
        let path = "/v1/approvals/\(Self.taskApprovalID.uuidString)/resolve"

        let approval = try await client.resolveApproval(
            Self.taskApprovalID, decision: .approveForTask,
            taskGrant: TaskGrantEcho(origin: "https://www.duolingo.com", pathPrefix: "/lesson")
        )
        _ = try await client.resolveApproval(Self.taskApprovalID, decision: .approveOnce)
        _ = try await client.resolveApproval(
            Self.taskApprovalID, decision: .deny, reason: "Do not perform this action."
        )

        #expect(approval.taskGrantID == Self.grantID)
        let bodies = recorder.matching(method: "POST", path: path).compactMap { entry in
            entry.body.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
        }
        #expect(bodies.count == 3)
        let forTask = try WireModelsTests.contractExample("resolve_bodies", "approve_for_task", key: "body")
        #expect(bodies.first?["decision"] as? String == forTask["decision"] as? String)
        #expect(
            (bodies.first?["task_grant"] as? [String: String])
                == (forTask["task_grant"] as? [String: String])
        )
        #expect(bodies.first?["reason"] == nil || bodies.first?["reason"] is NSNull)
        let once = try WireModelsTests.contractExample("resolve_bodies", "approve_once", key: "body")
        #expect(NSDictionary(dictionary: bodies[1]) == NSDictionary(dictionary: once))
        let deny = try WireModelsTests.contractExample("resolve_bodies", "deny", key: "body")
        #expect(NSDictionary(dictionary: bodies[2]) == NSDictionary(dictionary: deny))
    }

    @Test
    func taskGrantRoutesUseTheContractPathsAndQueries() async throws {
        defer { StubURLProtocol.handler = nil }
        let recorder = WebsiteLoginRequestRecorder()
        let pageObject = try #require(try WireModelsTests.contract()["task_grant_page"])
        let page = String(
            decoding: try JSONSerialization.data(withJSONObject: pageObject), as: UTF8.self
        )
        let active = try contractJSON("task_grant_views", "active", key: "view")
        let revoked = try contractJSON("task_grant_views", "revoked", key: "view")
        stubRecording(recorder) { request in
            switch (request.httpMethod, request.url?.path) {
            case ("GET", "/v1/browser-task-grants"): return (200, page)
            case ("GET", "/v1/browser-task-grants/\(Self.grantID.uuidString)"): return (200, active)
            case ("POST", "/v1/browser-task-grants/\(Self.grantID.uuidString)/revoke"): return (200, revoked)
            default: return (500, "{}")
            }
        }
        let client = try makeClient(token: "valid")

        let listed = try await client.listBrowserTaskGrants(
            sessionID: Self.taskSessionID, status: .active, limit: 999, cursor: "next page"
        )
        let all = try await client.listBrowserTaskGrants(status: .all, limit: 0)
        let read = try await client.getBrowserTaskGrant(Self.grantID)
        let ended = try await client.revokeBrowserTaskGrant(Self.grantID)

        #expect(listed.items.map(\.id) == [Self.grantID])
        #expect(listed.nextCursor == "opaque-cursor")
        #expect(all.items.count == 1)
        #expect(read.status == .active)
        #expect(ended.status == .revoked)
        let lists = recorder.matching(method: "GET", path: "/v1/browser-task-grants")
        #expect(lists.count == 2)
        let firstList = try #require(lists.first)
        let lastList = try #require(lists.last)
        let first = try #require(URLComponents(string: firstList.url)?.queryItems)
        #expect(Set(first) == [
            URLQueryItem(name: "session_id", value: Self.taskSessionID.uuidString),
            URLQueryItem(name: "status", value: "active"),
            URLQueryItem(name: "limit", value: "200"),
            URLQueryItem(name: "cursor", value: "next page"),
        ])
        let second = try #require(URLComponents(string: lastList.url)?.queryItems)
        #expect(Set(second) == [
            URLQueryItem(name: "status", value: "all"),
            URLQueryItem(name: "limit", value: "1"),
        ])
        #expect(recorder.matching(method: "POST", path: "/v1/browser-task-grants/\(Self.grantID.uuidString)/revoke").count == 1)
    }

    @Test
    func resolveAndRevokeRetryOnceAfterAServerError() async throws {
        defer { StubURLProtocol.handler = nil }
        let recorder = WebsiteLoginRequestRecorder()
        stubRecording(recorder) { _ in
            (503, #"{"error":{"code":"internal_error","message":"unavailable","details":{},"request_id":"r"}}"#)
        }
        let client = try makeClient(token: "valid")

        await #expect(throws: HTTPTransportError.self) {
            _ = try await client.resolveApproval(
                Self.taskApprovalID, decision: .approveForTask,
                taskGrant: TaskGrantEcho(origin: "https://www.duolingo.com", pathPrefix: "/lesson")
            )
        }
        await #expect(throws: HTTPTransportError.self) {
            _ = try await client.revokeBrowserTaskGrant(Self.grantID)
        }

        #expect(recorder.matching(method: "POST", path: "/v1/approvals/\(Self.taskApprovalID.uuidString)/resolve").count == 2)
        #expect(recorder.matching(method: "POST", path: "/v1/browser-task-grants/\(Self.grantID.uuidString)/revoke").count == 2)
    }

    @Test
    func taskGrantListDegradesWhenTheServerHasThemTurnedOff() async throws {
        defer { StubURLProtocol.handler = nil }
        let client = try makeClient(token: "valid")
        stubStatus(
            404,
            body: #"{"error":{"code":"not_found","message":"The requested resource was not found.","details":{},"request_id":"r"}}"#
        )

        await #expect(throws: VeetbotAPIClientError.taskGrantsUnavailable) {
            _ = try await client.listBrowserTaskGrants(sessionID: Self.taskSessionID)
        }
    }

    @Test
    func testKeychainStoreUsesLocalDataProtectionKeychain() {
        let query = KeychainTokenStore.makeBaseQuery(
            service: "com.veetbot.test",
            account: "test"
        )

        #expect(query[kSecUseDataProtectionKeychain as String] as? Bool == true)
        #expect(query[kSecAttrSynchronizable as String] as? Bool == false)
    }

    @Test
    func testMissingKeychainEntitlementExplainsSigningFix() {
        let error = KeychainTokenStoreError.operationFailed(errSecMissingEntitlement)

        #expect(error.errorDescription?.contains("Signing & Capabilities") == true)
        #expect(error.errorDescription?.contains("choose your team") == true)
    }

    @Test
    func testSubmitAddsSecurityHeadersAndReusesIdempotencyKeyOnRetry() async throws {
        defer { StubURLProtocol.handler = nil }
        let lock = NSLock()
        var requests: [URLRequest] = []
        StubURLProtocol.handler = { request in
            let count = lock.withLock {
                requests.append(request)
                return requests.count
            }
            if count == 1 { throw URLError(.networkConnectionLost) }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: 202,
                    httpVersion: "HTTP/1.1",
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            return (
                response,
                Data(#"{"run_id":"00000000-0000-0000-0000-000000000002","status":"QUEUED"}"#.utf8)
            )
        }

        let client = try makeClient(token: "secret")
        let sessionID = try #require(UUID(uuidString: "00000000-0000-0000-0000-000000000001"))
        let result = try await client.submitMessage(
            sessionID: sessionID,
            content: [.text("hello")],
            idempotencyKey: "stable-key"
        )
        #expect(result.status == .queued)

        let captured = lock.withLock { requests }
        #expect(captured.count == 2)
        #expect(
            captured.map { $0.value(forHTTPHeaderField: "Idempotency-Key") } == [
                "stable-key", "stable-key",
            ])
        #expect(
            captured.allSatisfy {
                $0.value(forHTTPHeaderField: "Authorization") == "Bearer secret"
            })
        #expect(
            captured.allSatisfy {
                $0.value(forHTTPHeaderField: "Content-Type") == "application/json"
            })
        let requestIDs = captured.compactMap {
            $0.value(forHTTPHeaderField: "X-Request-Id")
        }
        #expect(requestIDs.count == captured.count)
        #expect(
            requestIDs.allSatisfy {
                !$0.isEmpty && UUID(uuidString: $0) != nil
            })
        #expect(Set(requestIDs).count == 1)
    }

    @Test
    func test401TransitionsToReauthenticationWithTypedError() async throws {
        defer { StubURLProtocol.handler = nil }
        StubURLProtocol.handler = { request in
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: 401,
                    httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            return (
                response,
                Data(
                    #"{"error":{"code":"authentication_error","message":"expired","details":{},"request_id":"req-401"}}"#
                        .utf8)
            )
        }
        let client = try makeClient(token: "expired")
        do {
            _ = try await client.getSession(UUID())
            Issue.record("expected authentication failure")
        } catch let HTTPTransportError.reauthenticationRequired(error) {
            #expect(error.code == .authenticationError)
            #expect(error.requestID == "req-401")
        } catch {
            Issue.record("unexpected error: \(error)")
        }
        #expect(await client.transport.authorizationState() == .requiresReauthentication)
    }

    @Test
    func testMissingBearerTokenFailsBeforeAnyNetworkRequest() async throws {
        defer { StubURLProtocol.handler = nil }
        let lock = NSLock()
        var requestCount = 0
        StubURLProtocol.handler = { request in
            lock.withLock { requestCount += 1 }
            throw URLError(.badServerResponse)
        }
        let client = try makeClient(token: " \n ")

        do {
            _ = try await client.getSession(UUID())
            Issue.record("expected a missing-token failure")
        } catch HTTPTransportError.missingToken {
            // Expected: authentication fails closed before URLSession receives a request.
        } catch {
            Issue.record("unexpected error: \(error)")
        }

        #expect(lock.withLock { requestCount } == 0)
        #expect(await client.transport.authorizationState() == .requiresReauthentication)
    }

    /// A zero-delay proxy restart must not bypass the image request's one-attempt policy.
    @Test(arguments: [502, 503, 504], ["0", "Wed, 01 Jan 2020 00:00:00 GMT"])
    func testEmailImageDoesNotRetryZeroDelayProxyFailure(status: Int, retryAfter: String) async throws {
        defer { StubURLProtocol.handler = nil }
        let lock = NSLock()
        var count = 0
        StubURLProtocol.handler = { request in
            let attempt = lock.withLock { count += 1; return count }
            let response = try #require(HTTPURLResponse(
                url: request.url!, statusCode: attempt == 1 ? status : 200,
                httpVersion: "HTTP/1.1", headerFields: ["Retry-After": retryAfter]
            ))
            return (response, Data("Proxy restarting".utf8))
        }
        let client = try makeClient(token: "valid")
        do {
            _ = try await client.emailImage(threadID: UUID(), messageID: "image", index: 0)
            Issue.record("Image request automatically retried a proxy failure")
        } catch {
            #expect(lock.withLock { count } == 1)
        }
        #expect(lock.withLock { count } == 1)
    }

    /// An opted-in restart window must also stop when the proxy supplies no positive backoff.
    @Test(arguments: [502, 503, 504], ["0", "Wed, 01 Jan 2020 00:00:00 GMT"])
    func testRestartWindowDoesNotLoopOnZeroDelay(status: Int, retryAfter: String) async throws {
        defer { StubURLProtocol.handler = nil }
        let lock = NSLock()
        var count = 0
        StubURLProtocol.handler = { request in
            let attempt = lock.withLock { count += 1; return count }
            let response = try #require(HTTPURLResponse(
                url: request.url!, statusCode: attempt == 1 ? status : 200,
                httpVersion: "HTTP/1.1", headerFields: ["Retry-After": retryAfter]
            ))
            return (response, Data("Proxy restarting".utf8))
        }
        let client = try makeClient(token: "valid")
        do {
            _ = try await client.transport.sendData(TransportRequest(
                method: .get, path: "/v1/sessions", retryAttempts: 1, restartWindow: 60
            ))
            Issue.record("Restart window retried without consuming any backoff budget")
        } catch {
            #expect(lock.withLock { count } == 1)
        }
        #expect(lock.withLock { count } == 1)
    }

    @Test
    func testRetryableHTTPStatusUsesStableIdempotencyKey() async throws {
        defer { StubURLProtocol.handler = nil }
        let lock = NSLock()
        var requests: [URLRequest] = []
        StubURLProtocol.handler = { request in
            let count = lock.withLock {
                requests.append(request)
                return requests.count
            }
            let status = count == 1 ? 429 : 202
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: status,
                    httpVersion: "HTTP/1.1",
                    headerFields: count == 1
                        ? ["Retry-After": "0", "Content-Type": "application/json"]
                        : ["Content-Type": "application/json"]
                )
            )
            let data =
                count == 1
                ? Data(#"{"error":{"code":"rate_limited","message":"slow down"}}"#.utf8)
                : Data(#"{"run_id":"00000000-0000-0000-0000-000000000002","status":"QUEUED"}"#.utf8)
            return (response, data)
        }
        let client = try makeClient(token: "valid")
        _ = try await client.submitMessage(
            sessionID: UUID(),
            content: [.text("hello")],
            idempotencyKey: "retry-key"
        )

        let captured = lock.withLock { requests }
        #expect(captured.count == 2)
        #expect(
            captured.allSatisfy {
                $0.value(forHTTPHeaderField: "Idempotency-Key") == "retry-key"
            })
        #expect(await client.transport.authorizationState() == .authenticated)
    }

    /// A deploy restart outlasts the ordinary retries: the proxy's own 502 page
    /// keeps a submission retrying under its key until the API answers.
    @Test
    func testSubmitWaitsOutAServerRestartUnderOneIdempotencyKey() async throws {
        defer { StubURLProtocol.handler = nil }
        let lock = NSLock()
        var requests: [URLRequest] = []
        StubURLProtocol.handler = { request in
            let count = lock.withLock {
                requests.append(request)
                return requests.count
            }
            if count <= 8 { return try Self.proxyBadGateway(for: request) }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: 202,
                    httpVersion: "HTTP/1.1",
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            return (
                response,
                Data(#"{"run_id":"00000000-0000-0000-0000-000000000002","status":"QUEUED"}"#.utf8)
            )
        }
        let sleeper = RecordingSleeper()
        let client = try makeClient(token: "valid", sleep: sleeper.sleep)

        let result = try await client.submitMessage(
            sessionID: UUID(),
            content: [.text("and their growth rate?")],
            idempotencyKey: "follow-up-key"
        )

        #expect(result.status == .queued)
        let captured = lock.withLock { requests }
        #expect(captured.count == 9)
        #expect(
            captured.allSatisfy {
                $0.value(forHTTPHeaderField: "Idempotency-Key") == "follow-up-key"
            })
        #expect(sleeper.total <= TransportRequest.serverRestartWindow)
    }

    /// The wait is bounded: a server that never comes back is reported once the
    /// window's backoff is spent, with the proxy's status.
    @Test
    func testServerRestartWaitEndsWhenItsWindowIsSpent() async throws {
        defer { StubURLProtocol.handler = nil }
        let lock = NSLock()
        var requestCount = 0
        StubURLProtocol.handler = { request in
            lock.withLock { requestCount += 1 }
            return try Self.proxyBadGateway(for: request)
        }
        let sleeper = RecordingSleeper()
        let client = try makeClient(token: "valid", sleep: sleeper.sleep)

        do {
            _ = try await client.submitMessage(sessionID: UUID(), content: [.text("hello")])
            Issue.record("expected the restart wait to end")
        } catch let HTTPTransportError.api(error) {
            #expect(error.statusCode == 502)
        }

        #expect(lock.withLock { requestCount } > 3)
        #expect(sleeper.total <= TransportRequest.serverRestartWindow)
        #expect(sleeper.total > TransportRequest.serverRestartWindow - 2)
    }

    /// Only the proxy's answer means the API is restarting. The API's own 502
    /// and 503 errors keep the ordinary retry bound, and a read with no
    /// restart window keeps its single attempt.
    @Test(arguments: [
        (502, #"{"error":{"code":"mcp_server_unavailable","message":"unreachable","details":{},"request_id":"r"}}"#),
        (503, #"{"error":{"code":"service_unavailable","message":"unavailable","details":{},"request_id":"r"}}"#),
    ])
    func testApplicationErrorsAreNotWaitedOutAsARestart(status: Int, body: String) async throws {
        defer { StubURLProtocol.handler = nil }
        let lock = NSLock()
        var requests: [URLRequest] = []
        StubURLProtocol.handler = { request in
            lock.withLock { requests.append(request) }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: status,
                    httpVersion: "HTTP/1.1",
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            return (response, Data(body.utf8))
        }
        let client = try makeClient(token: "valid", sleep: RecordingSleeper().sleep)

        await #expect(throws: HTTPTransportError.self) {
            _ = try await client.submitMessage(sessionID: UUID(), content: [.text("hello")])
        }
        await #expect(throws: HTTPTransportError.self) {
            _ = try await client.getSession(UUID(), restartWindow: TransportRequest.serverRestartWindow)
        }

        #expect(lock.withLock { requests.map(\.httpMethod) } == ["POST", "POST", "POST", "GET"])
    }

    /// The session read a follow-up makes before it submits waits out a
    /// restart only when its caller asks; other reads fail fast as before.
    @Test
    func testSessionReadWaitsOutARestartOnlyWithARestartWindow() async throws {
        defer { StubURLProtocol.handler = nil }
        let sessionID = UUID()
        let lock = NSLock()
        var proxyAnswersLeft = 0
        StubURLProtocol.handler = { request in
            let restarting = lock.withLock {
                guard proxyAnswersLeft > 0 else { return false }
                proxyAnswersLeft -= 1
                return true
            }
            if restarting { return try Self.proxyBadGateway(for: request) }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: 200,
                    httpVersion: "HTTP/1.1",
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            let body = #"{"id":"\#(sessionID.uuidString)","status":"ACTIVE","agent_id":"general","agent_version":"1","title":null,"metadata":{},"created_at":"2026-10-27T16:55:00Z","updated_at":"2026-10-27T17:02:00Z","active_run_id":null,"last_run_id":null}"#
            return (response, Data(body.utf8))
        }
        let client = try makeClient(token: "valid", sleep: RecordingSleeper().sleep)

        lock.withLock { proxyAnswersLeft = 1 }
        do {
            _ = try await client.getSession(sessionID)
            Issue.record("expected a read without a restart window to fail fast")
        } catch let HTTPTransportError.api(error) {
            #expect(error.statusCode == 502)
        }

        lock.withLock { proxyAnswersLeft = 5 }
        let session = try await client.getSession(
            sessionID, restartWindow: TransportRequest.serverRestartWindow)
        #expect(session.id == sessionID)
        #expect(lock.withLock { proxyAnswersLeft } == 0)
    }

    @Test
    func testBackgroundRefreshSurvivesProxyRestart() async throws {
        defer { StubURLProtocol.handler = nil }
        let lock = NSLock()
        var counts: [String: Int] = [:]
        StubURLProtocol.handler = { request in
            let path = request.url!.path
            let attempt = lock.withLock {
                counts[path, default: 0] += 1
                return counts[path]!
            }
            if attempt <= 4 { return try Self.proxyBadGateway(for: request) }
            let response = try #require(HTTPURLResponse(
                url: request.url!, statusCode: 200, httpVersion: "HTTP/1.1",
                headerFields: ["Content-Type": "application/json"]
            ))
            let body = path == "/v1/notifications/sync"
                ? #"{"obsolete_notification_ids":[]}"# : #"{"items":[]}"#
            return (response, Data(body.utf8))
        }
        let client = try makeClient(token: "valid", sleep: RecordingSleeper().sleep)
        _ = try await client.listSessions()
        _ = try await client.listPendingApprovals()
        _ = try await client.listBrowserTaskGrants()
        _ = try await client.syncNotifications(
            NotificationSyncRequest(deliveredNotificationIDs: [], seenRunIDs: [])
        )
        #expect(lock.withLock { counts.count } == 4)
    }

    private static func proxyBadGateway(for request: URLRequest) throws -> (HTTPURLResponse, Data) {
        let response = try #require(
            HTTPURLResponse(
                url: request.url!,
                statusCode: 502,
                httpVersion: "HTTP/1.1",
                headerFields: ["Content-Type": "text/html"]
            )
        )
        return (
            response,
            Data("<html><head><title>502 Bad Gateway</title></head><body><center><h1>502 Bad Gateway</h1></center></body></html>".utf8)
        )
    }

    /// Cancellation must remain separate from a missing bearer.
    @Test
    func testCancelledRequestPreservesAuthorization() async throws {
        let client = try makeClient(token: "")
        let request = Task {
            withUnsafeCurrentTask { $0?.cancel() }
            return try await client.transport.sendData(
                TransportRequest(method: .get, path: "/v1/email/accounts")
            )
        }
        await #expect(throws: CancellationError.self) { try await request.value }
        #expect(await client.transport.authorizationState() == .authenticated)
    }

    @Test
    func testSavedCredentialChangeStopsRetryAfterBackoff() async throws {
        defer { StubURLProtocol.handler = nil }
        let store = InMemoryTokenStore(token: "original")
        let sessionConfiguration = URLSessionConfiguration.ephemeral
        sessionConfiguration.protocolClasses = [StubURLProtocol.self]
        let lock = NSLock()
        var authorizations: [String?] = []
        StubURLProtocol.handler = { request in
            lock.withLock { authorizations.append(request.value(forHTTPHeaderField: "Authorization")) }
            let url = try #require(request.url)
            let response = try #require(HTTPURLResponse(
                url: url, statusCode: 503, httpVersion: nil, headerFields: nil
            ))
            return (response, Data())
        }
        let transport = HTTPTransport(
            configuration: try ConnectionConfiguration(baseURLString: "https://veetbot.test"),
            bearerToken: "original",
            session: URLSession(configuration: sessionConfiguration),
            credentialIsCurrent: { await store.readToken() == "original" },
            sleep: { _ in await store.saveToken("replacement") }
        )

        await #expect(throws: CancellationError.self) {
            try await transport.sendData(TransportRequest(method: .get, path: "/v1/sessions", retryAttempts: 2))
        }
        #expect(lock.withLock { authorizations } == ["Bearer original"])
    }

    /// URLSession cancellation remains control flow rather than a displayed network error.
    @Test
    func testURLSessionCancellationRemainsCancellationInsteadOfAConnectionFailure() async throws {
        defer { StubURLProtocol.handler = nil }
        StubURLProtocol.handler = { _ in throw URLError(.cancelled) }
        let client = try makeClient(token: "valid")
        do {
            _ = try await client.emailAccounts()
            Issue.record("Expected request cancellation")
        } catch is CancellationError {
            #expect(await client.transport.authorizationState() == .authenticated)
        } catch {
            Issue.record("Expected cancellation, not a visible connection failure: \(error)")
        }
    }

    @Test(arguments: [
        "Sun, 06 Nov 1994 08:49:37 GMT",
        "Sunday, 06-Nov-94 08:49:37 GMT",
        "Sun Nov  6 08:49:37 1994",
    ])
    func testRetryAfterAcceptsEveryHTTPDateFormat(value: String) throws {
        let response = try #require(
            HTTPURLResponse(
                url: URL(string: "https://veetbot.test")!,
                statusCode: 503,
                httpVersion: "HTTP/1.1",
                headerFields: ["Retry-After": value]
            )
        )
        let now = try #require(
            ISO8601DateFormatter().date(from: "1994-11-06T08:49:27Z")
        )

        #expect(
            HTTPTransport.retryDelayNanoseconds(
                response: response,
                attempt: 1,
                now: now
            ) == 10_000_000_000
        )
    }

    @Test
    func test403RemainsAuthorizationDenied() async throws {
        defer { StubURLProtocol.handler = nil }
        StubURLProtocol.handler = { request in
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!, statusCode: 403, httpVersion: nil, headerFields: nil)
            )
            return (
                response,
                Data(
                    #"{"error":{"code":"authorization_error","message":"missing scope","details":{},"request_id":"req-403"}}"#
                        .utf8)
            )
        }
        let client = try makeClient(token: "valid")
        do {
            _ = try await client.getRun(UUID())
            Issue.record("expected authorization failure")
        } catch let HTTPTransportError.authorizationDenied(error) {
            #expect(error.code == .authorizationError)
        } catch {
            Issue.record("unexpected error: \(error)")
        }
        #expect(await client.transport.authorizationState() == .authenticated)
    }

    @Test
    func testDeleteSessionUsesTheAuthoritativeDeleteRoute() async throws {
        defer { StubURLProtocol.handler = nil }
        let lock = NSLock()
        var captured: URLRequest?
        StubURLProtocol.handler = { request in
            lock.withLock { captured = request }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!, statusCode: 204, httpVersion: nil, headerFields: nil
                )
            )
            return (response, Data())
        }
        let client = try makeClient(token: "valid")
        let sessionID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-000000000001")
        )

        try await client.deleteSession(sessionID)

        let request = try #require(lock.withLock { captured })
        #expect(request.httpMethod == "DELETE")
        #expect(request.url?.path == "/v1/sessions/\(sessionID.uuidString)")
        #expect(request.value(forHTTPHeaderField: "Authorization") == "Bearer valid")
    }

    @Test
    func testHistoryRoutesExplainAnOutdatedServer() async throws {
        defer { StubURLProtocol.handler = nil }
        StubURLProtocol.handler = { request in
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!, statusCode: 400, httpVersion: nil, headerFields: nil
                )
            )
            return (
                response,
                Data(
                    #"{"error":{"code":"malformed_request","message":"The HTTP request is not supported.","details":{},"request_id":"old-server"}}"#
                        .utf8)
            )
        }
        let client = try makeClient(token: "valid")

        do {
            _ = try await client.listSessions()
            Issue.record("expected the session index to require a server upgrade")
        } catch let error as VeetbotAPIClientError {
            guard case .serverUpgradeRequired = error else {
                Issue.record("unexpected compatibility error: \(error)")
                return
            }
            #expect(error.errorDescription?.contains("Update the server") == true)
        } catch {
            Issue.record("unexpected error: \(error)")
        }

        do {
            try await client.deleteSession(UUID())
            Issue.record("expected deletion to require a server upgrade")
        } catch let error as VeetbotAPIClientError {
            guard case .serverUpgradeRequired = error else {
                Issue.record("unexpected compatibility error: \(error)")
                return
            }
        } catch {
            Issue.record("unexpected error: \(error)")
        }

        do {
            _ = try await client.listSessionMessages(sessionID: UUID())
            Issue.record("expected transcript history to require a server upgrade")
        } catch let error as VeetbotAPIClientError {
            guard case .serverUpgradeRequired = error else {
                Issue.record("unexpected compatibility error: \(error)")
                return
            }
        } catch {
            Issue.record("unexpected error: \(error)")
        }
    }

    @Test
    func testTypedClientImplementsEveryDocumentedRequestContract() async throws {
        defer { StubURLProtocol.handler = nil }
        let sessionID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-000000000001")
        )
        let runID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-000000000002")
        )
        let approvalID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-000000000003")
        )
        let artifactID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-000000000004")
        )
        let questionID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-000000000005")
        )
        let lock = NSLock()
        var requests: [URLRequest] = []
        let sessionBody = """
            {"id":"\(sessionID.uuidString)","status":"ACTIVE","agent_id":"research","agent_version":"7","title":null,"metadata":{"source":"mobile"},"created_at":"2026-08-14T00:00:00Z","updated_at":"2026-08-14T00:01:00Z","active_run_id":"\(runID.uuidString)","last_run_id":"\(runID.uuidString)"}
            """
        let runBody = """
            {"id":"\(runID.uuidString)","session_id":"\(sessionID.uuidString)","parent_run_id":null,"status":"RUNNING","step_count":1,"model_call_count":1,"tool_call_count":0,"usage":{"input_tokens":10,"output_tokens":2,"cost_usd":"0.01"},"limits":{"max_steps":40,"deadline_at":null,"max_cost_usd":"1.00"},"failure":null,"cancel_requested_at":null,"created_at":"2026-08-14T00:00:00Z","updated_at":"2026-08-14T00:01:00Z"}
            """
        let approvalBody = """
            {"id":"\(approvalID.uuidString)","run_id":"\(runID.uuidString)","session_id":"\(sessionID.uuidString)","status":"PENDING","tool_name":"shell.exec","action_summary":"Run command","arguments":{"command":"pwd"},"risk":"HIGH","policy_reason":"Side effect","expires_at":null,"created_at":"2026-08-14T00:00:00Z","resolved_at":null,"resolved_by":null,"decision":null}
            """
        let artifactBody = """
            {"id":"\(artifactID.uuidString)","session_id":"\(sessionID.uuidString)","run_id":"\(runID.uuidString)","name":"report.txt","media_type":"text/plain","sha256":"abc123","size_bytes":7,"metadata":{},"created_at":"2026-08-14T00:00:00Z"}
            """
        StubURLProtocol.handler = { request in
            lock.withLock { requests.append(request) }
            let path = try #require(request.url?.path)
            let method = try #require(request.httpMethod)
            let statusCode: Int
            let body: String
            let headers: [String: String]
            switch (method, path) {
            case ("POST", "/v1/sessions"):
                statusCode = 201
                body = sessionBody
                headers = ["Content-Type": "application/json"]
            case ("GET", "/v1/sessions/\(sessionID.uuidString)"):
                statusCode = 200
                body = sessionBody
                headers = ["Content-Type": "application/json"]
            case ("GET", "/v1/sessions"):
                statusCode = 200
                body = "{\"items\":[\(sessionBody)],\"next_cursor\":\"next-session\"}"
                headers = ["Content-Type": "application/json"]
            case ("GET", "/v1/sessions/\(sessionID.uuidString)/messages"):
                statusCode = 200
                body = "{\"items\":[{\"sequence\":2,\"role\":\"user\",\"content\":[{\"type\":\"text\",\"text\":\"hello\"}]}],\"next_cursor\":\"next-message\"}"
                headers = ["Content-Type": "application/json"]
            case ("POST", "/v1/sessions/\(sessionID.uuidString)/messages"):
                statusCode = 202
                body = "{\"run_id\":\"\(runID.uuidString)\",\"status\":\"QUEUED\"}"
                headers = ["Content-Type": "application/json"]
            case ("GET", "/v1/runs/\(runID.uuidString)"),
                ("POST", "/v1/runs/\(runID.uuidString)/cancel"):
                statusCode = 200
                body = runBody
                headers = ["Content-Type": "application/json"]
            case ("POST", "/v1/runs/\(runID.uuidString)/input"):
                statusCode = 202
                body = "{\"run_id\":\"\(runID.uuidString)\",\"status\":\"QUEUED\"}"
                headers = ["Content-Type": "application/json"]
            case ("GET", "/v1/approvals"):
                statusCode = 200
                body = "{\"items\":[\(approvalBody)],\"next_cursor\":\"next-approval\"}"
                headers = ["Content-Type": "application/json"]
            case ("GET", "/v1/approvals/\(approvalID.uuidString)"),
                ("POST", "/v1/approvals/\(approvalID.uuidString)/resolve"):
                statusCode = 200
                body = approvalBody
                headers = ["Content-Type": "application/json"]
            case ("GET", "/v1/artifacts/\(artifactID.uuidString)"):
                statusCode = 200
                body = artifactBody
                headers = ["Content-Type": "application/json"]
            case ("GET", "/v1/artifacts/\(artifactID.uuidString)/content"):
                statusCode = 200
                body = "payload"
                headers = ["Content-Type": "text/plain", "ETag": "abc123"]
            default:
                Issue.record("unexpected request: \(method) \(path)")
                statusCode = 500
                body = ""
                headers = [:]
            }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: statusCode,
                    httpVersion: nil,
                    headerFields: headers
                )
            )
            return (response, Data(body.utf8))
        }

        let client = try makeClient(token: "valid")
        #expect(
            try await client.createSession(
                agentID: "research", metadata: ["source": .string("mobile")]
            ).id == sessionID
        )
        #expect(try await client.getSession(sessionID).activeRunID == runID)
        #expect(try await client.listSessions(limit: 999, cursor: "session cursor").items.count == 1)
        #expect(
            try await client.listSessionMessages(
                sessionID: sessionID,
                limit: 999,
                cursor: "message cursor"
            ).items.first?.content == [.text("hello")]
        )
        #expect(
            try await client.submitMessage(
                sessionID: sessionID,
                content: [.text("hello")],
                idempotencyKey: "stable-key"
            ).runID == runID
        )
        #expect(try await client.getRun(runID).status == .running)
        #expect(
            try await client.deliverInput(
                runID: runID,
                content: [.text("EU")],
                questionID: questionID
            ).status == .queued
        )
        #expect(try await client.cancelRun(runID).id == runID)
        #expect(
            try await client.listPendingApprovals(
                runID: runID,
                sessionID: sessionID,
                limit: 0,
                cursor: "approval cursor"
            ).items.first?.id == approvalID
        )
        #expect(try await client.getApproval(approvalID).toolName == "shell.exec")
        #expect(
            try await client.resolveApproval(
                approvalID,
                decision: .deny,
                reason: "Not now"
            ).id == approvalID
        )
        #expect(try await client.getArtifact(artifactID).name == "report.txt")
        let content = try await client.getArtifactContent(artifactID, etag: "cached-tag")
        guard case .content(let data, let etag) = content else {
            Issue.record("expected artifact bytes")
            return
        }
        #expect(String(decoding: data, as: UTF8.self) == "payload")
        #expect(etag == "abc123")

        let captured = lock.withLock { requests }
        #expect(captured.count == 13)
        let create = try #require(
            captured.first {
                $0.httpMethod == "POST" && $0.url?.path == "/v1/sessions"
            }
        )
        let createJSON = try requestJSONObject(create)
        #expect(createJSON["agent_id"] as? String == "research")
        #expect((createJSON["metadata"] as? [String: String])?["source"] == "mobile")

        let sessionList = try #require(
            captured.first {
                $0.httpMethod == "GET" && $0.url?.path == "/v1/sessions"
            }
        )
        let sessionQuery = try #require(
            URLComponents(url: sessionList.url!, resolvingAgainstBaseURL: false)?.queryItems
        )
        #expect(sessionQuery.contains(URLQueryItem(name: "limit", value: "200")))
        #expect(sessionQuery.contains(URLQueryItem(name: "cursor", value: "session cursor")))
        #expect(!sessionQuery.contains { $0.name == "tenant_id" || $0.name == "principal_id" })

        let transcript = try #require(
            captured.first {
                $0.httpMethod == "GET" && $0.url?.path.hasSuffix("/messages") == true
            }
        )
        let transcriptQuery = try #require(
            URLComponents(url: transcript.url!, resolvingAgainstBaseURL: false)?.queryItems
        )
        #expect(transcriptQuery.contains(URLQueryItem(name: "limit", value: "200")))
        #expect(transcriptQuery.contains(URLQueryItem(name: "cursor", value: "message cursor")))

        let message = try #require(
            captured.first {
                $0.httpMethod == "POST" && $0.url?.path.hasSuffix("/messages") == true
            }
        )
        #expect(message.value(forHTTPHeaderField: "Idempotency-Key") == "stable-key")
        #expect(
            ((try requestJSONObject(message)["content"] as? [[String: String]])?.first)?["text"]
                == "hello"
        )

        let input = try #require(
            captured.first { $0.url?.path.hasSuffix("/input") == true }
        )
        let inputJSON = try requestJSONObject(input)
        #expect(inputJSON["question_id"] as? String == questionID.uuidString)
        #expect(input.value(forHTTPHeaderField: "Idempotency-Key") == nil)

        let approvals = try #require(
            captured.first { $0.url?.path == "/v1/approvals" }
        )
        let approvalQuery = try #require(
            URLComponents(url: approvals.url!, resolvingAgainstBaseURL: false)?.queryItems
        )
        #expect(approvalQuery.contains(URLQueryItem(name: "status", value: "pending")))
        #expect(approvalQuery.contains(URLQueryItem(name: "limit", value: "1")))
        #expect(approvalQuery.contains(URLQueryItem(name: "run_id", value: runID.uuidString)))
        #expect(
            approvalQuery.contains(URLQueryItem(name: "session_id", value: sessionID.uuidString))
        )
        #expect(approvalQuery.contains(URLQueryItem(name: "cursor", value: "approval cursor")))

        let resolve = try #require(
            captured.first { $0.url?.path.hasSuffix("/resolve") == true }
        )
        let resolveJSON = try requestJSONObject(resolve)
        #expect(resolveJSON["decision"] as? String == "deny")
        #expect(resolveJSON["reason"] as? String == "Not now")

        let artifactContent = try #require(
            captured.first { $0.url?.path.hasSuffix("/content") == true }
        )
        #expect(artifactContent.value(forHTTPHeaderField: "If-None-Match") == "cached-tag")
    }

    @Test
    func testArtifactConditionalRequestAcceptsNotModifiedWithoutDecoding() async throws {
        defer { StubURLProtocol.handler = nil }
        StubURLProtocol.handler = { request in
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!, statusCode: 304, httpVersion: nil, headerFields: nil
                )
            )
            return (response, Data())
        }
        let client = try makeClient(token: "valid")

        let result = try await client.getArtifactContent(UUID(), etag: "known")

        guard case .notModified = result else {
            Issue.record("expected a typed not-modified result")
            return
        }
    }

    @Test
    func testDeviceRegistrationListAndRevocationUseExactWireContract() async throws {
        defer { StubURLProtocol.handler = nil }
        let lock = NSLock()
        var requests: [URLRequest] = []
        let deviceID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-000000000777")
        )
        let deviceJSON = """
            {"id":"\(deviceID.uuidString)","client_device_id":"installation","name":"Owner's iPhone","kind":"mobile","platform":"ios","app_bundle_id":"com.veetbot.apple","push_provider":"apns","push_environment":"sandbox","push_token_fingerprint":"abcdef","push_token_updated_at":"2026-08-22T00:00:00Z","push_token_invalidated_at":null,"muted_kinds":[],"status":"active","revoked_at":null,"last_seen_at":"2026-08-22T00:00:00Z","created_at":"2026-08-22T00:00:00Z","updated_at":"2026-08-22T00:00:00Z"}
            """
        let revokedDeviceJSON = """
            {"id":"\(deviceID.uuidString)","client_device_id":"installation","name":"Owner's iPhone","kind":"mobile","platform":"ios","app_bundle_id":"com.veetbot.apple","push_provider":null,"push_environment":null,"push_token_fingerprint":null,"push_token_updated_at":"2026-08-22T00:00:00Z","push_token_invalidated_at":"2026-08-22T00:05:00Z","muted_kinds":[],"status":"revoked","revoked_at":"2026-08-22T00:05:00Z","last_seen_at":"2026-08-22T00:00:00Z","created_at":"2026-08-22T00:00:00Z","updated_at":"2026-08-22T00:05:00Z"}
            """
        StubURLProtocol.handler = { request in
            lock.withLock { requests.append(request) }
            let body: String
            if request.url?.path == "/v1/devices" && request.httpMethod == "GET" {
                body = "{\"items\":[\(deviceJSON)],\"next_cursor\":null}"
            } else if request.url?.path.hasSuffix("/revoke") == true {
                body = revokedDeviceJSON
            } else {
                body = deviceJSON
            }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: 200,
                    httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            return (response, Data(body.utf8))
        }
        let client = try makeClient(token: "valid")
        let registration = AppleDeviceRegistration(
            clientDeviceID: "installation",
            name: "Owner's iPhone",
            kind: .mobile,
            platform: "ios",
            appBundleID: "com.veetbot.apple",
            pushToken: "00abff",
            pushEnvironment: .sandbox,
            capabilities: ["device.sms.send"]
        )

        let registered = try await client.registerDevice(
            registration,
            idempotencyKey: "installation"
        )
        #expect(registered.id == deviceID)
        // deviceJSON has no "capabilities" key: an older server response still parses.
        #expect(registered.capabilities == [])
        #expect(try await client.listDevices(limit: 500, cursor: "next").items.count == 1)
        let revoked = try await client.revokeDevice(deviceID)
        #expect(revoked.status == .revoked)
        #expect(revoked.revokedAt != nil)

        let captured = lock.withLock { requests }
        #expect(captured.map(\.httpMethod) == ["POST", "GET", "POST"])
        #expect(captured[0].url?.path == "/v1/devices")
        #expect(captured[0].value(forHTTPHeaderField: "Idempotency-Key") == "installation")
        let registrationJSON = try requestJSONObject(captured[0])
        #expect(registrationJSON["client_device_id"] as? String == "installation")
        #expect(registrationJSON["push_token"] as? String == "00abff")
        #expect(registrationJSON["capabilities"] as? [String] == ["device.sms.send"])
        #expect(captured[1].url?.query?.contains("limit=200") == true)
        #expect(captured[1].url?.query?.contains("cursor=next") == true)
        #expect(captured[2].url?.path == "/v1/devices/\(deviceID.uuidString)/revoke")
    }

    @Test
    func testDeviceChannelRoutesUseExactWireContract() async throws {
        defer { StubURLProtocol.handler = nil }
        let deviceID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-000000000801")
        )
        let invocationID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-000000000802")
        )
        let sessionID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-000000000803")
        )
        let runID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-000000000804")
        )
        let lock = NSLock()
        var requests: [URLRequest] = []
        StubURLProtocol.handler = { request in
            lock.withLock { requests.append(request) }
            let path = request.url?.path ?? ""
            let body: String
            let statusCode: Int
            switch (request.httpMethod, path) {
            case ("GET", "/v1/devices/\(deviceID.uuidString)/invocations"):
                statusCode = 200
                body = """
                    {"invocations":[{"id":"\(invocationID.uuidString)","tool_name":"send_sms","arguments":{"to":"+15551234567"},"created_at":"2026-08-31T00:00:00Z","expires_at":"2026-08-31T00:05:00Z"}]}
                    """
            case (
                "POST",
                "/v1/devices/\(deviceID.uuidString)/invocations/\(invocationID.uuidString)/result"
            ):
                statusCode = 200
                body = """
                    {"id":"\(invocationID.uuidString)","status":"sent","resolved_at":"2026-08-31T00:01:00Z"}
                    """
            case ("POST", "/v1/devices/\(deviceID.uuidString)/messages"):
                statusCode = 202
                body = """
                    {"duplicate":false,"session_id":"\(sessionID.uuidString)","run_id":"\(runID.uuidString)"}
                    """
            default:
                Issue.record("unexpected request: \(request.httpMethod ?? "") \(path)")
                statusCode = 500
                body = "{}"
            }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: statusCode,
                    httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            return (response, Data(body.utf8))
        }
        let client = try makeClient(token: "valid")

        let pending = try await client.pendingInvocations(deviceID: deviceID)
        #expect(pending.invocations.count == 1)
        #expect(pending.invocations[0].id == invocationID)
        #expect(pending.invocations[0].toolName == "send_sms")
        #expect(pending.invocations[0].arguments["to"]?.stringValue == "+15551234567")

        let resultView = try await client.postInvocationResult(
            deviceID: deviceID,
            invocationID: invocationID,
            result: .sent
        )
        #expect(resultView.id == invocationID)
        #expect(resultView.status == "sent")
        #expect(resultView.resolvedAt != nil)

        let receivedAt = Date(timeIntervalSince1970: 1_798_675_200)
        let ingestResult = try await client.postDeviceMessage(
            deviceID: deviceID,
            channel: "sms",
            sender: "+15550001111",
            body: "hello",
            receivedAt: receivedAt
        )
        #expect(ingestResult.duplicate == false)
        #expect(ingestResult.sessionID == sessionID)
        #expect(ingestResult.runID == runID)

        let captured = lock.withLock { requests }
        #expect(captured.map(\.httpMethod) == ["GET", "POST", "POST"])
        #expect(captured[0].url?.path == "/v1/devices/\(deviceID.uuidString)/invocations")
        #expect(
            captured[1].url?.path
                == "/v1/devices/\(deviceID.uuidString)/invocations/\(invocationID.uuidString)/result"
        )
        // The result body encodes exactly the one wire field the server accepts.
        let resultJSON = try requestJSONObject(captured[1])
        #expect(resultJSON as? [String: String] == ["status": "sent"])

        #expect(captured[2].url?.path == "/v1/devices/\(deviceID.uuidString)/messages")
        let messageJSON = try requestJSONObject(captured[2])
        #expect(messageJSON["channel"] as? String == "sms")
        #expect(messageJSON["sender"] as? String == "+15550001111")
        #expect(messageJSON["body"] as? String == "hello")
        let receivedAtString = try #require(messageJSON["received_at"] as? String)
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        #expect(receivedAtString == formatter.string(from: receivedAt))
    }

    @Test
    func testInvocationResultConflictIsATerminalErrorCallersMustNotRetry() async throws {
        defer { StubURLProtocol.handler = nil }
        let deviceID = UUID()
        let invocationID = UUID()
        let lock = NSLock()
        var requestCount = 0
        StubURLProtocol.handler = { request in
            lock.withLock { requestCount += 1 }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!, statusCode: 409, httpVersion: nil, headerFields: nil
                )
            )
            return (
                response,
                Data(
                    #"{"error":{"code":"conflict","message":"Invocation already resolved.","details":{},"request_id":"req-409"}}"#
                        .utf8)
            )
        }
        let client = try makeClient(token: "valid")

        // Server contract: a 409 on the result post means the invocation row
        // is already terminally settled server-side. Callers must never
        // retry this route — that is why postInvocationResult takes no
        // retryAttempts, unlike the digest-idempotent ingest post.
        do {
            _ = try await client.postInvocationResult(
                deviceID: deviceID,
                invocationID: invocationID,
                result: .sent
            )
            Issue.record("expected a settled invocation to surface a conflict")
        } catch HTTPTransportError.api(let apiError) {
            #expect(apiError.code == .conflict)
            #expect(apiError.statusCode == 409)
        } catch {
            Issue.record("unexpected error: \(error)")
        }
        #expect(lock.withLock { requestCount } == 1)
    }

    @Test
    func testListMemoriesSendsTheCeilingAndEachRepeatableFilterExactlyOnce() async throws {
        defer { StubURLProtocol.handler = nil }
        let sessionID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-000000000201")
        )
        let lock = NSLock()
        var requests: [URLRequest] = []
        StubURLProtocol.handler = { request in
            lock.withLock { requests.append(request) }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: 200,
                    httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            return (response, Data(#"{"items":[],"next_cursor":null}"#.utf8))
        }
        let client = try makeClient(token: "valid")

        _ = try await client.listMemories(
            ceiling: memoryBrowsingCeiling,
            limit: 10,
            cursor: "memory cursor",
            statuses: [.active, .provisional],
            beliefTypes: [.fact],
            subject: "Alice",
            sessionID: sessionID,
            text: "dark mode"
        )

        let request = try #require(lock.withLock { requests.first })
        #expect(request.httpMethod == "GET")
        #expect(request.url?.path == "/v1/memories")
        let query = try #require(
            URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?.queryItems
        )
        #expect(query.contains(URLQueryItem(name: "ceiling", value: "restricted")))
        #expect(query.contains(URLQueryItem(name: "limit", value: "10")))
        #expect(query.contains(URLQueryItem(name: "cursor", value: "memory cursor")))
        #expect(
            query.filter { $0.name == "status" } == [
                URLQueryItem(name: "status", value: "active"),
                URLQueryItem(name: "status", value: "provisional"),
            ]
        )
        #expect(
            query.filter { $0.name == "belief_type" } == [
                URLQueryItem(name: "belief_type", value: "fact")
            ]
        )
        #expect(query.contains(URLQueryItem(name: "subject", value: "Alice")))
        #expect(query.contains(URLQueryItem(name: "session_id", value: sessionID.uuidString)))
        #expect(query.contains(URLQueryItem(name: "text", value: "dark mode")))
    }

    @Test
    func testGetMemorySendsTheDeclaredCeiling() async throws {
        defer { StubURLProtocol.handler = nil }
        let memoryID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-000000000202")
        )
        let sessionID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-000000000203")
        )
        let lock = NSLock()
        var requests: [URLRequest] = []
        let memoryJSON = """
            {"id":"\(memoryID.uuidString)","subject":"the user","statement":"The user prefers dark mode.","belief_type":"preference","claim_kind":"preference","derivation":"direct","longevity":"durable","status":"active","polarity":"assert","scope":"session","portability":"portable","authority":"user","sensitivity":"restricted","confidence":0.87,"corroboration_count":3,"flagged_for_review":false,"conflicts_with":[],"superseded_by":null,"source_session_id":"\(sessionID.uuidString)","source_event_ids":[10,11],"formation_run_id":"00000000-0000-0000-0000-000000000900","consolidation_policy_version":"formation@1","origin_scopes":["session"],"valid_from":"2026-08-01T00:00:00Z","valid_to":null,"expires_at":null,"last_evidence_at":"2026-08-15T00:00:00Z","last_used_at":null,"last_reinforced_at":"2026-08-15T00:00:00Z","created_at":"2026-07-01T00:00:00Z","updated_at":"2026-08-20T00:00:00Z"}
            """
        StubURLProtocol.handler = { request in
            lock.withLock { requests.append(request) }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: 200,
                    httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            return (response, Data(memoryJSON.utf8))
        }
        let client = try makeClient(token: "valid")

        let memory = try await client.getMemory(memoryID, ceiling: memoryBrowsingCeiling)

        #expect(memory.id == memoryID)
        let request = try #require(lock.withLock { requests.first })
        #expect(request.url?.path == "/v1/memories/\(memoryID.uuidString)")
        let query = try #require(
            URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?.queryItems
        )
        #expect(query == [URLQueryItem(name: "ceiling", value: "restricted")])
    }

    @Test
    func testMemoryListDegradesWhenTheServerDoesNotMountTheRouter() async throws {
        defer { StubURLProtocol.handler = nil }
        StubURLProtocol.handler = { request in
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!, statusCode: 404, httpVersion: nil, headerFields: nil
                )
            )
            return (
                response,
                Data(
                    #"{"error":{"code":"not_found","message":"Not found.","details":{},"request_id":"old-server"}}"#
                        .utf8)
            )
        }
        let client = try makeClient(token: "valid")

        do {
            _ = try await client.listMemories(ceiling: memoryBrowsingCeiling)
            Issue.record("expected the memory index to degrade rather than surface a not-found")
        } catch let error as VeetbotAPIClientError {
            guard case .memoryBrowsingUnavailable = error else {
                Issue.record("unexpected compatibility error: \(error)")
                return
            }
            #expect(error.errorDescription == "This server does not support memory browsing yet.")
        } catch {
            Issue.record("unexpected error: \(error)")
        }
    }

    @Test
    func testMemoryWritesCarryTheCeilingAndAnIdempotencyKey() async throws {
        defer { StubURLProtocol.handler = nil }
        let lock = NSLock()
        var requests: [URLRequest] = []
        let memoryID = UUID()
        StubURLProtocol.handler = { request in
            lock.withLock { requests.append(request) }
            let status = request.httpMethod == "DELETE" ? 204 : 200
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: status,
                    httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            let body = request.httpMethod == "DELETE" ? "" : """
                {"id":"\(memoryID.uuidString)","subject":"the user","statement":"The user prefers dark mode.","belief_type":"preference","claim_kind":"preference","derivation":"direct","longevity":"durable","status":"active","polarity":"assert","scope":"session","portability":"portable","authority":"user","sensitivity":"restricted","confidence":0.87,"corroboration_count":3,"flagged_for_review":false,"conflicts_with":[],"superseded_by":null,"source_session_id":"\(UUID().uuidString)","source_event_ids":[10],"formation_run_id":"00000000-0000-0000-0000-000000000900","consolidation_policy_version":"formation@1","origin_scopes":["session"],"valid_from":"2026-08-01T00:00:00Z","valid_to":null,"expires_at":null,"last_evidence_at":"2026-08-15T00:00:00Z","last_used_at":null,"last_reinforced_at":"2026-08-15T00:00:00Z","created_at":"2026-07-01T00:00:00Z","updated_at":"2026-08-20T00:00:00Z"}
                """
            return (response, Data(body.utf8))
        }
        let client = try makeClient(token: "valid")

        try await client.deleteMemory(memoryID, ceiling: memoryBrowsingCeiling, key: "delete-key")
        let reviewed = try await client.reviewMemory(
            memoryID, outcome: .notHere, ceiling: memoryBrowsingCeiling, key: "review-key"
        )
        #expect(reviewed.id == memoryID)

        let recorded = lock.withLock { requests }
        #expect(recorded.count == 2)
        let deletion = try #require(recorded.first)
        #expect(deletion.httpMethod == "DELETE")
        #expect(deletion.url?.path == "/v1/memories/\(memoryID.uuidString)")
        #expect(deletion.value(forHTTPHeaderField: "Idempotency-Key") == "delete-key")
        let deletionQuery = URLComponents(url: deletion.url!, resolvingAgainstBaseURL: false)?.queryItems ?? []
        #expect(deletionQuery.contains(URLQueryItem(name: "ceiling", value: "restricted")))
        let review = try #require(recorded.last)
        #expect(review.httpMethod == "POST")
        #expect(review.url?.path == "/v1/memories/\(memoryID.uuidString)/review")
        #expect(review.value(forHTTPHeaderField: "Idempotency-Key") == "review-key")
        #expect(review.value(forHTTPHeaderField: "Content-Type")?.hasPrefix("application/json") == true)
    }

    @Test
    func testMemoryListFlaggedFilterIsSentOnlyWhenAsked() async throws {
        defer { StubURLProtocol.handler = nil }
        let lock = NSLock()
        var requests: [URLRequest] = []
        StubURLProtocol.handler = { request in
            lock.withLock { requests.append(request) }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: 200,
                    httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            return (response, Data(#"{"items":[],"next_cursor":null}"#.utf8))
        }
        let client = try makeClient(token: "valid")

        _ = try await client.listMemories(ceiling: memoryBrowsingCeiling)
        _ = try await client.listMemories(ceiling: memoryBrowsingCeiling, flagged: true)

        let recorded = lock.withLock { requests }
        let first = URLComponents(url: recorded[0].url!, resolvingAgainstBaseURL: false)?.queryItems ?? []
        let second = URLComponents(url: recorded[1].url!, resolvingAgainstBaseURL: false)?.queryItems ?? []
        #expect(!first.contains(where: { $0.name == "flagged" }))
        #expect(second.contains(URLQueryItem(name: "flagged", value: "true")))
    }

    @Test
    func testALegacyServersAnswersToMemoryWritesDegradeToChangesUnavailable() async throws {
        // A server that predates ADR-0117 but mounts the read router answers a
        // DELETE on the GET-only path with a 400 "not supported" (Starlette's 405
        // is rewritten), and a POST to the absent review route with the generic
        // 404. Both mean the same thing to the client: no memory changes here.
        defer { StubURLProtocol.handler = nil }
        StubURLProtocol.handler = { request in
            let isDelete = request.httpMethod == "DELETE"
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!, statusCode: isDelete ? 400 : 404, httpVersion: nil, headerFields: nil
                )
            )
            let body = isDelete
                ? #"{"error":{"code":"malformed_request","message":"The HTTP request is not supported.","details":{},"request_id":"old-server"}}"#
                : #"{"error":{"code":"not_found","message":"The requested resource was not found.","details":{},"request_id":"old-server"}}"#
            return (response, Data(body.utf8))
        }
        let client = try makeClient(token: "valid")

        do {
            try await client.deleteMemory(UUID(), ceiling: memoryBrowsingCeiling)
            Issue.record("expected the delete to degrade rather than surface a method error")
        } catch let error as VeetbotAPIClientError {
            guard case .memoryChangesUnavailable = error else {
                Issue.record("unexpected compatibility error: \(error)")
                return
            }
            #expect(error.errorDescription == "This server does not support memory changes yet.")
        } catch {
            Issue.record("unexpected error: \(error)")
        }
        do {
            _ = try await client.reviewMemory(UUID(), outcome: .dismiss, ceiling: memoryBrowsingCeiling)
            Issue.record("expected the review to degrade rather than surface a route miss")
        } catch let error as VeetbotAPIClientError {
            guard case .memoryChangesUnavailable = error else {
                Issue.record("unexpected compatibility error: \(error)")
                return
            }
        } catch {
            Issue.record("unexpected error: \(error)")
        }
    }

    @Test
    func testAMissingBeliefOnReviewStaysAPlainNotFound() async throws {
        // The service's own not-found carries its own message, so a belief that
        // was deleted under the owner is not mistaken for a server without writes.
        defer { StubURLProtocol.handler = nil }
        StubURLProtocol.handler = { request in
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!, statusCode: 404, httpVersion: nil, headerFields: nil
                )
            )
            return (
                response,
                Data(
                    #"{"error":{"code":"not_found","message":"memory not found","details":{},"request_id":"req-2"}}"#
                        .utf8)
            )
        }
        let client = try makeClient(token: "valid")

        do {
            _ = try await client.reviewMemory(UUID(), outcome: .dismiss, ceiling: memoryBrowsingCeiling)
            Issue.record("expected a plain not-found")
        } catch HTTPTransportError.api(let apiError) {
            #expect(apiError.code == .notFound)
        } catch {
            Issue.record("unexpected error: \(error)")
        }
    }

    @Test
    func testMemoryDetailNotFoundStaysAPlainAPIError() async throws {
        defer { StubURLProtocol.handler = nil }
        StubURLProtocol.handler = { request in
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!, statusCode: 404, httpVersion: nil, headerFields: nil
                )
            )
            return (
                response,
                Data(
                    #"{"error":{"code":"not_found","message":"Belief not found.","details":{},"request_id":"req-1"}}"#
                        .utf8)
            )
        }
        let client = try makeClient(token: "valid")

        do {
            _ = try await client.getMemory(UUID(), ceiling: memoryBrowsingCeiling)
            Issue.record("expected a not-found belief to raise a plain API error")
        } catch HTTPTransportError.api(let apiError) {
            #expect(apiError.code == .notFound)
            #expect(apiError.statusCode == 404)
        } catch {
            Issue.record("unexpected error: \(error)")
        }
    }

    @Test
    func testListSchedulesUsesOnlyTheReadIndexAndBoundsItsPageSize() async throws {
        defer { StubURLProtocol.handler = nil }
        let lock = NSLock()
        var requests: [URLRequest] = []
        StubURLProtocol.handler = { request in
            lock.withLock { requests.append(request) }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: 200,
                    httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            return (response, Data(#"{"items":[],"next_cursor":null}"#.utf8))
        }
        let client = try makeClient(token: "valid")

        _ = try await client.listSchedules(
            limit: 500,
            cursor: "schedule cursor",
            states: [.completed, .cancelled]
        )

        let request = try #require(lock.withLock { requests.first })
        #expect(request.httpMethod == "GET")
        #expect(request.url?.path == "/v1/schedules")
        let query = try #require(
            URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?.queryItems
        )
        #expect(query.contains(URLQueryItem(name: "limit", value: "200")))
        #expect(query.contains(URLQueryItem(name: "cursor", value: "schedule cursor")))
        #expect(
            query.filter { $0.name == "state" }.map(\.value)
                == [ScheduleStateKind.completed.rawValue, ScheduleStateKind.cancelled.rawValue]
        )
    }

    @Test
    func testGetScheduleUsesTheExistingPointRead() async throws {
        defer { StubURLProtocol.handler = nil }
        let scheduleID = try #require(
            UUID(uuidString: "00000000-0000-0000-0000-000000000711")
        )
        let lock = NSLock()
        var requests: [URLRequest] = []
        StubURLProtocol.handler = { request in
            lock.withLock { requests.append(request) }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!,
                    statusCode: 200,
                    httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            return (response, Data(self.scheduleDetailJSON(id: scheduleID).utf8))
        }
        let client = try makeClient(token: "valid")

        let record = try await client.getSchedule(scheduleID)

        #expect(record.schedule.id == scheduleID)
        #expect(record.revision.instruction == "Review the full schedule instruction.")
        let request = try #require(lock.withLock { requests.first })
        #expect(request.httpMethod == "GET")
        #expect(request.url?.path == "/v1/schedules/\(scheduleID.uuidString)")
        #expect(request.url?.query == nil)
    }

    @Test
    func testScheduleListDegradesButPointReadPreservesNotFound() async throws {
        defer { StubURLProtocol.handler = nil }
        StubURLProtocol.handler = { request in
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!, statusCode: 404, httpVersion: nil, headerFields: nil
                )
            )
            return (
                response,
                Data(
                    #"{"error":{"code":"not_found","message":"Not found.","details":{},"request_id":"old-server"}}"#
                        .utf8)
            )
        }
        let client = try makeClient(token: "valid")

        do {
            _ = try await client.listSchedules()
            Issue.record("expected the schedule index to degrade on an older server")
        } catch let error as VeetbotAPIClientError {
            guard case .scheduleBrowsingUnavailable = error else {
                Issue.record("unexpected compatibility error: \(error)")
                return
            }
            #expect(error.errorDescription == "This server does not support schedule browsing yet.")
        }

        do {
            _ = try await client.getSchedule(UUID())
            Issue.record("expected a missing schedule to remain an ordinary not-found")
        } catch HTTPTransportError.api(let apiError) {
            #expect(apiError.code == .notFound)
            #expect(apiError.statusCode == 404)
        }
    }

    @Test
    func testBindingWebsiteAccessEchoesTheServerDefinitionWithOnlyTheBindingChanged() async throws {
        defer { StubURLProtocol.handler = nil }
        let scheduleID = try #require(UUID(uuidString: "00000000-0000-0000-0000-000000000713"))
        let profileID = try #require(UUID(uuidString: "00000000-0000-0000-0000-0000000007AA"))
        let lock = NSLock()
        var requests: [(method: String, path: String, body: [String: Any]?)] = []
        StubURLProtocol.handler = { request in
            let body = request.httpMethod == "PATCH" ? try self.requestJSONObject(request) : nil
            lock.withLock {
                requests.append((request.httpMethod ?? "", request.url?.path ?? "", body))
            }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!, statusCode: 200, httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            if request.httpMethod == "GET" {
                return (
                    response,
                    Data(
                        self.websiteScheduleJSON(
                            id: scheduleID, currentRevision: 3, scopes: #"["web.search"]"#,
                            profile: "null"
                        ).utf8)
                )
            }
            return (
                response,
                Data(
                    self.websiteScheduleJSON(
                        id: scheduleID, currentRevision: 4,
                        scopes: #"["web.search","browser.profile.read"]"#,
                        profile: #""00000000-0000-0000-0000-0000000007aa""#
                    ).utf8)
            )
        }
        let client = try makeClient(token: "valid")

        let record = try await client.setScheduleWebsiteAccess(
            scheduleID, browserProfileID: profileID
        )

        let sent = lock.withLock { requests }
        #expect(sent.map(\.method) == ["GET", "PATCH"])
        #expect(sent.allSatisfy { $0.path == "/v1/schedules/\(scheduleID.uuidString)" })
        let expected: [String: Any] = [
            "expected_revision": 3,
            "definition": [
                "title": "Morning X trends summary",
                "instruction": "Summarize my X home feed.",
                "agent_id": "00000000-0000-0000-0000-000000000714",
                "agent_version": "3",
                "policy_profile": "default",
                "requested_scopes": ["web.search", "browser.profile.read"],
                "browser_profile_id": "00000000-0000-0000-0000-0000000007aa",
                "limits": [
                    "max_steps": 12, "max_model_calls": 10, "max_tool_calls": 20,
                    "max_input_tokens": NSNull(), "max_output_tokens": NSNull(),
                    "max_cost": "5", "deadline_at": NSNull(),
                    "synthesis_reserve_steps": 1, "synthesis_reserve_model_calls": 1,
                    "synthesis_reserve_cost": "0.5",
                ],
                "run_timeout_seconds": 300,
                "cadence": [
                    "kind": "DAILY", "local_time": "07:00:00", "timezone": "America/Los_Angeles",
                ],
                "misfire_grace_seconds": 3600,
                "max_consecutive_failures": 2,
                "future_setting": ["mode": "keep"],
            ] as [String: Any],
        ]
        #expect((sent.last?.body ?? [:]) as NSDictionary == expected as NSDictionary)
        #expect(record.schedule.currentRevision == 4)
        #expect(record.revision.browserProfileID == profileID)
    }

    @Test
    func testUnbindingWebsiteAccessClearsTheProfileAndDropsTheReadScope() async throws {
        defer { StubURLProtocol.handler = nil }
        let scheduleID = try #require(UUID(uuidString: "00000000-0000-0000-0000-000000000715"))
        let lock = NSLock()
        var patches: [[String: Any]] = []
        StubURLProtocol.handler = { request in
            if request.httpMethod == "PATCH" {
                let body = try self.requestJSONObject(request)
                lock.withLock { patches.append(body) }
            }
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!, statusCode: 200, httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )
            )
            let bound = request.httpMethod == "GET"
            return (
                response,
                Data(
                    self.websiteScheduleJSON(
                        id: scheduleID, currentRevision: bound ? 5 : 6,
                        scopes: bound ? #"["browser.profile.read","web.search"]"# : #"["web.search"]"#,
                        profile: bound ? #""00000000-0000-0000-0000-0000000007aa""# : "null"
                    ).utf8)
            )
        }
        let client = try makeClient(token: "valid")

        let record = try await client.setScheduleWebsiteAccess(scheduleID, browserProfileID: nil)

        let definition = try #require(
            lock.withLock { patches.first }?["definition"] as? [String: Any]
        )
        #expect(definition["requested_scopes"] as? [String] == ["web.search"])
        #expect(definition["browser_profile_id"] is NSNull)
        #expect(lock.withLock { patches.first }?["expected_revision"] as? Int == 5)
        #expect(record.revision.browserProfileID == nil)
    }

    @Test
    func testAStaleRevisionIsReadAgainAndTheBindingRetriedOnce() async throws {
        defer { StubURLProtocol.handler = nil }
        let scheduleID = try #require(UUID(uuidString: "00000000-0000-0000-0000-000000000716"))
        let profileID = try #require(UUID(uuidString: "00000000-0000-0000-0000-0000000007AA"))
        let lock = NSLock()
        var calls: [String] = []
        var patches: [[String: Any]] = []
        StubURLProtocol.handler = { request in
            let method = request.httpMethod ?? ""
            let count = lock.withLock {
                calls.append(method)
                return calls.filter { $0 == method }.count
            }
            if method == "PATCH" {
                let body = try self.requestJSONObject(request)
                lock.withLock { patches.append(body) }
                if count == 1 {
                    return try self.jsonResponse(
                        request, statusCode: 409,
                        body: #"{"error":{"code":"conflict","message":"schedule revision changed","details":{"reason":"schedule.revision_conflict","current_revision":4},"request_id":"stale"}}"#
                    )
                }
                return try self.jsonResponse(
                    request, statusCode: 200,
                    body: self.websiteScheduleJSON(
                        id: scheduleID, currentRevision: 5,
                        scopes: #"["web.search","browser.profile.read"]"#,
                        profile: #""00000000-0000-0000-0000-0000000007aa""#,
                        title: "Renamed briefing"
                    )
                )
            }
            return try self.jsonResponse(
                request, statusCode: 200,
                body: self.websiteScheduleJSON(
                    id: scheduleID, currentRevision: count == 1 ? 3 : 4,
                    scopes: #"["web.search"]"#, profile: "null",
                    title: count == 1 ? "Morning X trends summary" : "Renamed briefing"
                )
            )
        }
        let client = try makeClient(token: "valid")

        let record = try await client.setScheduleWebsiteAccess(
            scheduleID, browserProfileID: profileID
        )

        #expect(lock.withLock { calls } == ["GET", "PATCH", "GET", "PATCH"])
        let retried = try #require(lock.withLock { patches.last })
        #expect(retried["expected_revision"] as? Int == 4)
        #expect((retried["definition"] as? [String: Any])?["title"] as? String == "Renamed briefing")
        #expect(record.schedule.currentRevision == 5)
    }

    @Test
    func testASecondStaleRevisionIsReportedWithoutAThirdWrite() async throws {
        defer { StubURLProtocol.handler = nil }
        let scheduleID = try #require(UUID(uuidString: "00000000-0000-0000-0000-000000000717"))
        let lock = NSLock()
        var calls: [String] = []
        StubURLProtocol.handler = { request in
            lock.withLock { calls.append(request.httpMethod ?? "") }
            if request.httpMethod == "PATCH" {
                return try self.jsonResponse(
                    request, statusCode: 409,
                    body: #"{"error":{"code":"conflict","message":"schedule revision changed","details":{"reason":"schedule.revision_conflict","current_revision":9},"request_id":"stale"}}"#
                )
            }
            return try self.jsonResponse(
                request, statusCode: 200,
                body: self.websiteScheduleJSON(
                    id: scheduleID, currentRevision: 3, scopes: "[]", profile: "null"
                )
            )
        }
        let client = try makeClient(token: "valid")

        do {
            _ = try await client.setScheduleWebsiteAccess(scheduleID, browserProfileID: UUID())
            Issue.record("expected the second conflict to be reported")
        } catch HTTPTransportError.api(let apiError) {
            #expect(apiError.statusCode == 409)
            #expect(apiError.details.reason == "schedule.revision_conflict")
        }
        #expect(lock.withLock { calls } == ["GET", "PATCH", "GET", "PATCH"])
    }

    @Test
    func testARejectedBindingIsReportedWithoutRetrying() async throws {
        defer { StubURLProtocol.handler = nil }
        let scheduleID = try #require(UUID(uuidString: "00000000-0000-0000-0000-000000000718"))
        let lock = NSLock()
        var calls: [String] = []
        StubURLProtocol.handler = { request in
            lock.withLock { calls.append(request.httpMethod ?? "") }
            if request.httpMethod == "PATCH" {
                return try self.jsonResponse(
                    request, statusCode: 422,
                    body: #"{"error":{"code":"schedule_validation_error","message":"browser profile is not ready","details":{"reason":"schedule.browser_profile_unavailable"},"request_id":"rejected"}}"#
                )
            }
            return try self.jsonResponse(
                request, statusCode: 200,
                body: self.websiteScheduleJSON(
                    id: scheduleID, currentRevision: 3, scopes: "[]", profile: "null"
                )
            )
        }
        let client = try makeClient(token: "valid")

        do {
            _ = try await client.setScheduleWebsiteAccess(scheduleID, browserProfileID: UUID())
            Issue.record("expected the rejected binding to be reported")
        } catch HTTPTransportError.api(let apiError) {
            #expect(apiError.statusCode == 422)
            #expect(apiError.details.reason == "schedule.browser_profile_unavailable")
        }
        #expect(lock.withLock { calls } == ["GET", "PATCH"])
    }

    @Test
    func testAScheduleAlreadyBoundToTheChosenSignInIsNotRewritten() async throws {
        defer { StubURLProtocol.handler = nil }
        let scheduleID = try #require(UUID(uuidString: "00000000-0000-0000-0000-000000000719"))
        let profileID = try #require(UUID(uuidString: "00000000-0000-0000-0000-0000000007AA"))
        let lock = NSLock()
        var calls: [String] = []
        StubURLProtocol.handler = { request in
            lock.withLock { calls.append(request.httpMethod ?? "") }
            return try self.jsonResponse(
                request, statusCode: 200,
                body: self.websiteScheduleJSON(
                    id: scheduleID, currentRevision: 7,
                    scopes: #"["browser.profile.read"]"#,
                    profile: #""00000000-0000-0000-0000-0000000007aa""#
                )
            )
        }
        let client = try makeClient(token: "valid")

        let record = try await client.setScheduleWebsiteAccess(
            scheduleID, browserProfileID: profileID
        )

        #expect(lock.withLock { calls } == ["GET"])
        #expect(record.schedule.currentRevision == 7)
        #expect(record.revision.browserProfileID == profileID)
    }

    private func jsonResponse(
        _ request: URLRequest,
        statusCode: Int,
        body: String
    ) throws -> (HTTPURLResponse, Data) {
        let response = try #require(
            HTTPURLResponse(
                url: request.url!, statusCode: statusCode, httpVersion: nil,
                headerFields: ["Content-Type": "application/json"]
            )
        )
        return (response, Data(body.utf8))
    }

    /// A point read whose revision also carries a definition field this client
    /// does not model, which an update must send back unchanged.
    private func websiteScheduleJSON(
        id: UUID,
        currentRevision: Int,
        scopes: String,
        profile: String,
        title: String = "Morning X trends summary"
    ) -> String {
        #"{"schedule":{"id":"\#(id.uuidString.lowercased())","tenant_id":"local","principal_id":"principal","state":"ACTIVE","pause_reason":null,"current_revision":\#(currentRevision),"next_fire_at":"2026-10-07T14:00:00Z","consecutive_failures":0,"created_at":"2026-10-01T00:00:00Z","updated_at":"2026-10-06T17:00:00Z"},"revision":{"schedule_id":"\#(id.uuidString.lowercased())","revision":\#(currentRevision),"title":"\#(title)","instruction":"Summarize my X home feed.","agent_id":"00000000-0000-0000-0000-000000000714","agent_version":"3","policy_profile":"default","requested_scopes":\#(scopes),"browser_profile_id":\#(profile),"limits":{"max_steps":12,"max_model_calls":10,"max_tool_calls":20,"max_input_tokens":null,"max_output_tokens":null,"max_cost":"5","deadline_at":null,"synthesis_reserve_steps":1,"synthesis_reserve_model_calls":1,"synthesis_reserve_cost":"0.5"},"run_timeout_seconds":300,"cadence":{"kind":"DAILY","local_time":"07:00:00","timezone":"America/Los_Angeles"},"timezone":"America/Los_Angeles","misfire_grace_seconds":3600,"max_consecutive_failures":2,"future_setting":{"mode":"keep"},"created_by_principal_id":"principal","created_at":"2026-10-06T17:00:00Z"},"replayed":false}"#
    }

    private func scheduleDetailJSON(id: UUID) -> String {
        #"{"schedule":{"id":"\#(id.uuidString)","tenant_id":"local","principal_id":"principal","state":"ACTIVE","pause_reason":null,"current_revision":1,"next_fire_at":"2026-08-30T16:00:00Z","consecutive_failures":0,"created_at":"2026-08-29T00:00:00Z","updated_at":"2026-08-29T00:00:00Z"},"revision":{"schedule_id":"\#(id.uuidString)","revision":1,"title":"Daily review","instruction":"Review the full schedule instruction.","agent_id":"00000000-0000-0000-0000-000000000712","agent_version":"1","policy_profile":"default","requested_scopes":[],"limits":{"max_steps":12,"max_model_calls":12,"max_tool_calls":24,"max_input_tokens":null,"max_output_tokens":null,"max_cost":"1","deadline_at":null,"synthesis_reserve_steps":0,"synthesis_reserve_model_calls":0,"synthesis_reserve_cost":"0"},"run_timeout_seconds":300,"cadence":{"kind":"DAILY","local_time":"09:00:00","timezone":"America/Los_Angeles"},"timezone":"America/Los_Angeles","misfire_grace_seconds":3600,"max_consecutive_failures":1,"created_by_principal_id":"principal","created_at":"2026-08-29T00:00:00Z"},"replayed":false}"#
    }

    private func requestJSONObject(_ request: URLRequest) throws -> [String: Any] {
        let data: Data
        if let body = request.httpBody {
            data = body
        } else {
            let stream = try #require(request.httpBodyStream)
            stream.open()
            defer { stream.close() }
            var bytes = Data()
            var buffer = [UInt8](repeating: 0, count: 1_024)
            while stream.hasBytesAvailable {
                let count = stream.read(&buffer, maxLength: buffer.count)
                guard count >= 0 else {
                    throw stream.streamError ?? HTTPTransportError.invalidResponse
                }
                if count == 0 { break }
                bytes.append(buffer, count: count)
            }
            data = bytes
        }
        return try #require(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    private func stubStatus(_ statusCode: Int, body: String) {
        StubURLProtocol.handler = { request in
            let response = try #require(
                HTTPURLResponse(
                    url: request.url!, statusCode: statusCode, httpVersion: nil, headerFields: nil
                )
            )
            return (response, Data(body.utf8))
        }
    }

    @Test
    func testFolderListsDegradeWhenTheServerLacksTheRouter() async throws {
        defer { StubURLProtocol.handler = nil }
        let client = try makeClient(token: "valid")
        for statusCode in [404, 405] {
            stubStatus(
                statusCode,
                body: #"{"error":{"code":"not_found","message":"Not found.","details":{},"request_id":"old"}}"#
            )
            do {
                _ = try await client.listFolders()
                Issue.record("expected the folder list to degrade on \(statusCode)")
            } catch let error as VeetbotAPIClientError {
                guard case .foldersUnavailable = error else {
                    Issue.record("unexpected compatibility error: \(error)")
                    return
                }
                #expect(error.errorDescription == "This server does not support conversation folders yet.")
            }
            do {
                _ = try await client.listFolderProposals()
                Issue.record("expected the proposal list to degrade on \(statusCode)")
            } catch let error as VeetbotAPIClientError {
                guard case .foldersUnavailable = error else {
                    Issue.record("unexpected compatibility error: \(error)")
                    return
                }
            }
        }
    }

    @Test
    func testModelSettingsDegradeWhenTheServerPredatesThem() async throws {
        defer { StubURLProtocol.handler = nil }
        let client = try makeClient(token: "valid")
        let chat = ModelChoice(modelPolicy: "astra", reasoningEffort: .high)
        let memory = ModelChoice(modelPolicy: "balanced", reasoningEffort: nil)
        for statusCode in [404, 405] {
            stubStatus(
                statusCode,
                body: #"{"error":{"code":"not_found","message":"The requested resource was not found.","details":{},"request_id":"old"}}"#
            )
            do {
                _ = try await client.getModelSettings()
                Issue.record("expected the model settings read to degrade on \(statusCode)")
            } catch let error as VeetbotAPIClientError {
                guard case .modelSettingsUnavailable = error else {
                    Issue.record("unexpected compatibility error: \(error)")
                    return
                }
                #expect(error.errorDescription == "This server doesn't support model settings yet.")
            }
            do {
                _ = try await client.updateModelSettings(
                    expectedVersion: 0, chat: chat, memory: memory
                )
                Issue.record("expected the model settings write to degrade on \(statusCode)")
            } catch let error as VeetbotAPIClientError {
                guard case .modelSettingsUnavailable = error else {
                    Issue.record("unexpected compatibility error: \(error)")
                    return
                }
            }
        }
    }

    @Test
    func testModelSettingsWritesKeepConflictValidationAndScopeErrors() async throws {
        defer { StubURLProtocol.handler = nil }
        let client = try makeClient(token: "valid")
        let chat = ModelChoice(modelPolicy: "fable", reasoningEffort: .xhigh)
        let memory = ModelChoice(modelPolicy: "astra", reasoningEffort: .medium)

        stubStatus(
            409,
            body: #"{"error":{"code":"conflict","message":"model settings expected version 3 but head is 4","details":{},"request_id":"r"}}"#
        )
        do {
            _ = try await client.updateModelSettings(expectedVersion: 3, chat: chat, memory: memory)
            Issue.record("expected a conflict")
        } catch let HTTPTransportError.api(error) {
            #expect(error.code == .conflict)
            #expect(error.statusCode == 409)
        }

        stubStatus(
            400,
            body: #"{"error":{"code":"malformed_request","message":"memory choice is not offered","details":{},"request_id":"r"}}"#
        )
        do {
            _ = try await client.updateModelSettings(expectedVersion: 3, chat: chat, memory: memory)
            Issue.record("expected a validation failure")
        } catch let HTTPTransportError.api(error) {
            #expect(error.code == .malformedRequest)
            #expect(error.message == "memory choice is not offered")
        }

        stubStatus(
            403,
            body: #"{"error":{"code":"authorization_error","message":"missing scope settings.write","details":{},"request_id":"r"}}"#
        )
        do {
            _ = try await client.getModelSettings()
            Issue.record("expected an authorization failure")
        } catch HTTPTransportError.authorizationDenied(let error) {
            #expect(error.statusCode == 403)
        }
    }

    @Test
    func testModelSettingsWriteIsAPutOfTheWholeState() async throws {
        defer { StubURLProtocol.handler = nil }
        let recorder = WebsiteLoginRequestRecorder()
        StubURLProtocol.handler = { request in
            recorder.record(request)
            let response = try #require(
                HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)
            )
            let body = #"{"version":4,"chat":{"model_policy":"fable","reasoning_effort":"xhigh"},"memory":{"model_policy":"balanced","reasoning_effort":null},"chat_options":[],"memory_options":[]}"#
            return (response, Data(body.utf8))
        }
        let client = try makeClient(token: "valid")

        let updated = try await client.updateModelSettings(
            expectedVersion: 3,
            chat: ModelChoice(modelPolicy: "fable", reasoningEffort: .xhigh),
            memory: ModelChoice(modelPolicy: "balanced", reasoningEffort: nil)
        )

        #expect(updated.version == 4)
        let sent = try #require(recorder.matching(method: "PUT", path: "/v1/settings/models").first)
        #expect(
            sent.body.map { String(decoding: $0, as: UTF8.self) }
                == #"{"chat":{"model_policy":"fable","reasoning_effort":"xhigh"},"expected_version":3,"memory":{"model_policy":"balanced","reasoning_effort":null}}"#
        )
    }

    @Test
    func testFolderMutationsKeepTheirAPIErrors() async throws {
        defer { StubURLProtocol.handler = nil }
        stubStatus(
            409,
            body: #"{"error":{"code":"conflict","message":"folder name 'Work' is taken","details":{"reason":"folder_name_taken"},"request_id":"r"}}"#
        )
        let client = try makeClient(token: "valid")
        do {
            _ = try await client.renameFolder(UUID(), name: "Work")
            Issue.record("expected a conflict")
        } catch let HTTPTransportError.api(error) {
            #expect(error.code == .conflict)
            #expect(error.statusCode == 409)
        }
    }

    @Test
    func testSetSessionFolderSendsAnExplicitNullBody() async throws {
        defer { StubURLProtocol.handler = nil }
        let recorder = WebsiteLoginRequestRecorder()
        let sessionID = UUID()
        StubURLProtocol.handler = { request in
            recorder.record(request)
            let response = try #require(
                HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)
            )
            let body = #"{"id":"\#(sessionID.uuidString)","status":"ACTIVE","agent_id":"general","agent_version":"1","title":"Loose","metadata":{},"created_at":"2026-08-12T12:00:00Z","updated_at":"2026-08-12T12:00:01Z","active_run_id":null,"last_run_id":null,"folder_id":null}"#
            return (response, Data(body.utf8))
        }
        let client = try makeClient(token: "valid")
        let session = try await client.setSessionFolder(sessionID, folderID: nil)
        #expect(session.folderID == nil)
        let sent = try #require(recorder.matching(method: "PUT", path: "/v1/sessions/\(sessionID.uuidString)/folder").first)
        #expect(sent.body.map { String(decoding: $0, as: UTF8.self) } == #"{"folder_id":null}"#)
    }

    private func makeClient(
        token: String,
        sleep: @escaping @Sendable (UInt64) async throws -> Void = {
            try await Task.sleep(nanoseconds: $0)
        }
    ) throws -> VeetbotAPIClient {
        let configuration = try ConnectionConfiguration(baseURLString: "https://veetbot.test")
        let sessionConfiguration = URLSessionConfiguration.ephemeral
        sessionConfiguration.protocolClasses = [StubURLProtocol.self]
        let session = URLSession(configuration: sessionConfiguration)
        let transport = HTTPTransport(
            configuration: configuration,
            bearerToken: token,
            session: session,
            sleep: sleep
        )
        return VeetbotAPIClient(transport: transport)
    }
}

/// Records retry backoff instead of sleeping through it.
private final class RecordingSleeper: @unchecked Sendable {
    private let lock = NSLock()
    private var nanoseconds: UInt64 = 0

    var total: TimeInterval { lock.withLock { TimeInterval(nanoseconds) / 1_000_000_000 } }

    var sleep: @Sendable (UInt64) async throws -> Void {
        { [self] delay in lock.withLock { nanoseconds += delay } }
    }
}

private actor OneSuccessfulReadTokenStore: TokenStore {
    private let token: String
    private(set) var readCount = 0

    init(token: String) {
        self.token = token
    }

    func readToken() throws -> String? {
        readCount += 1
        guard readCount == 1 else {
            throw KeychainTokenStoreError.operationFailed(13)
        }
        return token
    }

    func saveToken(_ token: String) throws {
        _ = token
    }

    func deleteToken() throws {}
}

private final class StubURLProtocol: URLProtocol {
    static var handler: ((URLRequest) throws -> (HTTPURLResponse, Data))?

    override static func canInit(with request: URLRequest) -> Bool { true }
    override static func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        guard let handler = Self.handler else {
            client?.urlProtocol(self, didFailWithError: URLError(.unknown))
            return
        }
        do {
            let (response, data) = try handler(request)
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: data)
            client?.urlProtocolDidFinishLoading(self)
        } catch {
            client?.urlProtocol(self, didFailWithError: error)
        }
    }

    override func stopLoading() {}
}

/// Records folder requests with their bodies, which a stream-backed request
/// exposes only through `httpBodyStream`.
private final class WebsiteLoginRequestRecorder: @unchecked Sendable {
    struct Entry: Sendable {
        let method: String
        let path: String
        let body: Data?
        var url: String = ""
    }

    private let lock = NSLock()
    private var entries: [Entry] = []

    func record(_ request: URLRequest) {
        var body = request.httpBody
        if body == nil, let stream = request.httpBodyStream {
            stream.open()
            defer { stream.close() }
            var collected = Data()
            var buffer = [UInt8](repeating: 0, count: 1_024)
            while stream.hasBytesAvailable {
                let count = stream.read(&buffer, maxLength: buffer.count)
                if count <= 0 { break }
                collected.append(buffer, count: count)
            }
            body = collected
        }
        let entry = Entry(
            method: request.httpMethod ?? "", path: request.url?.path ?? "", body: body,
            url: request.url?.absoluteString ?? ""
        )
        lock.withLock { entries.append(entry) }
    }

    func matching(method: String, path: String) -> [Entry] {
        lock.withLock { entries.filter { $0.method == method && $0.path == path } }
    }
}
