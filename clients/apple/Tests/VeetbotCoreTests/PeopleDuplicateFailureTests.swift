import Foundation
import Testing

@testable import VeetbotCore

/// Possible duplicates (ADR-0125). A failed read is not "no duplicates", and a
/// failed answer is stated after the pairs are read again.
@MainActor
@Suite struct PeopleDuplicateFailureTests {
    private static let emptyPage = #"{"items":[],"next_cursor":null}"#
    private let sourceID = UUID(uuidString: "00000000-0000-0000-0000-000000000d01")!
    private let targetID = UUID(uuidString: "00000000-0000-0000-0000-000000000d02")!
    private let suggestionID = UUID(uuidString: "00000000-0000-0000-0000-000000000d03")!
    private let sessionID = UUID(uuidString: "00000000-0000-0000-0000-000000000d04")!

    private func person(_ id: UUID) -> String {
        "{\"id\":\"\(id)\",\"revision\":1,\"display_name\":\"Maya\",\"state\":\"active\",\"pinned\":false,\"sensitivity\":\"sensitive\",\"support_ids\":[]}"
    }

    private var suggestionPage: String {
        "{\"items\":[{\"id\":\"\(suggestionID)\",\"revision\":1,\"source\":\(person(sourceID)),\"target\":\(person(targetID)),\"reason\":\"first_name\",\"family_name\":true,\"state\":\"open\",\"created_at\":\"2026-09-24T12:00:00Z\",\"updated_at\":\"2026-09-24T12:00:00Z\"}],\"next_cursor\":null}"
    }

    private var sessionJSON: String {
        "{\"id\":\"\(sessionID)\",\"status\":\"ACTIVE\",\"agent_id\":\"test\",\"agent_version\":\"1\",\"metadata\":{},\"created_at\":\"2026-09-01T00:00:00Z\",\"updated_at\":\"2026-09-01T00:00:00Z\"}"
    }

    private final class Answers: @unchecked Sendable {
        private let lock = NSLock()
        private var value: (Int, String)
        init(_ value: (Int, String)) { self.value = value }
        var current: (Int, String) { lock.withLock { value } }
        func become(_ next: (Int, String)) { lock.withLock { value = next } }
    }

    private func makeModel(suggestions: Answers, answer: (Int, String)? = nil) throws -> PeopleViewModel {
        let page = Self.emptyPage
        let session = sessionJSON
        let server = RecoveryServer { request in
            switch (request.httpMethod, request.url?.path) {
            case ("GET", "/v1/people/merge-suggestions"): return suggestions.current
            case ("POST", "/v1/sessions"): return (200, session)
            case ("POST", let path?) where path.hasPrefix("/v1/people/merge-suggestions/"):
                return answer ?? (500, RecoveryServer.envelope(code: "internal_error", message: "unexpected"))
            default: return (200, page)
            }
        }
        let client = try server.client()
        return PeopleViewModel(
            makeAPIClient: { client },
            toasts: ToastCenter(sleep: { _ in try await Task.sleep(nanoseconds: .max) })
        )
    }

    @Test
    func aFailedReadKeepsThePairsOnScreenAndSaysWhy() async throws {
        let suggestions = Answers((200, suggestionPage))
        let model = try makeModel(suggestions: suggestions)
        await model.selectCollection(.duplicates)
        #expect(model.suggestions.map(\.id) == [suggestionID])

        suggestions.become((500, RecoveryServer.envelope(code: "internal_error", message: "People is busy.")))
        await model.reload()

        #expect(model.suggestions.map(\.id) == [suggestionID])
        #expect(model.errorMessage == "People is busy.")
        #expect(!model.isLoading)

        suggestions.become((200, suggestionPage))
        await model.reload()
        #expect(model.errorMessage == nil)
    }

    @Test
    func aServerWithoutDuplicateHandlingShowsNoPairsAndNoError() async throws {
        let model = try makeModel(
            suggestions: Answers((404, RecoveryServer.envelope(code: "not_found", message: "Not found")))
        )
        await model.selectCollection(.duplicates)

        #expect(model.suggestions.isEmpty)
        #expect(model.errorMessage == nil)
    }

    @Test
    func anAnswerTheServerRefusesIsStatedAfterThePairsAreReadAgain() async throws {
        let model = try makeModel(
            suggestions: Answers((200, suggestionPage)),
            answer: (409, RecoveryServer.envelope(code: "conflict", message: "This pair changed."))
        )
        await model.selectCollection(.duplicates)
        let suggestion = try #require(model.suggestions.first)

        await model.resolveSuggestion(suggestion, decision: "merge")

        #expect(model.errorMessage == "This pair changed.")
        #expect(model.suggestions.map(\.id) == [suggestionID])
        #expect(model.resolvingSuggestionID == nil)
    }
}
