import Foundation
import Testing

@testable import VeetbotCore

/// Discuss in Chat opens a session for the open conversation. The command
/// answers with a thread summary, which carries no messages: the reader keeps
/// the conversation it shows and records only the new session.
@MainActor
@Suite struct EmailDiscussionKeepsConversationTests {
    private let threadID = UUID(uuidString: "00000000-0000-0000-0000-000000000f01")!
    private let sessionID = UUID(uuidString: "00000000-0000-0000-0000-000000000f02")!

    private func thread(messages: Bool, session: Bool) -> String {
        var fields = [
            "\"id\":\"\(threadID)\"", "\"account_id\":\"personal\"", "\"subject\":\"Board discussion\"",
            "\"senders\":[\"alex@example.test\"]", "\"updated_at\":\"2026-09-11T00:00:00Z\"", "\"revision\":1",
            "\"summary\":\"Review the board agenda.\"", "\"reason\":\"Your board colleague.\"",
            "\"needs_reply\":true", "\"priority\":0.95", "\"complete\":true",
        ]
        if session { fields.append("\"session_id\":\"\(sessionID)\"") }
        if messages {
            fields.append(
                #"""
                "messages":[{"id":"m1","sender":"alex@example.test","to":["owner@example.test"],"cc":[],"subject":"Board discussion","body":"Please review the agenda.","sent_at":"2026-09-11T00:00:00Z","complete":true}],"draft":null
                """#
            )
        }
        return "{\(fields.joined(separator: ","))}"
    }

    @Test
    func openingADiscussionKeepsTheMessagesOnScreen() async throws {
        let read = thread(messages: true, session: false)
        let summary = thread(messages: false, session: true)
        let route = "/v1/email/threads/\(threadID.uuidString)"
        let server = RecoveryServer { request in
            let path = request.url?.path
            if request.httpMethod == "GET", path == route { return (200, read) }
            if request.httpMethod == "POST", path == "\(route)/discussion" { return (200, summary) }
            return (404, RecoveryServer.envelope(code: "not_found", message: "Not found"))
        }
        let client = try server.client()
        let model = EmailViewModel(
            makeAPIClient: { client }, statusBackoff: { _ in },
            toasts: ToastCenter(sleep: { _ in try await Task.sleep(nanoseconds: .max) })
        )
        await model.openThread(threadID)
        #expect(model.thread?.messages?.map(\.id) == ["m1"])
        #expect(model.thread?.sessionID == nil)

        let opened = await model.discussionSession()

        #expect(opened == sessionID)
        #expect(model.thread?.sessionID == sessionID)
        #expect(model.thread?.messages?.map(\.id) == ["m1"])
        #expect(server.requestCount("POST \(route)/discussion") == 1)

        // The session is known now, so asking again sends nothing.
        #expect(await model.discussionSession() == sessionID)
        #expect(server.requestCount("POST \(route)/discussion") == 1)
    }
}
