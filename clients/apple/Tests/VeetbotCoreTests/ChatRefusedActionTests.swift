import Foundation
import Testing

@testable import VeetbotCore

/// What the open conversation shows when the server refuses what the owner
/// just asked for: a decision another device made first, a decision that was
/// saved but whose progress cannot be read, a Stop that did not take, and a
/// message sent to a conversation another device is already using
/// (docs/plan/http-api-and-streaming.md: approval resolution is
/// first-decision-wins, and a session runs one run at a time).
@Suite(.serialized) @MainActor struct ChatRefusedActionTests {
    nonisolated private static let sessionID = UUID(uuidString: "6a1c3f0e-2b4d-4c8e-9f10-000000000001")!
    nonisolated private static let runID = "6A1C3F0E-2B4D-4C8E-9F10-000000000002"
    nonisolated private static let eventsRoute = "GET veetbot.test /v1/runs/\(runID)/events"
    nonisolated private static let cancelRoute = "POST veetbot.test /v1/runs/\(runID)/cancel"
    nonisolated private static let messagesRoute =
        "POST veetbot.test /v1/sessions/\(sessionID.uuidString)/messages"

    private final class Flag: @unchecked Sendable {
        private let lock = NSLock()
        private var stored = false

        var value: Bool {
            get { lock.withLock { stored } }
            set { lock.withLock { stored = newValue } }
        }
    }

    nonisolated private static func route(_ request: URLRequest) -> String {
        "\(request.httpMethod ?? "") \(request.url?.host ?? "") \(request.url?.path ?? "")"
    }

    nonisolated private static func refusal(_ message: String, reason: String? = nil, runID: String? = nil) -> String {
        var details: [String: String] = [:]
        if let reason { details["reason"] = reason }
        if let runID { details["run_id"] = runID }
        let encoded = String(decoding: try! JSONSerialization.data(withJSONObject: details), as: UTF8.self)
        return #"{"error":{"code":"conflict","message":"\#(message)","details":\#(encoded),"request_id":"refused"}}"#
    }

    nonisolated private static func runBody(status: String) -> String {
        #"{"id":"\#(runID)","session_id":"\#(sessionID.uuidString)","parent_run_id":null,"status":"\#(status)","step_count":1,"model_call_count":1,"tool_call_count":0,"usage":{"input_tokens":1,"output_tokens":1,"cost_usd":"0"},"limits":{"max_steps":8,"deadline_at":null,"max_cost_usd":null},"failure":null,"cancel_requested_at":null,"created_at":"2026-09-25T18:00:00Z","updated_at":"2026-09-25T18:01:00Z"}"#
    }

    /// The conversation the tests open, with or without a run in progress.
    nonisolated private static func conversationRoutes(
        _ request: URLRequest, runStatus: String?
    ) -> (Int, String)? {
        let activeRun = runStatus.map { _ in #""\#(runID)""# } ?? "null"
        switch route(request) {
        case "GET veetbot.test /v1/sessions/\(sessionID.uuidString)":
            return (200, #"{"id":"\#(sessionID.uuidString)","status":"ACTIVE","agent_id":"general","agent_version":"1","title":"Lesson","metadata":{},"created_at":"2026-09-25T18:00:00Z","updated_at":"2026-09-25T18:00:00Z","active_run_id":\#(activeRun),"last_run_id":\#(activeRun)}"#)
        case "GET veetbot.test /v1/sessions/\(sessionID.uuidString)/messages":
            return (200, #"{"items":[],"next_cursor":null}"#)
        case eventsRoute:
            return (200, "")
        default:
            return nil
        }
    }

    nonisolated private static func approvalObject() throws -> [String: Any] {
        var approval = try WireModelsTests.contractExample("approval_views", "offered", key: "approval")
        approval["session_id"] = sessionID.uuidString.lowercased()
        approval["run_id"] = runID
        return approval
    }

    nonisolated private static func pendingApprovals() throws -> String {
        let body = try JSONSerialization.data(
            withJSONObject: ["items": [try approvalObject()], "next_cursor": NSNull()]
        )
        return String(decoding: body, as: UTF8.self)
    }

    nonisolated private static func resolvedApproval(_ decision: String) throws -> String {
        var approval = try approvalObject()
        approval["status"] = decision == "deny" ? "DENIED" : "APPROVED"
        approval["decision"] = decision
        approval["resolved_at"] = "2026-09-25T18:00:30Z"
        approval["resolved_by"] = "owner"
        return String(decoding: try JSONSerialization.data(withJSONObject: approval), as: UTF8.self)
    }

    private func openedModel(_ server: DeviceFlowServer) async throws -> ChatViewModel {
        let suiteName = "com.veetbot.tests.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suiteName))
        defaults.removePersistentDomain(forName: suiteName)
        let model = ChatViewModel(
            tokenStore: InMemoryTokenStore(),
            configurationStore: ConnectionConfigurationStore(defaults: defaults),
            historyStore: VolatileSessionHistoryStore(),
            urlSession: URLSession(configuration: server.configuration(base: .ephemeral))
        )
        #expect(await model.configure(baseURLString: "https://veetbot.test", token: "test-token"))
        await model.openSharedSession(Self.sessionID)
        #expect(model.selectedSessionID == Self.sessionID)
        return model
    }

    private func pendingCard(on model: ChatViewModel) async throws -> ApprovalView {
        for _ in 0..<200 where !model.runState.approvals.contains(where: { $0.status.isPending }) {
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        return try #require(model.runState.approvals.first { $0.status.isPending })
    }

    /// First decision wins. The owner's later tap must not look as if it
    /// decided anything: the card shows what was decided and says so.
    @Test
    func aDecisionAnotherDeviceMadeFirstIsShownInsteadOfThisOne() async throws {
        let server = DeviceFlowServer { request in
            let path = request.url?.path ?? ""
            if request.httpMethod == "POST", path.hasSuffix("/resolve") {
                return (409, Self.refusal("approval already resolved", reason: "approval_already_resolved"))
            }
            if request.httpMethod == "GET", path.hasPrefix("/v1/approvals/") {
                return (200, try Self.resolvedApproval("approve_once"))
            }
            switch Self.route(request) {
            case "GET veetbot.test /v1/approvals":
                return (200, try Self.pendingApprovals())
            case "GET veetbot.test /v1/runs/\(Self.runID)":
                return (200, Self.runBody(status: "WAITING_FOR_APPROVAL"))
            default:
                return Self.conversationRoutes(request, runStatus: "WAITING_FOR_APPROVAL")
            }
        }
        let stream = server.hold(Self.eventsRoute)
        defer { stream.open() }
        let model = try await openedModel(server)
        let card = try await pendingCard(on: model)

        await model.resolveApproval(card, decision: .deny)

        #expect(model.errorMessage == "This approval was already resolved; the first decision is shown.")
        let shown = try #require(model.runState.approvals.first { $0.id == card.id })
        #expect(!shown.status.isPending)
        #expect(shown.decision == .approveOnce)
        #expect(model.approvalsInFlight[card.id] == nil)
    }

    /// The decision reached the server; only the follow-up read failed. Saying
    /// the decision failed would invite a second, conflicting tap.
    @Test
    func aSavedDecisionWhoseProgressCannotBeReadSaysTheDecisionWasSaved() async throws {
        let decided = Flag()
        let server = DeviceFlowServer { request in
            let path = request.url?.path ?? ""
            if request.httpMethod == "POST", path.hasSuffix("/resolve") {
                decided.value = true
                return (200, try Self.resolvedApproval("approve_once"))
            }
            switch Self.route(request) {
            case "GET veetbot.test /v1/approvals":
                return (200, decided.value ? #"{"items":[],"next_cursor":null}"# : try Self.pendingApprovals())
            case "GET veetbot.test /v1/runs/\(Self.runID)":
                return decided.value
                    ? (400, Self.refusal("the run could not be read"))
                    : (200, Self.runBody(status: "WAITING_FOR_APPROVAL"))
            default:
                return Self.conversationRoutes(request, runStatus: "WAITING_FOR_APPROVAL")
            }
        }
        let stream = server.hold(Self.eventsRoute)
        defer { stream.open() }
        let model = try await openedModel(server)
        let card = try await pendingCard(on: model)

        await model.resolveApproval(card, decision: .approveOnce)

        #expect(
            model.errorMessage
                == "Your decision was saved, but progress could not be refreshed. Reopen the conversation to check the result."
        )
        let shown = try #require(model.runState.approvals.first { $0.id == card.id })
        #expect(!shown.status.isPending)
        #expect(server.routes.filter { $0.hasSuffix("/resolve") }.count == 1)
    }

    /// A Stop the server refuses leaves the run working, and says why.
    @Test
    func aStopTheServerRefusesLeavesTheRunWorkingAndSaysWhy() async throws {
        let stopped = Flag()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case Self.cancelRoute:
                return stopped.value
                    ? (200, Self.runBody(status: "CANCELLED"))
                    : (409, Self.refusal("The run is finishing and can no longer be stopped."))
            case "GET veetbot.test /v1/approvals":
                return (200, #"{"items":[],"next_cursor":null}"#)
            case "GET veetbot.test /v1/runs/\(Self.runID)":
                return (200, Self.runBody(status: "RUNNING"))
            default:
                return Self.conversationRoutes(request, runStatus: "RUNNING")
            }
        }
        let stream = server.hold(Self.eventsRoute)
        defer { stream.open() }
        let model = try await openedModel(server)
        #expect(model.runState.isRunActive)

        await model.cancelActiveRun()

        #expect(model.errorMessage == "The run is finishing and can no longer be stopped.")
        #expect(model.runState.isRunActive)
        #expect(model.runState.runStatus == .running)

        stopped.value = true
        await model.cancelActiveRun()

        #expect(model.runState.runStatus == .cancelled)
        #expect(!model.runState.isRunActive)
        #expect(server.routes.filter { $0 == Self.cancelRoute }.count == 2)
    }

    /// Another device started a run in this conversation. The message is not
    /// sent, the unsent bubble goes, and this device follows the run that is
    /// actually working instead of showing an idle conversation.
    @Test
    func aMessageToAConversationAnotherDeviceIsUsingAttachesToItsRun() async throws {
        let busy = Flag()
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case Self.messagesRoute:
                busy.value = true
                return (
                    409,
                    Self.refusal(
                        "The session already has an active run.", reason: "active_run_exists", runID: Self.runID
                    )
                )
            case "GET veetbot.test /v1/approvals":
                return (200, #"{"items":[],"next_cursor":null}"#)
            case "GET veetbot.test /v1/runs/\(Self.runID)":
                return (200, Self.runBody(status: "RUNNING"))
            default:
                return Self.conversationRoutes(request, runStatus: busy.value ? "RUNNING" : nil)
            }
        }
        let stream = server.hold(Self.eventsRoute)
        defer { stream.open() }
        let model = try await openedModel(server)
        #expect(!model.runState.isRunActive)

        let sent = await model.send("Is the report ready?")

        #expect(!sent)
        #expect(model.errorMessage == "This session is busy; attached to its active run.")
        #expect(model.runState.activeRunID == UUID(uuidString: Self.runID))
        #expect(model.runState.isRunActive)
        #expect(!model.runState.timeline.contains { $0.text == "Is the report ready?" })
        #expect(server.routes.filter { $0 == Self.messagesRoute }.count == 1)
    }

    /// The same refusal when the busy run cannot be read: the owner is told
    /// why, and nothing claims to be working.
    @Test
    func aBusyConversationWhoseRunCannotBeReadReportsThatFailure() async throws {
        let server = DeviceFlowServer { request in
            switch Self.route(request) {
            case Self.messagesRoute:
                return (
                    409,
                    Self.refusal(
                        "The session already has an active run.", reason: "active_run_exists", runID: Self.runID
                    )
                )
            case "GET veetbot.test /v1/approvals":
                return (200, #"{"items":[],"next_cursor":null}"#)
            case "GET veetbot.test /v1/runs/\(Self.runID)":
                return (400, Self.refusal("the run could not be read"))
            default:
                return Self.conversationRoutes(request, runStatus: nil)
            }
        }
        let model = try await openedModel(server)

        let sent = await model.send("Is the report ready?")

        #expect(!sent)
        #expect(model.errorMessage == "the run could not be read")
        #expect(!model.runState.isRunActive)
        #expect(!model.runState.timeline.contains { $0.text == "Is the report ready?" })
    }
}
