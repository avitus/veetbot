import Foundation
import Testing

@testable import VeetbotCore

/// The Subscriptions census pages by cursor behind More senders. A page that
/// failed, and a census read back after an action, must both leave the button
/// able to fetch the next page.
@MainActor
@Suite struct EmailSubscriptionPagingRecoveryTests {
    private static let digest = String(repeating: "b2", count: 32)
    private static let firstPage = "GET /v1/email/subscriptions?limit=50"
    private static let secondPage = "GET /v1/email/subscriptions?limit=50&cursor=page-2"

    private func id(_ index: Int) -> String { String(String(format: "%064d", index).suffix(64)) }

    private func row(_ index: Int) -> String {
        """
        {"id":"\(id(index))","account_id":"personal","display_name":"Example News",\
        "address":"news@example.com","list_id":"news.example.com","thread_count":12,\
        "thread_count_overflow":false,"first_seen_at":"2026-07-01T00:00:00Z",\
        "last_received_at":"2026-09-18T00:00:00Z","mechanism":"one_click","verified":true,\
        "link_only":false,"destination":"news.example.com","mailto":null,\
        "evidence_digest":"\(Self.digest)","state":"active","protected":false,\
        "protected_reason":null,"requested_at":null,"operation":null,"revision":3}
        """
    }

    private func page(_ index: Int, cursor: String?) -> String {
        "{\"items\":[\(row(index))],\"next_cursor\":\(cursor.map { "\"\($0)\"" } ?? "null")}"
    }

    private final class Flag: @unchecked Sendable {
        private let lock = NSLock()
        private var value: Bool
        init(_ value: Bool) { self.value = value }
        var isSet: Bool { lock.withLock { value } }
        func set(_ next: Bool) { lock.withLock { value = next } }
    }

    private func makeModel(secondPageFails: Flag) throws -> (EmailSubscriptionsViewModel, RecoveryServer) {
        let first = page(1, cursor: "page-2")
        let second = page(2, cursor: nil)
        let server = RecoveryServer { request in
            if request.httpMethod == "POST" {
                return (200, """
                    {"operation_id":"00000000-0000-0000-0000-000000000e01",\
                    "run_id":"00000000-0000-0000-0000-000000000e02","status":"COMPLETED","replayed":false}
                    """)
            }
            guard request.url?.query?.contains("cursor=page-2") == true else { return (200, first) }
            return secondPageFails.isSet
                ? (500, RecoveryServer.envelope(code: "internal_error", message: "The census is busy."))
                : (200, second)
        }
        let client = try server.client()
        return (EmailSubscriptionsViewModel(makeAPIClient: { client }, statusBackoff: { _ in }), server)
    }

    @Test
    func aPageThatFailedIsAskedForAgain() async throws {
        let fails = Flag(true)
        let (model, server) = try makeModel(secondPageFails: fails)
        defer { model.resetConnection() }
        await model.reload()
        await model.loadMore()
        #expect(model.items.map(\.id) == [id(1)])
        #expect(model.hasMore)
        #expect(model.errorMessage == "The census is busy.")

        fails.set(false)
        await model.loadMore()

        #expect(model.items.map(\.id) == [id(1), id(2)])
        #expect(!model.hasMore)
        #expect(model.errorMessage == nil)
        #expect(server.requestCount(Self.secondPage) == 2)
    }

    @Test
    func theCensusReadBackAfterAnActionStillPages() async throws {
        let (model, server) = try makeModel(secondPageFails: Flag(false))
        defer { model.resetConnection() }
        await model.reload()
        await model.loadMore()
        #expect(model.items.map(\.id) == [id(1), id(2)])

        // Settling a report reads the first page back.
        let reported = try #require(model.items.first)
        await model.report(reported, spam: true)
        #expect(model.items.map(\.id) == [id(1)])
        #expect(model.hasMore)

        await model.loadMore()

        #expect(model.items.map(\.id) == [id(1), id(2)])
        #expect(server.requestCount(Self.firstPage) == 2)
        #expect(server.requestCount(Self.secondPage) == 2)
    }
}
