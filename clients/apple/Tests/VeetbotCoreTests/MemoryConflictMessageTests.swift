import Foundation
import Testing

@testable import VeetbotCore

/// A memory that changed on the server refuses the owner's correction or
/// review with 409. The list is read again, and the owner is told why their
/// change did not land rather than left with a silently refreshed list.
@MainActor
@Suite struct MemoryConflictMessageTests {
    private static let conflictMessage = "This memory changed on the server. The list has been refreshed."
    private let memoryID = UUID(uuidString: "00000000-0000-0000-0000-000000000c01")!
    private let sessionID = UUID(uuidString: "00000000-0000-0000-0000-000000000c02")!

    private var memoryJSON: String {
        """
        {"id":"\(memoryID.uuidString)","subject":"the user","statement":"The user prefers dark mode.","belief_type":"preference","claim_kind":"preference","derivation":"direct","longevity":"durable","status":"active","polarity":"assert","scope":"session","portability":"portable","authority":"user","sensitivity":"restricted","confidence":0.87,"corroboration_count":3,"flagged_for_review":false,"conflicts_with":[],"superseded_by":null,"source_session_id":"\(sessionID.uuidString)","source_event_ids":[10,11],"formation_run_id":"00000000-0000-0000-0000-000000000900","consolidation_policy_version":"formation@1","origin_scopes":["session"],"valid_from":"2026-08-01T00:00:00Z","valid_to":null,"expires_at":null,"last_evidence_at":"2026-08-15T00:00:00Z","last_used_at":null,"last_reinforced_at":"2026-08-15T00:00:00Z","created_at":"2026-07-01T00:00:00Z","updated_at":"2026-08-20T00:00:00Z"}
        """
    }

    private final class Flag: @unchecked Sendable {
        private let lock = NSLock()
        private var value = false
        var isSet: Bool { lock.withLock { value } }
        func set() { lock.withLock { value = true } }
    }

    private func makeModel(listFails: Flag = Flag()) throws -> (MemoryViewModel, RecoveryServer) {
        let list = "{\"items\":[\(memoryJSON)],\"next_cursor\":null}"
        let server = RecoveryServer { request in
            if request.httpMethod == "POST" {
                return (409, RecoveryServer.envelope(code: "conflict", message: "The memory changed."))
            }
            if listFails.isSet, request.url?.path == "/v1/memories" {
                return (500, RecoveryServer.envelope(code: "internal_error", message: "The list is unavailable."))
            }
            return (200, list)
        }
        let client = try server.client()
        let model = MemoryViewModel(
            makeAPIClient: { client },
            toasts: ToastCenter(sleep: { _ in try await Task.sleep(nanoseconds: .max) })
        )
        return (model, server)
    }

    @Test
    func aCorrectionTheServerRefusesAsStaleSaysSoAfterTheRefresh() async throws {
        let (model, _) = try makeModel()
        await model.reload()
        let memory = try #require(model.items.first)

        #expect(await model.correct(memory, wording: "The user prefers light mode.") == nil)

        #expect(model.errorMessage == Self.conflictMessage)
        #expect(model.items.map(\.id) == [memoryID])
        #expect(!model.isLoading)
    }

    @Test
    func aRefreshThatFailsAfterAConflictReportsItsOwnFailure() async throws {
        let listFails = Flag()
        let (model, _) = try makeModel(listFails: listFails)
        await model.reload()
        let memory = try #require(model.items.first)
        listFails.set()

        #expect(await model.correct(memory, wording: "The user prefers light mode.") == nil)

        #expect(model.errorMessage == "The list is unavailable.")
    }
}
