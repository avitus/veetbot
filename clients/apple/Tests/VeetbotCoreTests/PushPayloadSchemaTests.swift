import Foundation
import Testing

@testable import VeetbotCore

/// The push payload is a closed schema (docs/plan/notifications-and-devices.md,
/// docs/plan/operational-hardening.md "Alert payloads are closed"): each kind
/// has one fixed title, one exact set of identifiers and one list of statuses,
/// and only the operations kinds carry operations fields. A payload outside
/// that shape is dropped whole, so untrusted text can never reach a banner.
@Suite struct PushPayloadSchemaTests {
    private static let session = "00000000-0000-0000-0000-0000000005a1"
    private static let run = "00000000-0000-0000-0000-0000000005a2"
    private static let schedule = "00000000-0000-0000-0000-0000000005a3"
    private static let occurrence = "00000000-0000-0000-0000-0000000005a4"
    private static let call = "00000000-0000-0000-0000-0000000005a5"
    private static let invocation = "00000000-0000-0000-0000-0000000005a6"
    private static let device = "00000000-0000-0000-0000-0000000005a7"
    private static let approval = "00000000-0000-0000-0000-0000000005a8"
    private static let question = "00000000-0000-0000-0000-0000000005a9"

    /// One well-formed payload of each kind.
    private static func valid(_ kind: String) -> [String: Any] {
        var payload: [String: Any] = [
            "version": 1, "kind": kind, "notification_id": "00000000-0000-0000-0000-0000000005af",
        ]
        let fields: [String: Any]
        switch kind {
        case "approval_requested":
            fields = [
                "title": "Approval needed", "status": "WAITING_FOR_APPROVAL",
                "session_id": session, "run_id": run, "approval_id": approval,
                "tool_name": "sandbox.run_command",
            ]
        case "question_asked":
            fields = [
                "title": "The agent has a question", "status": "WAITING_FOR_USER",
                "session_id": session, "run_id": run, "question_id": question,
            ]
        case "run_failed":
            fields = ["title": "Run failed", "status": "FAILED", "session_id": session, "run_id": run]
        case "schedule_run_finished":
            fields = [
                "title": "Scheduled run finished", "status": "COMPLETED",
                "session_id": session, "run_id": run,
                "schedule_id": schedule, "occurrence_id": occurrence,
            ]
        case "schedule_occurrence_skipped":
            fields = [
                "title": "Scheduled run skipped", "status": "MISSED",
                "schedule_id": schedule, "occurrence_id": occurrence,
            ]
        case "ops_alert":
            fields = [
                "title": "Production alert", "signal": "worker_heartbeat",
                "severity": "critical", "reason_code": "heartbeat_stale", "release_id": "abc1234",
            ]
        case "ops_recovered":
            fields = [
                "title": "Production recovered", "signal": "worker_heartbeat",
                "severity": "recovered", "reason_code": "heartbeat_stale",
            ]
        case "test":
            fields = ["title": "Test notification"]
        case "device_invocation":
            fields = [
                "title": "Your device has a pending action", "status": "pending",
                "invocation_id": invocation, "device_id": device,
            ]
        case "call_finished":
            fields = ["title": "New call result", "call_id": call]
        default:
            fields = [:]
        }
        payload.merge(fields) { _, new in new }
        return payload
    }

    private static func accepted(_ payload: [String: Any]) -> NotificationPushPayload? {
        NotificationPushPayload(userInfo: ["veetbot": payload])
    }

    private static func changing(_ kind: String, _ change: (inout [String: Any]) -> Void) -> [String: Any] {
        var payload = valid(kind)
        change(&payload)
        return payload
    }

    @Test(arguments: NotificationKind.allCases)
    func theDocumentedShapeOfEveryKindIsAccepted(kind: NotificationKind) throws {
        let payload = try #require(Self.accepted(Self.valid(kind.rawValue)))

        #expect(payload.kind == kind)
        #expect(payload.version == 1)
    }

    @Test(arguments: NotificationKind.allCases)
    func aTitleOtherThanTheKindsFixedTitleIsRefused(kind: NotificationKind) {
        let retitled = Self.changing(kind.rawValue) { $0["title"] = "Your bank account needs attention" }

        #expect(Self.accepted(retitled) == nil)
    }

    @Test(arguments: NotificationKind.allCases)
    func aStatusOutsideTheKindsListIsRefused(kind: NotificationKind) {
        let restated = Self.changing(kind.rawValue) { $0["status"] = "ANYTHING_ELSE" }

        #expect(Self.accepted(restated) == nil)
    }

    /// The identifier set is exact: one too many is refused as firmly as one too few.
    @Test(arguments: NotificationKind.allCases)
    func anIdentifierTheKindDoesNotCarryIsRefused(kind: NotificationKind) {
        let extra = kind == .callFinished ? "device_id" : "call_id"
        let widened = Self.changing(kind.rawValue) { $0[extra] = Self.call }

        #expect(Self.accepted(widened) == nil)
    }

    @Test(arguments: [
        ("schedule_run_finished", "occurrence_id"),
        ("schedule_run_finished", "session_id"),
        ("schedule_occurrence_skipped", "schedule_id"),
        ("device_invocation", "device_id"),
        ("call_finished", "call_id"),
        ("run_failed", "run_id"),
        ("question_asked", "question_id"),
    ])
    func aMissingRequiredIdentifierIsRefused(kind: String, identifier: String) {
        let narrowed = Self.changing(kind) { $0.removeValue(forKey: identifier) }

        #expect(Self.accepted(narrowed) == nil)
    }

    @Test(arguments: ["COMPLETED", "FAILED", "CANCELLED"])
    func aFinishedScheduledRunMayReportEachTerminalStatus(status: String) {
        #expect(Self.accepted(Self.changing("schedule_run_finished") { $0["status"] = status })?.status == status)
    }

    @Test(arguments: ["MISSED", "SKIPPED_OVERLAP", "AUTHORIZATION_FAILED", "CONFIGURATION_FAILED"])
    func aSkippedOccurrenceMayReportEachSkipReason(status: String) {
        #expect(
            Self.accepted(Self.changing("schedule_occurrence_skipped") { $0["status"] = status })?.status == status
        )
    }

    @Test
    func anAlertAndARecoveryAreToldApartBySeverity() {
        #expect(Self.accepted(Self.changing("ops_alert") { $0["severity"] = "recovered" }) == nil)
        #expect(Self.accepted(Self.changing("ops_recovered") { $0["severity"] = "critical" }) == nil)
        #expect(Self.accepted(Self.changing("ops_alert") { $0["severity"] = "warning" })?.severity == "warning")
    }

    @Test(arguments: ["ops_alert", "ops_recovered"], ["signal", "severity", "reason_code"])
    func anOperationsPayloadNeedsItsSignalSeverityAndReason(kind: String, field: String) {
        #expect(Self.accepted(Self.changing(kind) { $0.removeValue(forKey: field) }) == nil)
    }

    @Test(arguments: ["ops_alert", "ops_recovered", "test", "call_finished"])
    func onlyRunNotificationsMayNameATool(kind: String) {
        #expect(Self.accepted(Self.changing(kind) { $0["tool_name"] = "sandbox.run_command" }) == nil)
    }

    @Test(
        arguments: [
            "approval_requested", "question_asked", "run_failed", "schedule_run_finished",
            "schedule_occurrence_skipped", "test", "device_invocation", "call_finished",
        ],
        ["signal", "severity", "reason_code", "release_id"]
    )
    func operationsFieldsAreRefusedOutsideTheOperationsKinds(kind: String, field: String) {
        #expect(Self.accepted(Self.changing(kind) { $0[field] = "worker_heartbeat" }) == nil)
    }

    @Test
    func anUnknownKindVersionOrFieldIsRefused() {
        #expect(Self.accepted(Self.changing("test") { $0["kind"] = "marketing" }) == nil)
        #expect(Self.accepted(Self.changing("test") { $0["version"] = 2 }) == nil)
        #expect(Self.accepted(Self.changing("test") { $0["version"] = "1" }) == nil)
        #expect(Self.accepted(Self.changing("test") { $0["body"] = "Free text must never be shown" }) == nil)
        #expect(Self.accepted(Self.changing("test") { $0.removeValue(forKey: "notification_id") }) == nil)
        #expect(Self.accepted(Self.changing("run_failed") { $0["run_id"] = "not-a-uuid" }) == nil)
        #expect(NotificationPushPayload(userInfo: ["aps": ["alert": "Test notification"]]) == nil)
        #expect(NotificationPushPayload(userInfo: ["veetbot": "Test notification"]) == nil)
    }
}
