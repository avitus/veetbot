import Foundation
import Testing

@testable import VeetbotCore

/// What People shows when the server refuses or cannot be reached. The browser
/// picks its lock icon, its "Refresh people" or "Retry" button and whether to
/// show the controls from `availability`; the profile must not resend a write
/// the server refused as stale (docs/plan/people-and-relationships.md,
/// optimistic concurrency on every People write).
@Suite @MainActor struct PeopleFailureStateTests {
    private nonisolated static func refusal(_ message: String) -> String {
        #"{"error":{"code":"conflict","message":"\#(message)","details":{},"request_id":"people-failure"}}"#
    }

    private nonisolated static func person(_ id: UUID, revision: Int = 1) -> String {
        #"{"id":"\#(id)","revision":\#(revision),"display_name":"Maya","state":"active","pinned":false,"sensitivity":"sensitive","support_ids":[]}"#
    }

    private nonisolated static func profile(_ id: UUID, revision: Int = 1) -> String {
        #"{"person":\#(person(id, revision: revision)),"aliases":[],"relationships":[],"history":[],"commitments":[],"facts":[],"fact_revisions":{},"truncated":false,"coverage":"Recorded evidence only"}"#
    }

    private nonisolated static func cursor(of request: URLRequest) -> String? {
        URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?
            .queryItems?.first { $0.name == "cursor" }?.value
    }

    /// Thread-safe notes a stubbed server keeps about the requests it saw.
    private final class Log: @unchecked Sendable {
        private let lock = NSLock()
        private var entries: [String] = []

        var all: [String] { lock.withLock { entries } }

        @discardableResult
        func add(_ entry: String) -> Int {
            lock.withLock {
                entries.append(entry)
                return entries.count
            }
        }
    }

    @Test(arguments: [
        (404, PeopleAvailability.disabled, "People is not enabled on this server."),
        (405, .disabled, "People is not enabled on this server."),
        (403, .denied, "the server said no"),
        (409, .changed, "People changed on another device. Refresh to review the latest version."),
        (422, .failed, "the server said no"),
    ])
    func aRefusedDirectoryReadSaysWhatKindOfRefusalItWas(
        status: Int, availability: PeopleAvailability, message: String
    ) async throws {
        let client = try makePeopleClient { _ in (status, Self.refusal("the server said no")) }
        let model = PeopleViewModel(makeAPIClient: { client })

        await model.reload()

        #expect(model.availability == availability)
        #expect(model.errorMessage == message)
        #expect(model.items.isEmpty)
        #expect(!model.isLoading)
    }

    @Test
    func anUnreachableServerIsAFailureThatRetryRecoversFrom() async throws {
        let id = UUID()
        let requests = Log()
        let client = try makePeopleClient { _ in
            if requests.add("list") == 1 { throw URLError(.notConnectedToInternet) }
            return (200, "{\"items\":[\(Self.person(id))],\"next_cursor\":null}")
        }
        let model = PeopleViewModel(makeAPIClient: { client })

        await model.reload()

        #expect(model.availability == .failed)
        #expect(model.errorMessage?.isEmpty == false)
        #expect(model.items.isEmpty)

        await model.retry()

        #expect(model.availability == .available)
        #expect(model.errorMessage == nil)
        #expect(model.items.map(\.id) == [id])
    }

    @Test
    func withoutAConnectionTheDirectoryAsksForOne() async {
        let model = PeopleViewModel(makeAPIClient: { nil })

        await model.reload()

        #expect(model.availability == .failed)
        #expect(model.errorMessage == "Configure a Veetbot server connection first.")
    }

    /// A page refused because People changed is stale from its first row, so
    /// Retry reads the directory again instead of asking for the same page.
    @Test
    func aDirectoryThatChangedWhilePagingIsReadAgainFromTheStart() async throws {
        let first = UUID(), second = UUID()
        let cursors = Log()
        let client = try makePeopleClient { request in
            let cursor = Self.cursor(of: request)
            let attempt = cursors.add(cursor ?? "start")
            if cursor == "page2" { return (409, Self.refusal("changed")) }
            return attempt == 1
                ? (200, "{\"items\":[\(Self.person(first))],\"next_cursor\":\"page2\"}")
                : (200, "{\"items\":[\(Self.person(second))],\"next_cursor\":null}")
        }
        let model = PeopleViewModel(makeAPIClient: { client })
        await model.reload()

        await model.loadMore()

        #expect(model.availability == .changed)
        #expect(model.items.map(\.id) == [first])

        await model.retry()

        #expect(cursors.all == ["start", "page2", "start"])
        #expect(model.availability == .available)
        #expect(model.errorMessage == nil)
        #expect(model.items.map(\.id) == [second])
    }

    /// The server refused the write because the person moved on. The change is
    /// dropped, not offered for a blind retry, and nothing more is written
    /// until the owner has seen the current person.
    @Test
    func aStaleProfileWriteIsDroppedAndBlocksWritesUntilTheOwnerRefreshes() async throws {
        let id = UUID(), sessionID = UUID()
        let writes = Log()
        let reads = Log()
        let client = try makePeopleClient { request in
            if request.httpMethod == "PATCH" {
                let key = request.value(forHTTPHeaderField: "Idempotency-Key") ?? ""
                return writes.add(key) == 1
                    ? (409, Self.refusal("revision is stale"))
                    : (200, Self.person(id, revision: 3))
            }
            return (200, Self.profile(id, revision: reads.add("read") == 1 ? 1 : 2))
        }
        let model = PeopleDetailViewModel(personID: id, makeAPIClient: { client })
        await model.reload()

        await model.saveName("Maya Smith", sessionID: sessionID)

        #expect(model.requiresRefresh)
        #expect(!model.canRetrySave)
        #expect(!model.isSaving)
        #expect(model.errorMessage == "This person changed. Refresh and review your change before saving again.")

        await model.retrySave()
        await model.saveName("Maya Smith", sessionID: sessionID)
        #expect(writes.all.count == 1, "no write may follow a stale refusal before a refresh")

        await model.reload()
        #expect(!model.requiresRefresh)
        #expect(model.errorMessage == nil)
        #expect(model.profile?.person.revision == 2)

        await model.saveName("Maya Smith", sessionID: sessionID)
        #expect(writes.all.count == 2)
        #expect(Set(writes.all).count == 2, "the reviewed change is a new write, not a replay")
        #expect(model.errorMessage == nil)
    }

    /// A refusal that repeating cannot change is reported once and not offered
    /// for retry; the owner can correct the change and save again.
    @Test(arguments: [403, 422])
    func aRefusedProfileWriteIsNotOfferedForRetry(status: Int) async throws {
        let id = UUID(), sessionID = UUID()
        let writes = Log()
        let client = try makePeopleClient { request in
            if request.httpMethod == "PATCH" {
                return writes.add("write") == 1
                    ? (status, Self.refusal("that name is not allowed"))
                    : (200, Self.person(id, revision: 2))
            }
            return (200, Self.profile(id))
        }
        let model = PeopleDetailViewModel(personID: id, makeAPIClient: { client })
        await model.reload()

        await model.saveName("Maya Smith", sessionID: sessionID)

        #expect(model.errorMessage == "that name is not allowed")
        #expect(!model.canRetrySave)
        #expect(!model.requiresRefresh)

        await model.retrySave()
        #expect(writes.all.count == 1)

        await model.saveName("Maya S.", sessionID: sessionID)
        #expect(writes.all.count == 2)
        #expect(model.errorMessage == nil)
    }

    @Test
    func aProfileThatCannotBeReadKeepsTheErrorAndLoadsOnTheNextTry() async throws {
        let id = UUID()
        let reads = Log()
        let client = try makePeopleClient { _ in
            if reads.add("read") == 1 { throw URLError(.timedOut) }
            return (200, Self.profile(id))
        }
        let model = PeopleDetailViewModel(personID: id, makeAPIClient: { client })

        await model.reload()

        #expect(model.profile == nil)
        #expect(model.errorMessage?.isEmpty == false)
        #expect(!model.isLoading)

        await model.reload()

        #expect(model.profile?.person.id == id)
        #expect(model.errorMessage == nil)
    }
}
