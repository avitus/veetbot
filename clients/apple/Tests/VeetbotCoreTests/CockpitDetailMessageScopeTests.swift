import Foundation
import Testing

@testable import VeetbotCore

/// The Cockpit detail panel shows one widget's outcome and failure lines. They
/// belong to the widget that produced them: closing the panel or opening
/// another widget drops them, and a widget whose details could not be read is
/// read again when it is reopened.
@MainActor
@Suite struct CockpitDetailMessageScopeTests {
    private final class Client: CockpitBoardClient, @unchecked Sendable {
        private let lock = NSLock()
        private var failing: Set<String>
        init(failing: Set<String>) { self.failing = failing }
        func recover(_ slug: String) { lock.withLock { _ = failing.remove(slug) } }

        func cockpitWidget(_ slug: String) async throws -> CockpitWidgetDetail {
            if lock.withLock({ failing.contains(slug) }) {
                throw HTTPTransportError.api(APIError(
                    code: .unknown("internal_error"), message: "The widget could not be read.",
                    requestID: "r", statusCode: 500
                ))
            }
            return try JSONDecoder.server.decode(CockpitWidgetDetail.self, from: Data("""
                {"slug": "\(slug)", "state": "active", "live_revision_id": null, "settings_schema": null,
                 "settings": {}, "revisions": [], "import_failures": []}
                """.utf8))
        }

        func deleteCockpitWidget(_ slug: String) async throws -> CockpitChange {
            CockpitChange(slug: slug, operation: "delete", state: "queued", revisionID: nil, diagnostics: [])
        }

        func cockpitSnapshot() async throws -> CockpitSnapshot { throw URLError(.badServerResponse) }
        func cockpitEvents(after cursor: Int?) -> AsyncThrowingStream<SSEFrame, Error> {
            AsyncThrowingStream { $0.finish() }
        }
        func cockpitAsset(_ digest: String) async throws -> CockpitAssetData {
            CockpitAssetData(content: Data(), contentType: "text/plain")
        }
        func putCockpitSettings(_ slug: String, values: [String: JSONValue]) async throws {}
        func putCockpitLayout(
            _ deviceClass: CockpitDeviceClass, placements: [CockpitPlacement], expectedRevision: Int?
        ) async throws -> CockpitLayout {
            CockpitLayout(revision: (expectedRevision ?? 0) + 1, placements: placements)
        }
        func revertCockpitWidget(_ slug: String, to revision: UUID) async throws -> CockpitChange {
            CockpitChange(slug: slug, operation: "write", state: "pending_commit", revisionID: revision, diagnostics: [])
        }
        func restoreCockpitWidget(_ slug: String) async throws -> CockpitChange {
            CockpitChange(slug: slug, operation: "write", state: "queued", revisionID: nil, diagnostics: [])
        }
        func reportCockpitFailure(_ slug: String, revision: UUID, code: CockpitFailureCode) async throws {}
        func refreshCockpit() async throws {}
    }

    private func makeBoard(failing: Set<String> = []) -> (CockpitViewModel, Client) {
        let client = Client(failing: failing)
        return (CockpitViewModel(makeClient: { client }), client)
    }

    @Test
    func aFailedReadIsForgottenWhenThePanelCloses() async {
        let (board, _) = makeBoard(failing: ["weather"])
        await board.openDetail("weather")
        #expect(board.errorMessage == "The widget could not be read.")
        #expect(board.detail == nil)

        board.closeDetail()

        #expect(board.errorMessage == nil)
        #expect(board.selectedSlug == nil)
    }

    @Test
    func aWidgetWhoseReadFailedIsReadAgainWhenReopened() async {
        let (board, client) = makeBoard(failing: ["weather"])
        await board.openDetail("weather")
        #expect(board.errorMessage != nil)

        client.recover("weather")
        await board.openDetail("weather")

        #expect(board.detail?.slug == "weather")
        #expect(board.errorMessage == nil)
    }

    @Test
    func oneWidgetsOutcomeIsNotShownInTheNextWidgetsPanel() async {
        let (board, _) = makeBoard()
        await board.openDetail("weather")
        await board.delete("weather")
        let outcome = board.actionMessage
        #expect(outcome != nil)
        // The widget's own panel keeps what its action said.
        await board.openDetail("weather")
        #expect(board.actionMessage == outcome)

        await board.openDetail("clock")

        #expect(board.detail?.slug == "clock")
        #expect(board.actionMessage == nil)
        #expect(board.errorMessage == nil)
    }
}
