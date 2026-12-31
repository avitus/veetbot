import Foundation

public enum ArtifactContentResponse: Sendable {
    case content(data: Data, etag: String?)
    case notModified
}

public enum VeetbotAPIClientError: Error, LocalizedError, Sendable {
    case serverUpgradeRequired
    case memoryBrowsingUnavailable
    case memoryChangesUnavailable
    case scheduleBrowsingUnavailable
    case foldersUnavailable
    case attachmentsUnavailable
    case modelSettingsUnavailable
    case taskGrantsUnavailable

    public var errorDescription: String? {
        switch self {
        case .serverUpgradeRequired:
            return "This server is running an older Veetbot API that does not support synchronized conversation history or Delete Everywhere. Update the server and try again."
        case .memoryBrowsingUnavailable:
            return "This server does not support memory browsing yet."
        case .memoryChangesUnavailable:
            return "This server does not support memory changes yet."
        case .scheduleBrowsingUnavailable:
            return "This server does not support schedule browsing yet."
        case .foldersUnavailable:
            return "This server does not support conversation folders yet."
        case .attachmentsUnavailable:
            return "This server does not accept attachments yet."
        case .modelSettingsUnavailable:
            return "This server doesn't support model settings yet."
        case .taskGrantsUnavailable:
            return "This server has task permissions turned off."
        }
    }
}

// The native client's declared viewing ceiling: full parity, not a lower
// default, the owner's recorded ADR-0070 decision 5 trade-off.
public let memoryBrowsingCeiling: MemorySensitivityKind = .restricted

public struct VeetbotAPIClient: Sendable {
    public let transport: HTTPTransport

    public init(transport: HTTPTransport) {
        self.transport = transport
    }

    /// Clients outside Chat load the saved destination and its matching bearer.
    static func savedConnection() async throws -> VeetbotAPIClient? {
        guard let configuration = await ConnectionConfigurationStore().load() else { return nil }
        let store = KeychainTokenStore()
        guard let token = try await store.readToken(for: configuration), !token.isEmpty else {
            return nil
        }
        return VeetbotAPIClient(transport: HTTPTransport(
            configuration: configuration,
            bearerToken: token,
            credentialIsCurrent: {
                // A saved-connection client can outlive Settings or run outside
                // Chat. A later lookup may reject its credential, never replace it.
                guard let current = try await store.readToken(for: configuration) else { return false }
                return current.utf8.elementsEqual(token.utf8)
            }
        ))
    }

    public func createSession(
        agentID: String = "general",
        metadata: [String: JSONValue] = [:],
        browserProfileID: UUID? = nil
    ) async throws -> SessionView {
        let body = CreateSessionBody(
            agentID: agentID,
            metadata: metadata,
            browserProfileID: browserProfileID
        )
        return try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/sessions",
                body: try JSONEncoder.server.encode(body)
            )
        )
    }

    public func getSession(
        _ sessionID: UUID,
        restartWindow: TimeInterval = 0
    ) async throws -> SessionView {
        try await transport.send(
            TransportRequest(
                method: .get,
                path: "/v1/sessions/\(sessionID.uuidString)",
                restartWindow: restartWindow
            )
        )
    }

    public func listSessions(
        limit: Int = 100,
        cursor: String? = nil
    ) async throws -> Page<SessionView> {
        var query = [
            URLQueryItem(name: "limit", value: String(min(max(limit, 1), 200)))
        ]
        if let cursor { query.append(URLQueryItem(name: "cursor", value: cursor)) }
        do {
            return try await transport.send(
                TransportRequest(
                    method: .get, path: "/v1/sessions", queryItems: query,
                    restartWindow: TransportRequest.serverRestartWindow
                )
            )
        } catch {
            throw historyCompatibilityError(from: error) ?? error
        }
    }

    public func deleteSession(_ sessionID: UUID) async throws {
        do {
            _ = try await transport.sendData(
                TransportRequest(
                    method: .delete,
                    path: "/v1/sessions/\(sessionID.uuidString)",
                    retryAttempts: 2
                )
            )
        } catch {
            throw historyCompatibilityError(from: error) ?? error
        }
    }

    public func listSessionMessages(
        sessionID: UUID,
        limit: Int = 200,
        cursor: String? = nil
    ) async throws -> Page<SessionMessageView> {
        var query = [
            URLQueryItem(name: "limit", value: String(min(max(limit, 1), 200)))
        ]
        if let cursor { query.append(URLQueryItem(name: "cursor", value: cursor)) }
        do {
            return try await transport.send(
                TransportRequest(
                    method: .get,
                    path: "/v1/sessions/\(sessionID.uuidString)/messages",
                    queryItems: query,
                    retryAttempts: 3
                )
            )
        } catch {
            throw historyCompatibilityError(from: error) ?? error
        }
    }

    public func submitMessage(
        sessionID: UUID,
        content: [ContentBlock],
        idempotencyKey: String = UUID().uuidString.lowercased(),
        browserProfileID: UUID? = nil
    ) async throws -> SubmitResult {
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/sessions/\(sessionID.uuidString)/messages",
                body: try JSONEncoder.server.encode(MessageBody(content: content, browserProfileID: browserProfileID)),
                headers: ["Idempotency-Key": idempotencyKey],
                retryAttempts: 3,
                restartWindow: TransportRequest.serverRestartWindow
            )
        )
    }

    /// ADR-0251: an offer ID also continues the request that named the website.
    public func connectWebsite(
        sessionID: UUID, profileID: UUID, offerID: UUID? = nil
    ) async throws -> UUID? {
        let result: BrowserConnectionResult = try await transport.send(TransportRequest(
            method: .put,
            path: "/v1/sessions/\(sessionID.uuidString)/website",
            body: try JSONEncoder.server.encode(
                BrowserConnectionBody(browserProfileID: profileID, offerID: offerID)
            ),
            retryAttempts: 3
        ))
        return result.runID
    }

    /// ADR-0251: the chat's open offer to connect a website the owner named.
    public func websiteOffer(sessionID: UUID) async throws -> WebsiteOffer? {
        // A waiting run reads this once, so a brief outage would hide the card.
        let envelope: WebsiteOfferEnvelope = try await transport.send(
            TransportRequest(
                method: .get, path: "/v1/sessions/\(sessionID.uuidString)/website-offer",
                retryAttempts: 3
            )
        )
        return envelope.offer
    }

    public func getRun(_ runID: UUID) async throws -> RunView {
        try await transport.send(
            TransportRequest(method: .get, path: "/v1/runs/\(runID.uuidString)")
        )
    }

    public func deliverInput(
        runID: UUID,
        content: [ContentBlock],
        questionID: UUID
    ) async throws -> SubmitResult {
        // This route is idempotent on (run_id, question_id); the server does not
        // consume Idempotency-Key here, so retries reuse the same question ID.
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/runs/\(runID.uuidString)/input",
                body: try JSONEncoder.server.encode(
                    InputBody(content: content, questionID: questionID)
                ),
                retryAttempts: 2
            )
        )
    }

    public func cancelRun(_ runID: UUID) async throws -> RunView {
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/runs/\(runID.uuidString)/cancel",
                retryAttempts: 2
            )
        )
    }

    public func listPendingApprovals(
        runID: UUID? = nil,
        sessionID: UUID? = nil,
        limit: Int = 50,
        cursor: String? = nil
    ) async throws -> Page<ApprovalView> {
        var query = [
            URLQueryItem(name: "status", value: "pending"),
            URLQueryItem(name: "limit", value: String(min(max(limit, 1), 200))),
        ]
        if let runID { query.append(URLQueryItem(name: "run_id", value: runID.uuidString)) }
        if let sessionID {
            query.append(URLQueryItem(name: "session_id", value: sessionID.uuidString))
        }
        if let cursor { query.append(URLQueryItem(name: "cursor", value: cursor)) }
        return try await transport.send(
            TransportRequest(
                method: .get, path: "/v1/approvals", queryItems: query,
                restartWindow: TransportRequest.serverRestartWindow
            )
        )
    }

    public func getApproval(_ approvalID: UUID) async throws -> ApprovalView {
        try await transport.send(
            TransportRequest(method: .get, path: "/v1/approvals/\(approvalID.uuidString)")
        )
    }

    public func resolveApproval(
        _ approvalID: UUID,
        decision: ApprovalDecision,
        reason: String? = nil,
        taskGrant: TaskGrantEcho? = nil,
        requestGrant: RequestGrantEcho? = nil
    ) async throws -> ApprovalView {
        // Approval resolution is first-decision-wins. A replay returns the
        // stored conflict, which ChatViewModel reconciles by reloading the item.
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/approvals/\(approvalID.uuidString)/resolve",
                body: try JSONEncoder.server.encode(
                    ResolveApprovalBody(
                        decision: decision, reason: reason, taskGrant: taskGrant,
                        requestGrant: requestGrant
                    )
                ),
                retryAttempts: 2
            )
        )
    }

    /// The principal's task grants, newest first (ADR-0129). The routes exist
    /// only while the server enables task grants.
    public func listBrowserTaskGrants(
        sessionID: UUID? = nil,
        status: BrowserTaskGrantListStatus = .active,
        limit: Int = 50,
        cursor: String? = nil
    ) async throws -> Page<BrowserTaskGrantView> {
        var query: [URLQueryItem] = []
        if let sessionID {
            query.append(URLQueryItem(name: "session_id", value: sessionID.uuidString))
        }
        query.append(URLQueryItem(name: "status", value: status.rawValue))
        query.append(URLQueryItem(name: "limit", value: String(min(max(limit, 1), 200))))
        if let cursor { query.append(URLQueryItem(name: "cursor", value: cursor)) }
        do {
            return try await transport.send(
                TransportRequest(
                    method: .get, path: "/v1/browser-task-grants", queryItems: query,
                    restartWindow: TransportRequest.serverRestartWindow
                )
            )
        } catch {
            // Task grants are default-off (ADR-0129 D20): without the flag the routes
            // are not mounted and answer the generic 404, or a method miss. A missing
            // grant or session carries the service's own message and stays an API error.
            throw defaultOffRouteError(from: error, as: VeetbotAPIClientError.taskGrantsUnavailable)
                ?? error
        }
    }

    public func getBrowserTaskScopes() async throws -> BrowserTaskScopePolicy {
        do {
            return try await transport.send(TransportRequest(method: .get, path: "/v1/browser-task-scopes"))
        } catch {
            // Default-off task-grant routes; see listBrowserTaskGrants.
            throw defaultOffRouteError(from: error, as: VeetbotAPIClientError.taskGrantsUnavailable)
                ?? error
        }
    }

    public func updateBrowserTaskScopes(_ policy: BrowserTaskScopePolicy) async throws -> BrowserTaskScopePolicy {
        do {
            return try await transport.send(TransportRequest(
                method: .put, path: "/v1/browser-task-scopes",
                body: try JSONEncoder.server.encode(policy), retryAttempts: 2
            ))
        } catch {
            // Default-off task-grant routes; see listBrowserTaskGrants.
            throw defaultOffRouteError(from: error, as: VeetbotAPIClientError.taskGrantsUnavailable)
                ?? error
        }
    }

    public func getBrowserTaskGrant(_ grantID: UUID) async throws -> BrowserTaskGrantView {
        do {
            return try await transport.send(
                TransportRequest(
                    method: .get, path: "/v1/browser-task-grants/\(grantID.uuidString)"
                )
            )
        } catch {
            // Default-off task-grant routes; see listBrowserTaskGrants.
            throw defaultOffRouteError(from: error, as: VeetbotAPIClientError.taskGrantsUnavailable)
                ?? error
        }
    }

    /// Ends a task grant now. Revoking an ended grant returns it unchanged, so
    /// a retry is safe.
    public func revokeBrowserTaskGrant(_ grantID: UUID) async throws -> BrowserTaskGrantView {
        do {
            return try await transport.send(
                TransportRequest(
                    method: .post,
                    path: "/v1/browser-task-grants/\(grantID.uuidString)/revoke",
                    retryAttempts: 2
                )
            )
        } catch {
            // Default-off task-grant routes; see listBrowserTaskGrants.
            throw defaultOffRouteError(from: error, as: VeetbotAPIClientError.taskGrantsUnavailable)
                ?? error
        }
    }

    public func registerDevice(
        _ body: AppleDeviceRegistration,
        idempotencyKey: String
    ) async throws -> DeviceView {
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/devices",
                body: try JSONEncoder.server.encode(body),
                headers: ["Idempotency-Key": idempotencyKey],
                retryAttempts: 3
            )
        )
    }

    public func listDevices(
        limit: Int = 200,
        cursor: String? = nil
    ) async throws -> Page<DeviceView> {
        var query = [
            URLQueryItem(name: "limit", value: String(min(max(limit, 1), 200)))
        ]
        if let cursor { query.append(URLQueryItem(name: "cursor", value: cursor)) }
        return try await transport.send(
            TransportRequest(method: .get, path: "/v1/devices", queryItems: query)
        )
    }

    /// Queues a content-free test notification for one device (202; a
    /// replayed key answers 200). The body names only the notification id.
    public func sendTestNotification(to deviceID: UUID, idempotencyKey: String) async throws {
        _ = try await transport.sendData(
            TransportRequest(
                method: .post,
                path: "/v1/devices/\(deviceID.uuidString)/test-notification",
                headers: ["Idempotency-Key": idempotencyKey],
                retryAttempts: 2
            )
        )
    }

    public func revokeDevice(_ deviceID: UUID) async throws -> DeviceView {
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/devices/\(deviceID.uuidString)/revoke",
                retryAttempts: 2
            )
        )
    }

    public func pendingInvocations(deviceID: UUID) async throws -> DeviceInvocationList {
        try await transport.send(
            TransportRequest(
                method: .get,
                path: "/v1/devices/\(deviceID.uuidString)/invocations"
            )
        )
    }

    public func postInvocationResult(
        deviceID: UUID,
        invocationID: UUID,
        result: DeviceInvocationResult
    ) async throws -> DeviceInvocationResultView {
        try await postInvocationResult(deviceID: deviceID, invocationID: invocationID, result: result, output: nil)
    }

    func postInvocationResult(
        deviceID: UUID,
        invocationID: UUID,
        result: DeviceInvocationResult,
        output: String?
    ) async throws -> DeviceInvocationResultView {
        // No retries: a 409 here means the invocation row is already
        // terminally settled server-side, so a retry would only replay the
        // same conflict. The single attempt either lands or the caller
        // re-fetches the pending queue to see what actually happened.
        try await transport.send(
            TransportRequest(
                method: .post,
                path:
                    "/v1/devices/\(deviceID.uuidString)/invocations/\(invocationID.uuidString)/result",
                body: try JSONEncoder.server.encode(DeviceInvocationResultBody(output: output, status: result))
            )
        )
    }

    public func postDeviceMessage(
        deviceID: UUID,
        channel: String,
        sender: String,
        body: String,
        receivedAt: Date
    ) async throws -> DeviceIngestResult {
        // Ingest is digest-idempotent server-side, so retries here are safe
        // (unlike the result post above).
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/devices/\(deviceID.uuidString)/messages",
                body: try JSONEncoder.server.encode(
                    DeviceMessageBody(
                        channel: channel,
                        sender: sender,
                        body: body,
                        receivedAt: receivedAt
                    )
                ),
                retryAttempts: 3
            )
        )
    }

    /// Upload one file for a session; sending a message later claims it (ADR-0120).
    ///
    /// The key makes a retry replay the stored upload instead of storing it twice.
    public func uploadArtifact(
        sessionID: UUID,
        data: Data,
        filename: String,
        mediaType: String,
        idempotencyKey: String,
        progress: (@Sendable (Double) -> Void)? = nil
    ) async throws -> ArtifactView {
        do {
            let (body, _) = try await transport.sendData(
                TransportRequest(
                    method: .post,
                    path: "/v1/sessions/\(sessionID.uuidString)/artifacts",
                    headers: [
                        "Content-Type": mediaType,
                        "X-Filename": encodedHeaderFilename(filename),
                        "Idempotency-Key": idempotencyKey,
                    ],
                    retryAttempts: 3
                ),
                uploading: data,
                progress: progress
            )
            return try JSONDecoder.server.decode(ArtifactView.self, from: body)
        } catch {
            // Attachments are default-off (ADR-0120): a server without the upload route
            // answers the generic 404 or a method miss, never the service's own message
            // for a missing conversation, which stays a plain API error.
            throw defaultOffRouteError(from: error, as: VeetbotAPIClientError.attachmentsUnavailable)
                ?? error
        }
    }

    public func getArtifact(_ artifactID: UUID) async throws -> ArtifactView {
        try await transport.send(
            TransportRequest(method: .get, path: "/v1/artifacts/\(artifactID.uuidString)")
        )
    }

    public func getArtifactContent(
        _ artifactID: UUID,
        etag: String? = nil
    ) async throws -> ArtifactContentResponse {
        var headers: [String: String] = [:]
        if let etag { headers["If-None-Match"] = etag }
        let (data, response) = try await transport.sendData(
            TransportRequest(
                method: .get,
                path: "/v1/artifacts/\(artifactID.uuidString)/content",
                headers: headers
            ),
            accepting: [304]
        )
        if response.statusCode == 304 { return .notModified }
        return .content(data: data, etag: response.value(forHTTPHeaderField: "ETag"))
    }

    public func createBrowserProfile(
        allowedOrigins: [String],
        idempotencyKey: String = UUID().uuidString.lowercased()
    ) async throws -> BrowserProfileView {
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/browser-profiles",
                body: try JSONEncoder.server.encode(
                    CreateBrowserProfileBody(allowedOrigins: allowedOrigins)
                ),
                headers: ["Idempotency-Key": idempotencyKey],
                retryAttempts: 3
            )
        )
    }

    public func listBrowserProfiles(
        limit: Int = 200,
        cursor: String? = nil
    ) async throws -> Page<BrowserProfileView> {
        var query = [
            URLQueryItem(name: "limit", value: String(min(max(limit, 1), 200)))
        ]
        if let cursor { query.append(URLQueryItem(name: "cursor", value: cursor)) }
        return try await transport.send(
            TransportRequest(method: .get, path: "/v1/browser-profiles", queryItems: query)
        )
    }

    public func beginBrowserAuthentication(
        profileID: UUID,
        loginURL: String,
        mode: BrowserAuthenticationMode = .remote
    ) async throws -> BrowserAuthenticationView {
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies",
                body: try JSONEncoder.server.encode(
                    BeginBrowserAuthenticationBody(loginURL: loginURL, mode: mode)
                )
            )
        )
    }

    /// The profile's ceremonies, without launch URLs. Begin recovery and the
    /// remote reconcile read it (ADR-0128).
    public func listBrowserAuthentications(
        profileID: UUID
    ) async throws -> [BrowserAuthenticationView] {
        try await transport.send(
            TransportRequest(
                method: .get,
                path: "/v1/browser-profiles/\(profileID.uuidString)/authentication-ceremonies"
            )
        )
    }

    public func getBrowserAuthentication(
        _ authenticationID: UUID
    ) async throws -> BrowserAuthenticationView {
        try await transport.send(
            TransportRequest(
                method: .get,
                path: "/v1/browser-authentication-ceremonies/\(authenticationID.uuidString)"
            )
        )
    }

    public func cancelBrowserAuthentication(
        _ authenticationID: UUID
    ) async throws -> BrowserAuthenticationView {
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/browser-authentication-ceremonies/\(authenticationID.uuidString)/cancel"
            )
        )
    }

    public func revokeBrowserProfile(_ profileID: UUID) async throws -> BrowserProfileView {
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/browser-profiles/\(profileID.uuidString)/revoke"
            )
        )
    }

    public func deleteBrowserProfile(_ profileID: UUID) async throws {
        _ = try await transport.sendData(
            TransportRequest(
                method: .delete,
                path: "/v1/browser-profiles/\(profileID.uuidString)",
                retryAttempts: 2
            )
        )
    }

    public func listMemories(
        ceiling: MemorySensitivityKind,
        limit: Int = 50,
        cursor: String? = nil,
        statuses: [MemoryStatusKind]? = nil,
        beliefTypes: [MemoryBeliefTypeKind]? = nil,
        subject: String? = nil,
        sessionID: UUID? = nil,
        text: String? = nil,
        flagged: Bool? = nil
    ) async throws -> Page<MemoryView> {
        var query = [
            URLQueryItem(name: "ceiling", value: ceiling.rawValue),
            URLQueryItem(name: "limit", value: String(min(max(limit, 1), 200))),
        ]
        if let flagged { query.append(URLQueryItem(name: "flagged", value: flagged ? "true" : "false")) }
        if let cursor { query.append(URLQueryItem(name: "cursor", value: cursor)) }
        for status in statuses ?? [] {
            query.append(URLQueryItem(name: "status", value: status.rawValue))
        }
        for beliefType in beliefTypes ?? [] {
            query.append(URLQueryItem(name: "belief_type", value: beliefType.rawValue))
        }
        if let subject { query.append(URLQueryItem(name: "subject", value: subject)) }
        if let sessionID {
            query.append(URLQueryItem(name: "session_id", value: sessionID.uuidString))
        }
        if let text { query.append(URLQueryItem(name: "text", value: text)) }
        do {
            return try await transport.send(
                TransportRequest(method: .get, path: "/v1/memories", queryItems: query)
            )
        } catch {
            throw unmountedRouteError(from: error, as: VeetbotAPIClientError.memoryBrowsingUnavailable)
                ?? error
        }
    }

    public func getMemory(_ id: UUID, ceiling: MemorySensitivityKind) async throws -> MemoryView {
        try await transport.send(
            TransportRequest(
                method: .get,
                path: "/v1/memories/\(id.uuidString)",
                queryItems: [URLQueryItem(name: "ceiling", value: ceiling.rawValue)]
            )
        )
    }

    /// Deletes one belief through the governed path (ADR-0117). The key makes a
    /// retried request replay rather than repeat; a server without the route
    /// degrades to `memoryChangesUnavailable`.
    public func deleteMemory(
        _ id: UUID, ceiling: MemorySensitivityKind, key: String = UUID().uuidString
    ) async throws {
        do {
            _ = try await transport.sendData(
                TransportRequest(
                    method: .delete,
                    path: "/v1/memories/\(id.uuidString)",
                    queryItems: [URLQueryItem(name: "ceiling", value: ceiling.rawValue)],
                    headers: ["Idempotency-Key": key],
                    retryAttempts: 2
                )
            )
        } catch {
            throw memoryChangesCompatibilityError(from: error) ?? error
        }
    }

    /// Applies one review outcome to a flagged belief and returns its new view.
    public func reviewMemory(
        _ id: UUID,
        outcome: MemoryReviewOutcome,
        ceiling: MemorySensitivityKind,
        key: String = UUID().uuidString
    ) async throws -> MemoryView {
        do {
            return try await transport.send(
                TransportRequest(
                    method: .post,
                    path: "/v1/memories/\(id.uuidString)/review",
                    queryItems: [URLQueryItem(name: "ceiling", value: ceiling.rawValue)],
                    body: try JSONEncoder.server.encode(["outcome": outcome.rawValue]),
                    headers: ["Idempotency-Key": key],
                    retryAttempts: 2
                )
            )
        } catch {
            throw memoryChangesCompatibilityError(from: error, missingRouteIsUnsupported: true)
                ?? error
        }
    }

    /// Supersedes a belief with the owner's wording (ADR-0224 part A). The
    /// server answers with the replacement belief; the old one stays readable
    /// as history. `expectedUpdatedAt` makes a stale screen a conflict.
    public func correctMemory(
        _ id: UUID,
        wording: String,
        expectedUpdatedAt: Date,
        ceiling: MemorySensitivityKind,
        key: String = UUID().uuidString
    ) async throws -> MemoryView {
        // Milliseconds, the precision the server compares at; whole seconds
        // would make every unchanged memory a conflict.
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        let stamp = formatter.string(from: expectedUpdatedAt)
        do {
            return try await transport.send(
                TransportRequest(
                    method: .post,
                    path: "/v1/memories/\(id.uuidString)/review",
                    queryItems: [URLQueryItem(name: "ceiling", value: ceiling.rawValue)],
                    body: try JSONEncoder.server.encode([
                        "outcome": "changed",
                        "replacement_statement": wording,
                        "expected_updated_at": stamp,
                    ]),
                    headers: ["Idempotency-Key": key],
                    retryAttempts: 2
                )
            )
        } catch {
            throw memoryChangesCompatibilityError(from: error, missingRouteIsUnsupported: true)
                ?? error
        }
    }

    /// The sources a belief cites, newest first (ADR-0224 part B).
    public func memoryEvidence(
        _ id: UUID, ceiling: MemorySensitivityKind
    ) async throws -> [MemoryEvidenceItem] {
        let page: MemoryEvidencePage = try await transport.send(
            TransportRequest(
                method: .get,
                path: "/v1/memories/\(id.uuidString)/evidence",
                queryItems: [URLQueryItem(name: "ceiling", value: ceiling.rawValue)]
            )
        )
        return page.items
    }

    /// The sidebar's numbers under the list's own predicates (ADR-0224 part C).
    public func memoryCounts(ceiling: MemorySensitivityKind) async throws -> MemoryCountsView {
        try await transport.send(
            TransportRequest(
                method: .get,
                path: "/v1/memories/counts",
                queryItems: [URLQueryItem(name: "ceiling", value: ceiling.rawValue)]
            )
        )
    }

    public func getPersona() async throws -> PersonaView {
        try await transport.send(TransportRequest(method: .get, path: "/v1/persona"))
    }

    public func updatePersona(
        expectedVersion: Int,
        entries: [UpdatePersonaEntryBody],
        tone: UpdatePersonaBody.Tone? = nil
    ) async throws -> PersonaView {
        try await transport.send(
            TransportRequest(
                method: .put,
                path: "/v1/persona",
                body: try JSONEncoder.server.encode(
                    UpdatePersonaBody(expectedVersion: expectedVersion, entries: entries, tone: tone)
                )
            )
        )
    }

    /// One example reply in an unsaved voice (ADR-0226 part C).
    public func previewPersona(voice: String?, traits: [String]) async throws -> PersonaPreviewView {
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/persona/preview",
                body: try JSONEncoder.server.encode(UpdatePersonaBody.Tone(voice: voice, traits: traits))
            )
        )
    }

    /// The fixed rules the persona cannot change (ADR-0226 part D).
    public func personaBoundaries() async throws -> [PersonaBoundaryView] {
        let page: PersonaBoundaryPage = try await transport.send(
            TransportRequest(method: .get, path: "/v1/persona/boundaries")
        )
        return page.items
    }

    public func personaHistory(limit: Int = 20) async throws -> Page<PersonaView> {
        try await transport.send(
            TransportRequest(
                method: .get,
                path: "/v1/persona/history",
                queryItems: [URLQueryItem(name: "limit", value: String(min(max(limit, 1), 200)))]
            )
        )
    }

    public func listPersonaNominations(state: String? = nil) async throws
        -> Page<PersonaNominationView>
    {
        var query: [URLQueryItem] = []
        if let state { query.append(URLQueryItem(name: "state", value: state)) }
        return try await transport.send(
            TransportRequest(method: .get, path: "/v1/persona/nominations", queryItems: query)
        )
    }

    public func affirmPersonaNomination(_ id: UUID) async throws -> PersonaView {
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/persona/nominations/\(id.uuidString)/affirm"
            )
        )
    }

    public func declinePersonaNomination(_ id: UUID) async throws -> PersonaNominationView {
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/persona/nominations/\(id.uuidString)/decline"
            )
        )
    }

    /// The owner's chat and memory model choices with the options the server
    /// offers. A server that predates the resource degrades to
    /// `modelSettingsUnavailable` instead of a generic error.
    public func getModelSettings() async throws -> ModelSettingsView {
        do {
            return try await transport.send(
                TransportRequest(method: .get, path: "/v1/settings/models")
            )
        } catch {
            // Model settings are a single resource with no per-item 404, so any 404 or
            // 405 on it means the server predates the feature.
            throw unmountedRouteError(from: error, as: VeetbotAPIClientError.modelSettingsUnavailable)
                ?? error
        }
    }

    /// Replaces both choices at once, guarded by the version the caller read.
    /// A PUT that restates the stored values succeeds without a new version,
    /// so a retry after a lost response is safe.
    public func updateModelSettings(
        expectedVersion: Int,
        chat: ModelChoice,
        memory: ModelChoice
    ) async throws -> ModelSettingsView {
        do {
            return try await transport.send(
                TransportRequest(
                    method: .put,
                    path: "/v1/settings/models",
                    body: try JSONEncoder.server.encode(
                        UpdateModelSettingsBody(
                            expectedVersion: expectedVersion, chat: chat, memory: memory
                        )
                    ),
                    retryAttempts: 2
                )
            )
        } catch {
            // A single resource with no per-item 404; see getModelSettings.
            throw unmountedRouteError(from: error, as: VeetbotAPIClientError.modelSettingsUnavailable)
                ?? error
        }
    }

    public func listFolders(limit: Int = 200, cursor: String? = nil) async throws -> Page<FolderView> {
        var query = [URLQueryItem(name: "limit", value: String(min(max(limit, 1), 200)))]
        if let cursor { query.append(URLQueryItem(name: "cursor", value: cursor)) }
        do {
            return try await transport.send(
                TransportRequest(method: .get, path: "/v1/folders", queryItems: query)
            )
        } catch {
            // Folders are an optional, default-off surface: a server that lacks the
            // router answers 404 or 405 on the list routes, and the client degrades to
            // the flat history rather than demanding an upgrade.
            throw unmountedRouteError(from: error, as: VeetbotAPIClientError.foldersUnavailable)
                ?? error
        }
    }

    public func createFolder(name: String) async throws -> FolderView {
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/folders",
                body: try JSONEncoder.server.encode(FolderNameBody(name: name))
            )
        )
    }

    public func renameFolder(_ id: UUID, name: String) async throws -> FolderView {
        try await transport.send(
            TransportRequest(
                method: .patch,
                path: "/v1/folders/\(id.uuidString)",
                body: try JSONEncoder.server.encode(FolderNameBody(name: name))
            )
        )
    }

    public func deleteFolder(_ id: UUID) async throws {
        _ = try await transport.sendData(
            TransportRequest(
                method: .delete,
                path: "/v1/folders/\(id.uuidString)",
                retryAttempts: 2
            )
        )
    }

    public func setSessionFolder(_ sessionID: UUID, folderID: UUID?) async throws -> SessionView {
        try await transport.send(
            TransportRequest(
                method: .put,
                path: "/v1/sessions/\(sessionID.uuidString)/folder",
                body: try JSONEncoder.server.encode(SetSessionFolderBody(folderID: folderID)),
                retryAttempts: 2
            )
        )
    }

    public func listFolderProposals(
        state: String = "proposed",
        limit: Int = 200,
        cursor: String? = nil
    ) async throws -> Page<FolderProposalView> {
        var query = [
            URLQueryItem(name: "state", value: state),
            URLQueryItem(name: "limit", value: String(min(max(limit, 1), 200))),
        ]
        if let cursor { query.append(URLQueryItem(name: "cursor", value: cursor)) }
        do {
            return try await transport.send(
                TransportRequest(method: .get, path: "/v1/folders/proposals", queryItems: query)
            )
        } catch {
            // Default-off folder router; see listFolders.
            throw unmountedRouteError(from: error, as: VeetbotAPIClientError.foldersUnavailable)
                ?? error
        }
    }

    public func acceptFolderProposal(_ id: UUID, name: String? = nil) async throws
        -> FolderProposalView
    {
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/folders/proposals/\(id.uuidString)/accept",
                body: try name.map { try JSONEncoder.server.encode(AcceptFolderProposalBody(name: $0)) }
            )
        )
    }

    public func declineFolderProposal(_ id: UUID) async throws -> FolderProposalView {
        try await transport.send(
            TransportRequest(
                method: .post,
                path: "/v1/folders/proposals/\(id.uuidString)/decline"
            )
        )
    }

    public func listSchedules(
        limit: Int = 50,
        cursor: String? = nil,
        states: [ScheduleStateKind] = []
    ) async throws -> Page<ScheduleListItemView> {
        var query = [
            URLQueryItem(name: "limit", value: String(min(max(limit, 1), 200)))
        ]
        if let cursor { query.append(URLQueryItem(name: "cursor", value: cursor)) }
        query.append(
            contentsOf: states.map { URLQueryItem(name: "state", value: $0.rawValue) }
        )
        do {
            return try await transport.send(
                TransportRequest(method: .get, path: "/v1/schedules", queryItems: query)
            )
        } catch {
            throw unmountedRouteError(from: error, as: VeetbotAPIClientError.scheduleBrowsingUnavailable)
                ?? error
        }
    }

    public func getSchedule(_ id: UUID) async throws -> ScheduleRecordView {
        try await transport.send(
            TransportRequest(method: .get, path: "/v1/schedules/\(id.uuidString)")
        )
    }

    /// Pause, resume and stop (cancel) through the lifecycle routes, each at
    /// the revision the owner saw (ADR-0225 part A). Stop needs
    /// `schedule.cancel`; the record stays for 30 days (ADR-0089).
    public func pauseSchedule(_ id: UUID, expectedRevision: Int) async throws -> ScheduleRecordView {
        try await transport.send(TransportRequest(
            method: .post, path: "/v1/schedules/\(id.uuidString)/pause",
            body: try JSONEncoder.server.encode(["expected_revision": expectedRevision])
        ))
    }

    public func resumeSchedule(_ id: UUID, expectedRevision: Int) async throws -> ScheduleRecordView {
        try await transport.send(TransportRequest(
            method: .post, path: "/v1/schedules/\(id.uuidString)/resume",
            body: try JSONEncoder.server.encode(["expected_revision": expectedRevision])
        ))
    }

    public func cancelSchedule(_ id: UUID, expectedRevision: Int) async throws -> ScheduleRecordView {
        try await transport.send(TransportRequest(
            method: .delete, path: "/v1/schedules/\(id.uuidString)",
            queryItems: [URLQueryItem(name: "expected_revision", value: String(expectedRevision))]
        ))
    }

    /// Starts one owner-requested run now (ADR-0225 part C, `schedule.run`).
    public func runScheduleNow(_ id: UUID, expectedRevision: Int, idempotencyKey: String) async throws
        -> ScheduleOccurrenceView
    {
        try await transport.send(TransportRequest(
            method: .post, path: "/v1/schedules/\(id.uuidString)/run",
            body: try JSONEncoder.server.encode(["expected_revision": expectedRevision]),
            headers: ["Idempotency-Key": idempotencyKey]
        ))
    }

    public func listScheduleOccurrences(
        _ id: UUID, limit: Int = 20, cursor: String? = nil
    ) async throws -> Page<ScheduleOccurrenceView> {
        var query = [URLQueryItem(name: "limit", value: String(min(max(limit, 1), 200)))]
        if let cursor { query.append(URLQueryItem(name: "cursor", value: cursor)) }
        return try await transport.send(TransportRequest(
            method: .get, path: "/v1/schedules/\(id.uuidString)/occurrences", queryItems: query
        ))
    }

    /// Reads a plain-words description into an unsaved draft (ADR-0225 part B).
    /// The form shows the script approval before Create, so it asks the
    /// server to carry that approval in the draft (ADR-0342 decision 13).
    /// A server from before that decision rejects the field it does not know;
    /// the draft is then read without it, and comes back unapproved.
    public func draftSchedule(text: String, timezone: String) async throws -> ScheduleDraftView {
        let request: [String: JSONValue] = ["text": .string(text), "timezone": .string(timezone)]
        func read(_ body: [String: JSONValue]) async throws -> ScheduleDraftView {
            try await transport.send(TransportRequest(
                method: .post, path: "/v1/schedules/drafts",
                body: try JSONEncoder.server.encode(JSONValue.object(body))
            ))
        }
        do {
            return try await read(request.merging(["offer_script_approval": .bool(true)]) { $1 })
        } catch HTTPTransportError.api(let apiError) where apiError.code == .malformedRequest {
            return try await read(request)
        }
    }

    /// Creates a schedule from a definition the server derived, unchanged.
    public func createSchedule(definition: JSONValue, idempotencyKey: String) async throws -> ScheduleRecordView {
        try await transport.send(TransportRequest(
            method: .post, path: "/v1/schedules",
            body: try JSONEncoder.server.encode(definition),
            headers: ["Idempotency-Key": idempotencyKey]
        ))
    }

    /// Sets when a schedule's finished runs notify (ADR-0225 part D) through
    /// the full-definition update, re-reading first so every other field goes
    /// back exactly as the server holds it; a stale revision is retried once.
    public func setScheduleNotify(_ scheduleID: UUID, notify: String) async throws -> ScheduleRecordView {
        let path = "/v1/schedules/\(scheduleID.uuidString)"
        var retried = false
        while true {
            let (data, _) = try await transport.sendData(TransportRequest(method: .get, path: path))
            let current = try JSONDecoder.server.decode(ScheduleRecordView.self, from: data)
            if current.revision.notify == notify { return current }
            let record = try JSONDecoder.server.decode(JSONValue.self, from: data)
            let update = try scheduleDefinitionUpdate(from: record) { definition in
                definition["notify"] = .string(notify)
            }
            do {
                return try await transport.send(TransportRequest(
                    method: .patch, path: path, body: try JSONEncoder.server.encode(update)
                ))
            } catch HTTPTransportError.api(let apiError)
                where !retried && apiError.details.reason == "schedule.revision_conflict"
            {
                retried = true
            }
        }
    }

    /// Gives or withdraws a schedule's script approval (ADR-0342 decision 13)
    /// through the full-definition update, with the sandbox permission its
    /// runs need to be offered the script tool. Every other field goes back
    /// exactly as the server holds it; a stale revision is retried once.
    ///
    /// The approval is the owner's word about the revision on their screen,
    /// `reviewedRevision`. If the schedule has changed since, nothing is given
    /// and `ScheduleChangedSinceReview` carries the version to show instead.
    /// Withdrawing takes authority away, so it applies to whatever is current.
    public func setScheduleScripts(
        _ scheduleID: UUID, approved: Bool, reviewedRevision: Int
    ) async throws -> ScheduleRecordView {
        let path = "/v1/schedules/\(scheduleID.uuidString)"
        var retried = false
        while true {
            let (data, _) = try await transport.sendData(TransportRequest(method: .get, path: path))
            let current = try JSONDecoder.server.decode(ScheduleRecordView.self, from: data)
            if (current.revision.scriptsApproved == true) == approved { return current }
            if approved && current.revision.revision != reviewedRevision {
                throw ScheduleChangedSinceReview(current: current)
            }
            let record = try JSONDecoder.server.decode(JSONValue.self, from: data)
            let update = try scheduleDefinitionUpdate(from: record) { definition in
                var scopes = (definition["requested_scopes"]?.arrayValue ?? [])
                    .filter { $0.stringValue != scheduleSandboxScope }
                if approved { scopes.append(.string(scheduleSandboxScope)) }
                definition["requested_scopes"] = .array(scopes)
                definition["scripts_approved"] = approved ? .bool(true) : nil
            }
            do {
                return try await transport.send(TransportRequest(
                    method: .patch, path: path, body: try JSONEncoder.server.encode(update)
                ))
            } catch HTTPTransportError.api(let apiError)
                where !retried && apiError.details.reason == "schedule.revision_conflict"
            {
                retried = true
            }
        }
    }

    /// Binds or clears the website sign-in a schedule's future occurrences may
    /// read, through the full-definition update (ADR-0150, ADR-0154). Each
    /// attempt re-reads the schedule and sends the server's own definition back
    /// with only the binding and its `browser.profile.read` scope changed, so a
    /// field this client does not model survives. A stale revision is read
    /// again and retried once.
    public func setScheduleWebsiteAccess(
        _ scheduleID: UUID,
        browserProfileID: UUID?
    ) async throws -> ScheduleRecordView {
        let path = "/v1/schedules/\(scheduleID.uuidString)"
        var retried = false
        while true {
            let (data, _) = try await transport.sendData(
                TransportRequest(method: .get, path: path)
            )
            let current = try JSONDecoder.server.decode(ScheduleRecordView.self, from: data)
            if current.revision.browserProfileID == browserProfileID,
                current.revision.requestedScopes.contains(scheduleWebsiteReadScope)
                    == (browserProfileID != nil)
            {
                return current
            }
            let update = try scheduleWebsiteAccessUpdate(
                from: JSONDecoder.server.decode(JSONValue.self, from: data),
                browserProfileID: browserProfileID
            )
            do {
                return try await transport.send(
                    TransportRequest(
                        method: .patch,
                        path: path,
                        body: try JSONEncoder.server.encode(update)
                    )
                )
            } catch HTTPTransportError.api(let apiError)
                where !retried && apiError.details.reason == "schedule.revision_conflict"
            {
                retried = true
            }
        }
    }
}

/// The schedule changed after the owner last saw it, so an approval of what
/// they saw was not given. Carries the version to show them.
public struct ScheduleChangedSinceReview: Error, Sendable {
    public let current: ScheduleRecordView
}

private let scheduleWebsiteReadScope = "browser.profile.read"
/// The permission a scheduled run needs to be offered the script tool.
private let scheduleSandboxScope = "sandbox.execute"

/// Revision fields the server derives or records; the definition it accepts
/// forbids them.
private let scheduleRevisionOnlyFields = [
    "schedule_id", "revision", "timezone", "created_by_principal_id", "created_at",
]

/// The server's own definition from a point read, minus the fields only a
/// revision carries, changed by `modify`, at the record's current revision.
private func scheduleDefinitionUpdate(
    from record: JSONValue,
    modify: (inout [String: JSONValue]) -> Void
) throws -> JSONValue {
    guard
        let expectedRevision = record.objectValue?["schedule"]?.objectValue?["current_revision"],
        expectedRevision.intValue != nil,
        var definition = record.objectValue?["revision"]?.objectValue
    else {
        throw HTTPTransportError.invalidResponse
    }
    for field in scheduleRevisionOnlyFields {
        definition[field] = nil
    }
    modify(&definition)
    return .object(["expected_revision": expectedRevision, "definition": .object(definition)])
}

private func scheduleWebsiteAccessUpdate(
    from record: JSONValue,
    browserProfileID: UUID?
) throws -> JSONValue {
    guard
        let expectedRevision = record.objectValue?["schedule"]?.objectValue?["current_revision"],
        expectedRevision.intValue != nil,
        var definition = record.objectValue?["revision"]?.objectValue,
        let scopes = definition["requested_scopes"]?.arrayValue
    else {
        throw HTTPTransportError.invalidResponse
    }
    for field in scheduleRevisionOnlyFields {
        definition[field] = nil
    }
    var requestedScopes = scopes.filter { $0.stringValue != scheduleWebsiteReadScope }
    if browserProfileID != nil {
        requestedScopes.append(.string(scheduleWebsiteReadScope))
    }
    definition["requested_scopes"] = .array(requestedScopes)
    definition["browser_profile_id"] =
        browserProfileID.map { .string($0.uuidString.lowercased()) } ?? .null
    return .object(["expected_revision": expectedRevision, "definition": .object(definition)])
}

private func historyCompatibilityError(from error: Error) -> VeetbotAPIClientError? {
    guard case HTTPTransportError.api(let apiError) = error else { return nil }
    if apiError.statusCode == 405
        || (apiError.statusCode == 400
            && apiError.code == .malformedRequest
            && apiError.message == "The HTTP request is not supported.")
    {
        return .serverUpgradeRequired
    }
    return nil
}

/// A route the server does not mount answers 404 or 405 with no per-item
/// meaning; the caller names the error that stands for the absent feature.
func unmountedRouteError<Failure: Error>(
    from error: Error, as unavailable: Failure
) -> Failure? {
    guard case HTTPTransportError.api(let apiError) = error else { return nil }
    if apiError.statusCode == 404 || apiError.statusCode == 405 { return unavailable }
    return nil
}

/// A default-off route answers a method miss or the generic 404 "The requested
/// resource was not found."; a 404 that carries the service's own message is a
/// missing item and stays a plain API error the caller acts on by its body.
func defaultOffRouteError<Failure: Error>(
    from error: Error, as unavailable: Failure
) -> Failure? {
    guard case HTTPTransportError.api(let apiError) = error else { return nil }
    if apiError.statusCode == 405 { return unavailable }
    if apiError.statusCode == 404, apiError.message == "The requested resource was not found." {
        return unavailable
    }
    return nil
}

/// A server that predates ADR-0117 but mounts the memory read router answers a
/// write with the same envelope it uses for any unsupported request: a method
/// miss on the GET-only path is rewritten to a 400 `malformed_request` reading
/// "The HTTP request is not supported.", and the absent review route is the
/// generic 404 "The requested resource was not found." A belief that no longer
/// exists carries the service's own message, so it stays a plain API error the
/// caller acts on by its body. A bare 405 is kept for completeness.
private func memoryChangesCompatibilityError(
    from error: Error, missingRouteIsUnsupported: Bool = false
) -> VeetbotAPIClientError? {
    guard case HTTPTransportError.api(let apiError) = error else { return nil }
    if apiError.statusCode == 405 {
        return .memoryChangesUnavailable
    }
    if apiError.statusCode == 400,
        apiError.code == .malformedRequest,
        apiError.message == "The HTTP request is not supported."
    {
        return .memoryChangesUnavailable
    }
    if missingRouteIsUnsupported,
        apiError.statusCode == 404,
        apiError.message == "The requested resource was not found."
    {
        return .memoryChangesUnavailable
    }
    return nil
}

/// Percent-encode a file name for the `X-Filename` header; the server decodes UTF-8.
func encodedHeaderFilename(_ filename: String) -> String {
    var allowed = CharacterSet.alphanumerics.intersection(.init(charactersIn: "\u{0}"..."\u{7F}"))
    allowed.insert(charactersIn: "-._~")
    return filename.addingPercentEncoding(withAllowedCharacters: allowed) ?? "attachment"
}

private struct CreateSessionBody: Encodable {
    let agentID: String
    let metadata: [String: JSONValue]
    let browserProfileID: UUID?

    enum CodingKeys: String, CodingKey {
        case agentID = "agent_id"
        case metadata
        case browserProfileID = "browser_profile_id"
    }
}

private struct CreateBrowserProfileBody: Encodable {
    let allowedOrigins: [String]

    enum CodingKeys: String, CodingKey {
        case allowedOrigins = "allowed_origins"
    }
}

/// The begin body. `mode` is sent only for a device sign-in, so a remote begin
/// keeps today's bytes and stays compatible with an older server (ADR-0128).
struct BeginBrowserAuthenticationBody: Encodable {
    let loginURL: String
    let mode: BrowserAuthenticationMode

    enum CodingKeys: String, CodingKey {
        case loginURL = "login_url"
        case mode
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(loginURL, forKey: .loginURL)
        if mode == .device {
            try container.encode(mode, forKey: .mode)
        }
    }
}

private struct MessageBody: Encodable {
    let content: [ContentBlock]
    var browserProfileID: UUID? = nil
    enum CodingKeys: String, CodingKey {
        case content
        case browserProfileID = "browser_profile_id"
    }
}

private struct BrowserConnectionBody: Encodable {
    let browserProfileID: UUID
    let offerID: UUID?
    enum CodingKeys: String, CodingKey {
        case browserProfileID = "browser_profile_id"
        case offerID = "offer_id"
    }
}

private struct WebsiteOfferEnvelope: Decodable {
    let offer: WebsiteOffer?
}

private struct BrowserConnectionResult: Decodable {
    let runID: UUID?
    enum CodingKeys: String, CodingKey { case runID = "run_id" }
}

private struct InputBody: Encodable {
    let content: [ContentBlock]
    let questionID: UUID

    enum CodingKeys: String, CodingKey {
        case content
        case questionID = "question_id"
    }
}

/// `task_grant` is sent exactly with `approve_for_task` and `request_grant`
/// exactly with `approve_for_request`; each is omitted otherwise
/// (0129-design section 15, ADR-0302).
private struct ResolveApprovalBody: Encodable {
    let decision: ApprovalDecision
    let reason: String?
    let taskGrant: TaskGrantEcho?
    let requestGrant: RequestGrantEcho?

    enum CodingKeys: String, CodingKey {
        case decision, reason
        case taskGrant = "task_grant"
        case requestGrant = "request_grant"
    }
}

private struct DeviceInvocationResultBody: Encodable {
    let output: String?
    let status: DeviceInvocationResult
}

private struct DeviceMessageBody: Encodable {
    let channel: String
    let sender: String
    let body: String
    let receivedAt: Date

    enum CodingKeys: String, CodingKey {
        case channel, sender, body
        case receivedAt = "received_at"
    }
}


extension VeetbotAPIClient: NotificationSyncAPI {
    public func syncNotifications(_ request: NotificationSyncRequest) async throws -> NotificationSyncResult {
        try await transport.send(TransportRequest(
            method: .post, path: "/v1/notifications/sync",
            body: try JSONEncoder.server.encode(request), retryAttempts: 2,
            restartWindow: TransportRequest.serverRestartWindow
        ))
    }
}
