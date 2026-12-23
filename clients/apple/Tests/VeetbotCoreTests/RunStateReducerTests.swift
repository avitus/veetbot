import Combine
import Foundation
import Testing
@testable import VeetbotCore

@MainActor
@Suite struct RunStateReducerTests {
    /// Progress appears mid-call, rejects foreign or unsafe updates, and cannot revive a result.
    @Test
    func browserProgressArrivesDuringTheCallAndCannotReviveItsResult() {
        let reducer = RunStateReducer()
        let runID = UUID()
        reducer.reduce(SSEFrame(id: 1, event: "run.started", data: ["run_id": .string(runID.uuidString)]))
        reducer.reduce(SSEFrame(id: 2, event: "tool.call.started", data: [
            "run_id": .string(runID.uuidString), "call_id": .string("read"), "name": .string("browser.observe"),
        ]))
        /// Build a transient frame with controlled phase and run identity.
        func progress(phase: String = "observation", run: UUID? = nil) -> SSEFrame {
            SSEFrame(id: nil, event: "tool.call.progress", data: [
                "run_id": .string((run ?? runID).uuidString),
                "call_id": .string("read"), "name": .string("browser.observe"),
                "browser_progress": .object([
                    "version": .number(1), "phase": .string(phase), "placement": .string("runtime"),
                    "elapsed_ms": .number(1200),
                ]),
            ])
        }
        reducer.reduce(progress(phase: "secret-cookie-canary"))
        #expect(reducer.tools[0].browserProgress == nil)
        reducer.reduce(progress(run: UUID()))
        #expect(reducer.activeRunID == runID)
        #expect(reducer.tools[0].browserProgress == nil)
        reducer.reduce(progress())
        #expect(reducer.tools[0].browserProgress?.summary == "Read page · 1.2 s")
        #expect(reducer.tools[0].browserProgress?.summary(at: .distantPast) == "Read page · 1.2 s")
        #expect(reducer.tools[0].browserProgress?.summary(at: .distantFuture) == "Read page · 3600.0 s")
        #expect(reducer.tools[0].activitySummary(detail: "example.com", at: .distantPast)
            == "browser.observe · example.com · Running · Read page · 1.2 s")
        #expect(reducer.tools[0].status == .running)
        reducer.reduce(SSEFrame(id: 3, event: "tool.call.uncertain", data: [
            "call_id": .string("read"), "name": .string("browser.observe"),
        ]))
        reducer.reduce(progress())
        #expect(reducer.tools[0].browserProgress == nil)
        #expect(reducer.tools[0].status == .uncertain)
        #expect(reducer.tools[0].activitySummary(detail: "example.com", at: .distantPast)
            == "browser.observe · example.com · Uncertain")
    }

    /// All run-update sources preserve same-run progress and clear it on replacement or completion.
    @Test(arguments: ["seed", "begin", "stream"], [false, true])
    func browserProgressClearsWhenRunIsSeededOrReplaced(source: String, replaceRun: Bool) throws {
        let reducer = RunStateReducer()
        let runID = UUID()
        reducer.begin(runID: runID, status: .running)
        reducer.reduce(SSEFrame(id: 1, event: "tool.call.started", data: [
            "run_id": .string(runID.uuidString), "call_id": .string("read"), "name": .string("browser.observe"),
        ]))
        reducer.reduce(SSEFrame(id: nil, event: "tool.call.progress", data: [
            "run_id": .string(runID.uuidString), "call_id": .string("read"), "name": .string("browser.observe"),
            "browser_progress": .object([
                "version": .number(1), "phase": .string("observation"), "placement": .string("runtime"),
                "elapsed_ms": .number(1200),
            ]),
        ]))
        /// Apply the same lifecycle update through each supported entry point.
        func update(id: UUID, status: RunStatus) throws {
            if source == "seed" {
                let object: [String: Any] = [
                    "id": id.uuidString, "session_id": UUID().uuidString, "status": status.rawValue,
                    "step_count": 1, "model_call_count": 1, "tool_call_count": 1,
                    "usage": ["input_tokens": 0, "output_tokens": 0, "cost_usd": "0.00"],
                    "limits": ["max_steps": 12, "max_cost_usd": "1.00"],
                    "created_at": "2026-11-10T12:00:00Z", "updated_at": "2026-11-10T12:00:01Z",
                ]
                reducer.seed(run: try JSONDecoder.server.decode(
                    RunView.self, from: JSONSerialization.data(withJSONObject: object)
                ))
            } else if source == "stream" {
                reducer.reduce(SSEFrame(id: nil, event: status == .running ? "run.started" : "run.cancelled",
                    data: ["run_id": .string(id.uuidString)]))
            } else {
                reducer.begin(runID: id, status: status)
            }
        }
        try update(id: runID, status: .running)
        #expect(reducer.tools[0].browserProgress != nil)
        try update(id: replaceRun ? UUID() : runID, status: replaceRun ? .running : .cancelled)
        #expect(reducer.tools[0].browserProgress == nil)
    }

    @Test
    func aStalePendingReadCannotUndoAnApproval() throws {
        let reducer = RunStateReducer()
        let pending = try WireModelsTests.contractApproval("offered")
        var object = try WireModelsTests.contractExample("approval_views", "offered", key: "approval")
        object["status"] = "APPROVED"
        object["decision"] = "approve_once"
        let resolved = try JSONDecoder.server.decode(
            ApprovalView.self, from: JSONSerialization.data(withJSONObject: object)
        )
        reducer.mergeApproval(resolved)
        reducer.mergeApproval(pending)
        #expect(reducer.approvals.first?.status == .approved)
        #expect(!reducer.needsApprovalIDs.contains(pending.id))
    }

    @Test
    func historicalDeadlineCancellationExplainsWhyThereIsNoAnswer() throws {
        let reducer = RunStateReducer()
        let run = try JSONDecoder.server.decode(RunView.self, from: Data(
            #"{"id":"00000000-0000-0000-0000-000000000002","session_id":"00000000-0000-0000-0000-000000000001","parent_run_id":null,"status":"CANCELLED","step_count":1,"model_call_count":2,"tool_call_count":3,"usage":{"input_tokens":10,"output_tokens":4,"cost_usd":"0.01"},"limits":{"max_steps":12,"deadline_at":null,"max_cost_usd":"1.00"},"failure":null,"cancel_requested_at":null,"created_at":"2026-08-12T12:00:00Z","updated_at":"2026-08-12T12:00:01Z"}"#.utf8
        ))
        reducer.seed(run: run)
        reducer.reduce(SSEFrame(id: 1, event: "run.cancelled", data: ["reason": .string("deadline")]))
        // A later point read of an old record has no failure field; preserve
        // the explanation reconstructed from its terminal event.
        reducer.seed(run: run)
        #expect(reducer.runStatus == .cancelled)
        #expect(reducer.failure?.reason == .deadlineExceeded)
        #expect(reducer.failure?.userFacingMessage.isEmpty == false)
        #expect(reducer.failure?.diagnosticID == nil)
    }

    @Test
    func testBrowserActivityKeepsUncertainOutcomeAheadOfAnInnerReadFailure() {
        let reducer = RunStateReducer()
        func phase(_ failure: String) -> JSONValue {
            .object([
                "phase": .string("postcondition"), "placement": .string("orchestrator"),
                "outcome": .string("failed"), "failure": .string(failure),
                "elapsed_ms": .number(10),
            ])
        }
        reducer.reduce(SSEFrame(id: 1, event: "tool.call.uncertain", data: [
            "call_id": .string("browser-step"), "name": .string("browser.act"),
            "browser_diagnostics": .object([
                "version": .number(1), "elapsed_ms": .number(1000), "truncated": .bool(false),
                "phases": .array([phase("internal"), phase("outcome_unknown")]),
            ]),
        ]))
        #expect(reducer.tools[0].status == .uncertain)
        #expect(reducer.tools[0].browserDiagnostics?.summary ==
            "1.0 s · The action may have happened; check before repeating it.")
    }

    @Test
    func testBrowserDiagnosticsSurviveReplayAndRejectUnknownFailureText() {
        let reducer = RunStateReducer()
        func frame(_ failure: String, id: Int) -> SSEFrame {
            SSEFrame(id: id, event: "tool.call.failed", data: [
                "call_id": .string("browser-step"), "name": .string("browser.act"),
                "browser_diagnostics": .object([
                    "version": .number(1), "elapsed_ms": .number(1251), "truncated": .bool(false),
                    "phases": .array([.object([
                        "phase": .string("dispatch"), "placement": .string("runtime"),
                        "outcome": .string("failed"), "failure": .string(failure),
                        "elapsed_ms": .number(500),
                    ])]),
                ]),
            ])
        }
        reducer.reduce(frame("outcome_unknown", id: 1))
        #expect(reducer.tools[0].browserDiagnostics?.summary ==
            "1.3 s · The action may have happened; check before repeating it.")
        #expect(reducer.tools[0].status == .failed)
        reducer.reduce(frame("secret-cookie-canary", id: 2))
        #expect(reducer.tools[0].browserDiagnostics == nil)
    }

    @Test
    func testFailedRunPresentsThePublicMessageReasonAndLocation() {
        let reducer = RunStateReducer()

        reducer.reduce(
            SSEFrame(
                id: 9,
                event: "run.failed",
                data: [
                    "failure": .object([
                        "reason": .string("internal_error"),
                        "message": .string("The web search provider returned an invalid response."),
                        "step_number": .number(2),
                        "attempt_number": .number(1),
                        "occurred_at": .string("2026-08-24T22:06:00Z"),
                    ])
                ]
            )
        )

        #expect(reducer.runStatus == .failed)
        #expect(
            reducer.failure?.userFacingMessage
                == "The web search provider returned an invalid response."
        )
        #expect(reducer.failure?.diagnosticSummary == "Internal error · Step 2 · Attempt 1")
    }

    @Test
    func testBlankFailureMessageFallsBackToTheInterpolatedReason() {
        let reducer = RunStateReducer()

        reducer.reduce(
            SSEFrame(
                id: 10,
                event: "run.failed",
                data: [
                    "failure": .object([
                        "reason": .string("budget_exceeded"),
                        "message": .string("   "),
                        "occurred_at": .string("2026-08-25T09:00:00Z"),
                    ])
                ]
            )
        )

        #expect(reducer.failure?.userFacingMessage == "The run ended because budget exceeded.")
    }

    /// Keep the structured run failure visible inside the conversation surface.
    @Test
    func testChatRendersTheStructuredRunFailureInTheConversation() throws {
        let packageRoot = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
        let source = try String(
            contentsOf: packageRoot.appendingPathComponent("Veetbot/Views/ChatView.swift"),
            encoding: .utf8
        )

        #expect(source.contains("if let failure = state.failure {"))
        #expect(source.contains("RunFailureCard(failure: failure)"))
        #expect(source.contains(".accessibilityIdentifier(\"conversation.failure\")"))
    }

    @Test
    func testTransientTextReconcilesToDurableAssistantMessage() {
        let reducer = RunStateReducer()
        reducer.reduce(
            SSEFrame(id: nil, event: "message.delta", data: ["text": .string("part")])
        )
        #expect(reducer.timeline.first?.text == "part")
        #expect(reducer.timeline.first?.isStreaming == true)

        reducer.reduce(
            SSEFrame(
                id: 12,
                event: "assistant.message.completed",
                data: [
                    "message": .object([
                        "kind": .string("assistant"),
                        "content": .array([
                            .object(["kind": .string("text"), "text": .string("complete")]),
                        ]),
                    ]),
                ]
            )
        )
        #expect(reducer.timeline.count == 1)
        #expect(reducer.timeline[0].text == "complete")
        #expect(!reducer.timeline[0].isStreaming)
    }

    @Test
    func testReasoningTextIsDiscardedAndOnlyIndicatorChanges() {
        let reducer = RunStateReducer()
        reducer.reduce(
            SSEFrame(
                id: nil,
                event: "reasoning.delta",
                data: ["text": .string("private chain of thought")]
            )
        )
        #expect(reducer.reasoningActive)
        #expect(reducer.timeline.isEmpty)
    }

    @Test
    func testWaitingQuestionUsesWorkingStateAndCancellationClearsPrompt() {
        let reducer = RunStateReducer()
        let runID = UUID()
        let questionID = UUID()
        reducer.begin(runID: runID, status: .running)
        reducer.reduce(
            SSEFrame(
                id: 3,
                event: "context.working_state.updated",
                data: [
                    "working_state": .object([
                        "objective": .string("Finish"),
                        "constraints": .array([]),
                        "tasks": .array([]),
                        "established_facts": .array([]),
                        "open_questions": .array([.string("Which environment?")]),
                        "next_action": .null,
                    ]),
                ]
            )
        )
        reducer.reduce(
            SSEFrame(
                id: 4,
                event: "run.waiting_for_user",
                data: [
                    "run_id": .string(runID.uuidString),
                    "question_id": .string(questionID.uuidString),
                ]
            )
        )
        #expect(reducer.clarifyingQuestion?.question == "Which environment?")
        #expect(reducer.runStatus == .waitingForUser)

        reducer.reduce(
            SSEFrame(
                id: 5,
                event: "run.cancelled",
                data: ["run_id": .string(runID.uuidString)]
            )
        )
        #expect(reducer.clarifyingQuestion == nil)
        #expect(reducer.runStatus == .cancelled)
    }

    @Test
    func testDuplicatePersistedSequenceIsReducedOnce() {
        let reducer = RunStateReducer()
        let frame = SSEFrame(
            id: 7,
            event: "user.message.created",
            data: [
                "content": .array([
                    .object(["type": .string("text"), "text": .string("hello")]),
                ]),
            ]
        )
        reducer.reduce(frame)
        reducer.reduce(frame)
        #expect(reducer.timeline.count == 1)
    }

    @Test
    func verifiedResumeClearsSignInPromptWithoutInventingAUserMessage() {
        let reducer = RunStateReducer()
        let runID = UUID()
        reducer.begin(runID: runID, status: .running)
        reducer.reduce(SSEFrame(id: 1, event: "run.waiting_for_user", data: [
            "run_id": .string(runID.uuidString),
            "question_id": .string(UUID().uuidString),
            "question": .string("Sign in to continue automatically."),
        ]))
        #expect(reducer.clarifyingQuestion != nil)
        let count = reducer.timeline.count
        reducer.reduce(SSEFrame(id: 2, event: "run.resumed", data: [
            "run_id": .string(runID.uuidString),
        ]))
        #expect(reducer.runStatus == .running)
        #expect(reducer.clarifyingQuestion == nil)
        #expect(reducer.timeline.count == count)
    }

    @Test
    func verifiedSignInRetiresOnlyTheMatchingCardBeforeTheWorkerStarts() {
        let reducer = RunStateReducer()
        let runID = UUID(), questionID = UUID()
        reducer.begin(runID: runID, status: .running)
        reducer.reduce(SSEFrame(id: 1, event: "run.waiting_for_user", data: [
            "run_id": .string(runID.uuidString),
            "question_id": .string(questionID.uuidString),
            "suspension": .object(["sign_in": .object(["browser_profile_id": .string(UUID().uuidString)])]),
        ]))
        func resume(_ sequence: Int, run: UUID, question: UUID) {
            reducer.reduce(SSEFrame(id: sequence, event: "browser.authentication.resumed", data: [
                "run_id": .string(run.uuidString), "question_id": .string(question.uuidString),
            ]))
        }
        resume(2, run: runID, question: UUID())
        resume(3, run: UUID(), question: questionID)
        reducer.acceptedAnswer(questionID: UUID(), runID: runID, status: .queued)
        reducer.acceptedAnswer(questionID: questionID, runID: UUID(), status: .queued)
        #expect(reducer.activeRunID == runID)
        #expect(reducer.docksAttention)
        resume(4, run: runID, question: questionID)
        #expect(reducer.runStatus == .queued)
        #expect(!reducer.docksAttention)
        #expect(reducer.timeline.isEmpty)
        reducer.reduce(SSEFrame(id: 5, event: "run.claimed", data: ["run_id": .string(runID.uuidString)]))
        resume(6, run: runID, question: questionID)
        #expect(reducer.runStatus == .running)
    }

    /// ADR-0280: the runtime's sign-in pause is a sign-in card, not a question.
    @Test
    func signInPauseCarriesTheWaitingWebsite() throws {
        let reducer = RunStateReducer()
        let runID = UUID()
        let profileID = UUID()
        reducer.begin(runID: runID, status: .running)
        reducer.reduce(SSEFrame(id: 1, event: "run.waiting_for_user", data: [
            "run_id": .string(runID.uuidString),
            "question_id": .string(UUID().uuidString),
            "suspension": .object([
                "kind": .string("user"),
                "sign_in": .object([
                    "browser_profile_id": .string(profileID.uuidString),
                    "origin": .string("https://www.example.org"),
                    "expires_at": .string("2099-09-25T12:15:00Z"),
                    "run_deadline_at": .string("2099-09-25T12:20:00Z"),
                ]),
            ]),
        ]))
        let prompt = try #require(reducer.clarifyingQuestion)
        let signIn = try #require(prompt.signIn)
        #expect(signIn.profileID == profileID)
        #expect(signIn.host == "www.example.org")
        let expiry = Date(timeIntervalSince1970: 4_094_021_700)
        #expect(signIn.expiresAt == expiry)
        #expect(prompt.awaitsVerifiedSignIn(at: expiry.addingTimeInterval(-1)))
        #expect(!prompt.awaitsVerifiedSignIn(at: expiry))
        // A verified sign-in resumes the run, then a reply does, then nothing can.
        let deadline = expiry.addingTimeInterval(300)
        #expect(signIn.runDeadlineAt == deadline)
        #expect(!prompt.acceptsReply(at: expiry.addingTimeInterval(-1)))
        #expect(prompt.acceptsReply(at: expiry))
        #expect(!prompt.runDeadlinePassed(at: deadline.addingTimeInterval(-1)))
        #expect(prompt.runDeadlinePassed(at: deadline))
        #expect(!prompt.acceptsReply(at: deadline))

        reducer.reduce(SSEFrame(id: 2, event: "run.waiting_for_user", data: [
            "run_id": .string(runID.uuidString),
            "question_id": .string(UUID().uuidString),
            "suspension": .object(["kind": .string("user"), "sign_in": .object([:])]),
        ]))
        let unbound = try #require(reducer.clarifyingQuestion?.signIn)
        #expect(unbound.profileID == nil && unbound.host == nil)

        reducer.reduce(SSEFrame(id: 3, event: "run.waiting_for_user", data: [
            "run_id": .string(runID.uuidString),
            "question_id": .string(UUID().uuidString),
            "suspension": .object(["kind": .string("user")]),
        ]))
        #expect(reducer.clarifyingQuestion != nil)
        #expect(reducer.clarifyingQuestion?.signIn == nil)
    }

    @Test
    func testApprovalBindsToMostRecentMatchingUnresolvedTool() {
        let reducer = RunStateReducer()
        for (sequence, callID) in [(1, "call-1"), (2, "call-2")] {
            reducer.reduce(
                SSEFrame(
                    id: sequence,
                    event: "model.response.completed",
                    data: [
                        "conversation_items": .array([
                            .object([
                                "kind": .string("tool_call"),
                                "call_id": .string(callID),
                                "name": .string("sandbox.run_command"),
                                "arguments": .object(["argv": .array([.string(callID)])]),
                            ]),
                        ]),
                    ]
                )
            )
        }
        let approval = ApprovalView(
            id: UUID(),
            runID: UUID(),
            sessionID: UUID(),
            status: .pending,
            toolName: "sandbox.run_command",
            actionSummary: "Run a command",
            arguments: ["argv": .array([.string("call-2")])],
            argumentDigests: nil,
            risk: "high",
            policyReason: "not displayed",
            expiresAt: nil,
            createdAt: Date(),
            resolvedAt: nil,
            resolvedBy: nil,
            decision: nil
        )
        reducer.mergeApproval(approval)

        #expect(reducer.tools.first { $0.callID == "call-1" }?.approvalID == nil)
        #expect(reducer.tools.first { $0.callID == "call-2" }?.approvalID == approval.id)
        #expect(reducer.tools.first { $0.callID == "call-2" }?.status == .awaitingApproval)
        #expect(reducer.needsApprovalIDs.contains(approval.id))
    }

    @Test
    func testToolActivityKeepsItsFirstSeenPositionBetweenMessages() {
        let reducer = RunStateReducer()
        reducer.reduce(
            SSEFrame(
                id: 1,
                event: "user.message.created",
                data: [
                    "content": .array([
                        .object(["type": .string("text"), "text": .string("Start")]),
                    ]),
                ]
            )
        )
        reducer.reduce(assistantMessageFrame(id: 2, text: "I will check."))
        reducer.reduce(
            SSEFrame(
                id: 3,
                event: "tool.call.proposed",
                data: [
                    "call_id": .string("call-1"),
                    "name": .string("workspace.read_text"),
                ]
            )
        )
        reducer.reduce(assistantMessageFrame(id: 4, text: "The check is complete."))

        #expect(
            reducer.activityTimeline.map(\.id) == [
                "message:event-1",
                "message:event-2",
                "tool:call-1",
                "message:event-4",
            ]
        )

        reducer.reduce(
            SSEFrame(
                id: 5,
                event: "tool.call.completed",
                data: [
                    "call_id": .string("call-1"),
                    "name": .string("workspace.read_text"),
                ]
            )
        )

        #expect(
            reducer.activityTimeline.map(\.id) == [
                "message:event-1",
                "message:event-2",
                "tool:call-1",
                "message:event-4",
            ]
        )
        let toolStatuses: [ToolActivityStatus] = reducer.activityTimeline.compactMap { item in
            guard case .tool(let activity) = item else { return nil }
            return activity.status
        }
        #expect(toolStatuses == [.completed])
    }

    /// Group adjacent completed web calls while retaining each call and its arguments.
    @Test(arguments: [
        ("web.search", "query", "query ", "10 tool calls · Completed"),
        ("web.fetch", "url", "https://example.com/page/", "10 tool calls · Completed"),
    ])
    func testSuccessiveCompletedWebCallsRenderAsSingleActivity(
        name: String, argument: String, valuePrefix: String, summary: String
    ) {
        let reducer = RunStateReducer()
        for index in 1...10 {
            reducer.reduce(
                SSEFrame(
                    id: index,
                    event: "tool.call.proposed",
                    data: [
                        "call_id": .string("call-\(index)"),
                        "name": .string(name),
                        "arguments": .object([argument: .string("\(valuePrefix)\(index)")]),
                    ]
                )
            )
        }
        for index in 1...10 {
            reducer.reduce(
                SSEFrame(
                    id: index + 10,
                    event: "tool.call.completed",
                    data: [
                        "call_id": .string("call-\(index)"),
                        "name": .string(name),
                        "result_item": .object([
                            "content": .array([
                                .object([
                                    "type": .string("text"),
                                    "text": .string("result \(index)"),
                                ]),
                            ]),
                            "is_error": .bool(false),
                            "trust": .string("external_untrusted"),
                        ]),
                    ]
                )
            )
        }

        #expect(reducer.tools.count == 10)
        #expect(reducer.activityTimeline.count == 1)
        guard case .toolBundle(let bundle) = reducer.activityTimeline[0] else {
            Issue.record("expected completed \(name) calls to render as a bundle")
            return
        }
        #expect(bundle.summary == summary)
        #expect(bundle.activities.map(\.callID) == (1...10).map { "call-\($0)" })
        #expect(bundle.activities[9].arguments[argument]?.stringValue == "\(valuePrefix)10")
        #expect(bundle.activities[9].result?.content.first?.text == "result 10")
    }

    /// Summarize mixed fetch outcomes while preserving individual failures and risk.
    @Test
    func testBriefingFetchesBundleMixedOutcomesWithoutLosingDetails() {
        let reducer = RunStateReducer()
        for index in 1...5 {
            reducer.reduce(SSEFrame(
                id: index,
                event: "tool.call.proposed",
                data: [
                    "call_id": .string("fetch-\(index)"),
                    "name": .string("web.fetch"),
                    "arguments": .object(["url": .string("https://example.com/\(index)")]),
                ]
            ))
        }
        reducer.reduce(toolFrame(id: 6, callID: "fetch-1", name: "web.fetch", risk: .low))
        reducer.reduce(failedToolOutcomeFrame(
            id: 7, callID: "fetch-2", status: "unavailable",
            reasonCode: "tool.web.provider_unavailable"
        ))
        reducer.reduce(toolFrame(id: 8, callID: "fetch-3", name: "web.fetch", risk: .high))
        let failure = toolFrame(id: 9, event: "tool.call.failed", callID: "fetch-4", name: "web.fetch")
        reducer.reduce(failure)
        reducer.reduce(failure)
        reducer.reduce(toolFrame(id: 10, callID: "fetch-5", name: "web.fetch"))

        #expect(reducer.activityTimeline.count == 1)
        guard case .toolBundle(let bundle) = reducer.activityTimeline.first else {
            Issue.record("expected mixed briefing fetches in one bundle")
            return
        }
        #expect(bundle.summary == "5 tool calls · 3 Completed · 1 Unavailable · 1 Failed")
        #expect(bundle.activities.map(\.callID) == (1...5).map { "fetch-\($0)" })
        #expect(bundle.activities.map(\.status) == [.completed, .unavailable, .completed, .failed, .completed])
        #expect(bundle.activities[1].arguments["url"]?.stringValue == "https://example.com/2")
        #expect(bundle.activities[1].result?.content.first?.text?.contains("tool.web.provider_unavailable") == true)
        #expect(bundle.highestRisk == .high)
    }

    /// Present provider rejection and error results as unsuccessful bundle outcomes.
    @Test
    func testRejectedFetchAndCompletedErrorAreNotLabeledSuccessful() {
        let reducer = RunStateReducer()
        reducer.reduce(failedToolOutcomeFrame(
            id: 1, callID: "rejected", status: "failed",
            reasonCode: "tool.web.provider_rejected"
        ))
        reducer.reduce(toolFrame(
            id: 2, callID: "error", name: "web.fetch", resultIsError: true
        ))

        guard case .toolBundle(let bundle) = reducer.activityTimeline.first else {
            Issue.record("expected rejected and error fetches in one bundle")
            return
        }
        #expect(bundle.summary == "2 tool calls · 1 Rejected · 1 Failed")
        #expect(bundle.activities[1].result?.isError == true)
        #expect(bundle.activities[1].presentationStatus == .failed)
    }

    /// Keep active, denied, and uncertain fetches outside terminal activity bundles.
    @Test(arguments: ["tool.call.proposed", "tool.call.started", "tool.call.denied", "tool.call.uncertain"])
    func testUnfinishedDeniedAndUncertainFetchesBreakBundles(event: String) {
        let reducer = RunStateReducer()
        reducer.reduce(toolFrame(id: 1, callID: "fetch-1", name: "web.fetch"))
        reducer.reduce(toolFrame(id: 2, callID: "fetch-2", name: "web.fetch"))
        reducer.reduce(toolFrame(id: 3, event: event, callID: "boundary", name: "web.fetch"))
        reducer.reduce(toolFrame(id: 4, callID: "fetch-3", name: "web.fetch"))
        reducer.reduce(toolFrame(id: 5, callID: "fetch-4", name: "web.fetch"))

        #expect(reducer.activityTimeline.map(\.id) == ["tool:fetch-1", "tool:boundary", "tool:fetch-3"])
        guard case .tool = reducer.activityTimeline[1] else {
            Issue.record("expected \(event) to remain standalone")
            return
        }
    }

    @Test
    func testAdjacentDifferentToolsShareOneSummary() {
        let reducer = RunStateReducer()
        for (sequence, callID, name) in [
            (1, "search-1", "web.search"),
            (2, "search-2", "web.search"),
            (3, "fetch-1", "web.fetch"),
            (4, "search-3", "web.search"),
            (5, "search-4", "web.search"),
        ] {
            reducer.reduce(toolFrame(id: sequence, callID: callID, name: name))
        }

        #expect(
            reducer.activityTimeline.map(\.id) == [
                "tool:search-1",
            ]
        )
        let summaries = reducer.activityTimeline.compactMap { activity -> String? in
            guard case .toolBundle(let bundle) = activity else { return nil }
            return bundle.summary
        }
        #expect(summaries == ["5 tool calls · Completed"])
    }

    @Test
    func testCompletedToolsDoNotNeedDotQualifiedNamesToBundle() {
        let reducer = RunStateReducer()
        reducer.reduce(toolFrame(id: 1, callID: "search-1", name: "search"))
        reducer.reduce(toolFrame(id: 2, callID: "search-2", name: "search"))

        guard case .toolBundle(let bundle) = reducer.activityTimeline.first else {
            Issue.record("expected undotted same-name tools to render as a bundle")
            return
        }
        #expect(bundle.activities.map(\.callID) == ["search-1", "search-2"])
        #expect(bundle.summary == "2 tool calls · Completed")
    }

    @Test
    func testUnknownToolNamesRemainStandalone() {
        let reducer = RunStateReducer()
        for index in 1...2 {
            reducer.reduce(
                SSEFrame(
                    id: index,
                    event: "tool.call.completed",
                    data: ["call_id": .string("unknown-\(index)")]
                )
            )
        }

        #expect(reducer.activityTimeline.map(\.id) == ["tool:unknown-1", "tool:unknown-2"])
        #expect(reducer.tools.map(\.name) == ["tool", "tool"])
    }

    @Test
    func testBundleReportsHighestRiskAcrossItsActivities() {
        let reducer = RunStateReducer()
        reducer.reduce(
            toolFrame(id: 1, callID: "search-1", name: "web.search", risk: .low)
        )
        reducer.reduce(
            toolFrame(id: 2, callID: "search-2", name: "web.search", risk: .critical)
        )

        guard case .toolBundle(let bundle) = reducer.activityTimeline.first else {
            Issue.record("expected completed searches to render as a bundle")
            return
        }
        #expect(bundle.highestRisk == .critical)
    }

    @Test
    func testMessagesBreakBundlesWhileFailuresRemainCounted() {
        let reducer = RunStateReducer()
        reducer.reduce(toolFrame(id: 1, callID: "search-1", name: "web.search"))
        reducer.reduce(toolFrame(id: 2, callID: "search-2", name: "web.search"))
        reducer.reduce(assistantMessageFrame(id: 3, text: "Checking another source."))
        reducer.reduce(toolFrame(id: 4, callID: "search-3", name: "web.search"))
        reducer.reduce(toolFrame(id: 5, callID: "search-4", name: "web.search"))
        reducer.reduce(
            toolFrame(
                id: 6,
                event: "tool.call.failed",
                callID: "search-failed",
                name: "web.search"
            )
        )
        reducer.reduce(toolFrame(id: 7, callID: "search-5", name: "web.search"))
        reducer.reduce(toolFrame(id: 8, callID: "search-6", name: "web.search"))

        #expect(
            reducer.activityTimeline.map(\.id) == [
                "tool:search-1",
                "message:event-3",
                "tool:search-3",
            ]
        )
        guard case .toolBundle(let bundle) = reducer.activityTimeline.last else {
            Issue.record("expected failure in the second activity group")
            return
        }
        #expect(bundle.summary == "5 tool calls · 4 Completed · 1 Failed")
        #expect(bundle.activities.filter { $0.status == .failed }.map(\.callID) == ["search-failed"])
    }

    @Test
    func testFailedToolEventsUseTheirMoreSpecificOutcomePresentation() {
        let reducer = RunStateReducer()
        reducer.reduce(
            failedToolOutcomeFrame(
                id: 1,
                callID: "fetch-rejected",
                status: "failed",
                reasonCode: "tool.web.provider_rejected"
            )
        )
        reducer.reduce(
            failedToolOutcomeFrame(
                id: 2,
                callID: "fetch-unavailable",
                status: "unavailable",
                reasonCode: "tool.web.provider_unavailable"
            )
        )

        #expect(reducer.tools.map(\.status) == [.rejected, .unavailable])
    }

    @Test
    func testRetryableArgumentFailureRendersAsCorrectedAfterSuccessfulRetry() {
        let reducer = RunStateReducer()
        let failedOutcome = retryableArgumentFailureOutcome
        reducer.reduce(retryableArgumentFailureFrame(id: 1, callID: "remember-portable"))

        #expect(reducer.tools[0].status.rawValue == "needs correction")

        reducer.reduce(
            toolFrame(
                id: 2,
                callID: "remember-contextual",
                name: "memory.remember"
            )
        )

        #expect(reducer.tools.map(\.status.rawValue) == ["corrected and retried", "completed"])
        #expect(reducer.tools[0].result?.content.first?.text == failedOutcome)
    }

    @Test
    func testLaterSameToolCallDoesNotClaimAnInterruptedCorrection() {
        let reducer = RunStateReducer()
        reducer.reduce(retryableArgumentFailureFrame(id: 1, callID: "remember-portable"))
        reducer.reduce(
            toolFrame(id: 2, callID: "time", name: "system.current_time")
        )
        reducer.reduce(
            toolFrame(
                id: 3,
                callID: "remember-unrelated",
                name: "memory.remember"
            )
        )

        #expect(reducer.tools[0].status.rawValue == "needs correction")
    }

    @Test
    func testDeniedAndUncertainToolsBreakCompletedToolBundles() {
        for (event, expectedStatus) in [
            ("tool.call.denied", ToolActivityStatus.denied),
            ("tool.call.uncertain", ToolActivityStatus.uncertain),
        ] {
            let reducer = RunStateReducer()
            reducer.reduce(toolFrame(id: 1, callID: "search-1", name: "web.search"))
            reducer.reduce(toolFrame(id: 2, callID: "search-2", name: "web.search"))
            reducer.reduce(
                toolFrame(id: 3, event: event, callID: "search-boundary", name: "web.search")
            )
            reducer.reduce(toolFrame(id: 4, callID: "search-3", name: "web.search"))
            reducer.reduce(toolFrame(id: 5, callID: "search-4", name: "web.search"))

            #expect(
                reducer.activityTimeline.map(\.id) == [
                    "tool:search-1",
                    "tool:search-boundary",
                    "tool:search-3",
                ]
            )
            guard case .tool(let boundary) = reducer.activityTimeline[1] else {
                Issue.record("expected \(event) to remain a standalone activity")
                continue
            }
            #expect(boundary.status == expectedStatus)
        }
    }

    /// Group a call whose approval the owner already settled with its neighbours.
    @Test(arguments: ["web.search", "sandbox.run_command"])
    func testSettledApprovalJoinsTheAdjacentToolBundle(name: String) {
        let reducer = RunStateReducer()
        reducer.reduce(toolFrame(id: 1, callID: "call-1", name: name))
        reducer.reduce(toolFrame(id: 2, callID: "call-2", name: name))
        reducer.reduce(
            toolFrame(id: 3, event: "tool.call.proposed", callID: "call-approved", name: name)
        )
        let approval = approvalView(toolName: name, status: .approved, decision: .approveOnce)
        reducer.mergeApproval(approval)
        reducer.reduce(toolFrame(id: 4, callID: "call-approved", name: name))
        reducer.reduce(toolFrame(id: 5, callID: "call-3", name: name))

        #expect(reducer.activityTimeline.map(\.id) == ["tool:call-1"])
        guard case .toolBundle(let bundle) = reducer.activityTimeline.first else {
            Issue.record("expected the approved call inside the adjacent summary")
            return
        }
        #expect(bundle.summary == "4 tool calls · Completed")
        #expect(bundle.activities.map(\.callID) == ["call-1", "call-2", "call-approved", "call-3"])
        #expect(bundle.activities.map(\.approvalID) == [nil, nil, approval.id, nil])
    }

    /// A call the owner refused joins the summary; the refusal stays counted.
    @Test
    func testCallDeniedAtItsApprovalJoinsTheBundleAsDenied() {
        let reducer = RunStateReducer()
        let name = "sandbox.run_command"
        reducer.reduce(toolFrame(id: 1, callID: "call-1", name: name))
        reducer.reduce(
            toolFrame(id: 2, event: "tool.call.proposed", callID: "call-refused", name: name)
        )
        reducer.mergeApproval(approvalView(toolName: name, status: .denied, decision: .deny))
        reducer.reduce(
            toolFrame(id: 3, event: "tool.call.denied", callID: "call-refused", name: name)
        )
        reducer.reduce(toolFrame(id: 4, callID: "call-2", name: name))

        guard case .toolBundle(let bundle) = reducer.activityTimeline.first,
            reducer.activityTimeline.count == 1
        else {
            Issue.record("expected the refused call inside the adjacent summary")
            return
        }
        #expect(bundle.summary == "3 tool calls · 2 Completed · 1 Denied")
    }

    /// Keep a call waiting on the owner's decision outside every bundle.
    @Test
    func testPendingApprovalRemainsAStandaloneCard() {
        let reducer = RunStateReducer()
        let name = "sandbox.run_command"
        reducer.reduce(toolFrame(id: 1, callID: "call-1", name: name))
        reducer.reduce(toolFrame(id: 2, callID: "call-2", name: name))
        reducer.reduce(
            toolFrame(id: 3, event: "tool.call.proposed", callID: "call-waiting", name: name)
        )
        let approval = approvalView(toolName: name, status: .pending, decision: nil)
        reducer.mergeApproval(approval)

        #expect(reducer.activityTimeline.map(\.id) == ["tool:call-1", "tool:call-waiting"])
        guard case .tool(let waiting) = reducer.activityTimeline.last else {
            Issue.record("expected the pending approval to remain a standalone card")
            return
        }
        #expect(waiting.status == .awaitingApproval)
        #expect(waiting.approvalID == approval.id)
    }

    /// Reopening a chat restores its saved messages, then replays the last run:
    /// the replayed calls belong before the answer they produced, not after it.
    @Test
    func testReplayedRunPlacesItsToolCallsBeforeTheRestoredAnswer() throws {
        let reducer = RunStateReducer()
        let messages = try JSONDecoder().decode([SessionMessageView].self, from: Data(#"""
            [
              {"sequence":1,"role":"user","content":[{"type":"text","text":"Earlier question"}]},
              {"sequence":2,"role":"assistant","content":[{"type":"text","text":"Earlier answer"}]},
              {"sequence":3,"role":"user","content":[{"type":"text","text":"Is it tracked?"}]},
              {"sequence":9,"role":"assistant","content":[{"type":"text","text":"Yes, by two people."}]}
            ]
            """#.utf8))
        reducer.restore(messages: messages)
        reducer.reduce(SSEFrame(id: 3, event: "user.message.created", data: [
            "content": .array([.object(["type": .string("text"), "text": .string("Is it tracked?")])]),
        ]))
        for (proposed, callID) in [(4, "command-1"), (6, "command-2")] {
            reducer.reduce(toolFrame(
                id: proposed, event: "tool.call.proposed", callID: callID,
                name: "sandbox.run_command"
            ))
            reducer.reduce(toolFrame(id: proposed + 1, callID: callID, name: "sandbox.run_command"))
        }
        reducer.reduce(assistantMessageFrame(id: 9, text: "Yes, by two people."))
        reducer.reduce(SSEFrame(id: 10, event: "run.completed", data: [:]))

        #expect(reducer.activityTimeline.map(\.id) == [
            "message:event-1",
            "message:event-2",
            "message:event-3",
            "tool:command-1",
            "message:event-9",
        ])
        guard case .toolBundle(let bundle) = reducer.activityTimeline[3] else {
            Issue.record("expected the replayed commands in one summary above the answer")
            return
        }
        #expect(bundle.activities.map(\.callID) == ["command-1", "command-2"])
    }

    @Test
    func testErrorResultIsCountedAsFailedInToolBundle() {
        let reducer = RunStateReducer()
        reducer.reduce(toolFrame(id: 1, callID: "search-1", name: "web.search"))
        reducer.reduce(toolFrame(id: 2, callID: "search-2", name: "web.search"))
        reducer.reduce(
            toolFrame(
                id: 3,
                callID: "search-error",
                name: "web.search",
                resultIsError: true
            )
        )
        reducer.reduce(toolFrame(id: 4, callID: "search-3", name: "web.search"))
        reducer.reduce(toolFrame(id: 5, callID: "search-4", name: "web.search"))

        #expect(reducer.activityTimeline.count == 1)
        guard case .toolBundle(let bundle) = reducer.activityTimeline.first else {
            Issue.record("expected error result inside the activity summary")
            return
        }
        #expect(bundle.summary == "5 tool calls · 4 Completed · 1 Failed")
        #expect(bundle.activities[2].status == .completed)
        #expect(bundle.activities[2].presentationStatus == .failed)
        #expect(bundle.activities[2].result?.isError == true)
    }

    @Test
    func testDuplicateCompletedToolReplayDoesNotDuplicateBundleEntries() {
        let reducer = RunStateReducer()
        let first = toolFrame(id: 1, callID: "search-1", name: "web.search")
        reducer.reduce(first)
        reducer.reduce(first)
        reducer.reduce(toolFrame(id: 2, callID: "search-2", name: "web.search"))

        #expect(reducer.tools.map(\.callID) == ["search-1", "search-2"])
        guard case .toolBundle(let bundle) = reducer.activityTimeline.first else {
            Issue.record("expected replayed completed event to preserve the adjacent bundle")
            return
        }
        #expect(bundle.activities.map(\.callID) == ["search-1", "search-2"])
    }

    /// Reproduce the alternating Gmail calls and repeated failures observed in the owner's chat.
    @Test
    func testTwentyMixedGmailCallsKeepAnswerVisibleAndDetailsIntact() {
        let reducer = RunStateReducer()
        for index in 1...20 {
            let name = index.isMultiple(of: 2)
                ? "mcp.gmail_read.get_thread" : "mcp.gmail_work_read.search_threads"
            reducer.reduce(SSEFrame(id: index * 2, event: "tool.call.proposed", data: [
                "call_id": .string("gmail-\(index)"), "name": .string(name),
                "arguments": .object(["query": .string("example \(index)")]),
            ]))
            let frame = toolFrame(
                id: index * 2 + 1,
                event: index > 14 ? "tool.call.failed" : "tool.call.completed",
                callID: "gmail-\(index)", name: name,
                risk: index == 20 ? .high : .low
            )
            reducer.reduce(frame)
            reducer.reduce(frame)
        }
        reducer.reduce(assistantMessageFrame(id: 42, text: "Here is the answer."))
        #expect(reducer.activityTimeline.map(\.id) == ["tool:gmail-1", "message:event-42"])
        #expect(reducer.tools.count == 20)
        guard case .toolBundle(let bundle) = reducer.activityTimeline.first else {
            Issue.record("expected twenty Gmail calls in one expandable summary")
            return
        }
        #expect(bundle.summary == "20 tool calls · 14 Completed · 6 Failed")
        #expect(bundle.activities.map(\.callID) == (1...20).map { "gmail-\($0)" })
        #expect(bundle.activities[19].name == "mcp.gmail_read.get_thread")
        #expect(bundle.activities[19].arguments["query"]?.stringValue == "example 20")
        #expect(bundle.highestRisk == .high)
    }

    private func approvalView(
        toolName: String,
        status: ApprovalStatus,
        decision: ApprovalDecision?
    ) -> ApprovalView {
        ApprovalView(
            id: UUID(),
            runID: UUID(),
            sessionID: UUID(),
            status: status,
            toolName: toolName,
            actionSummary: "Run a command",
            arguments: ["command": .array([.string("true")])],
            argumentDigests: nil,
            risk: "high",
            policyReason: "explicit approval required",
            expiresAt: nil,
            createdAt: Date(),
            resolvedAt: status.isPending ? nil : Date(),
            resolvedBy: status.isPending ? nil : "test",
            decision: decision
        )
    }

    private func assistantMessageFrame(id: Int, text: String) -> SSEFrame {
        SSEFrame(
            id: id,
            event: "assistant.message.completed",
            data: [
                "message": .object([
                    "kind": .string("assistant"),
                    "content": .array([
                        .object(["kind": .string("text"), "text": .string(text)]),
                    ]),
                ]),
            ]
        )
    }

    private func toolFrame(
        id: Int,
        event: String = "tool.call.completed",
        callID: String,
        name: String,
        resultIsError: Bool? = nil,
        risk: RiskLevel? = nil
    ) -> SSEFrame {
        var data: [String: JSONValue] = [
            "call_id": .string(callID),
            "name": .string(name),
        ]
        if let resultIsError {
            data["result_item"] = .object([
                "content": .array([]),
                "is_error": .bool(resultIsError),
                "trust": .string("external_untrusted"),
            ])
        }
        if let risk {
            data["risk"] = .string(risk.rawValue)
        }
        return SSEFrame(
            id: id,
            event: event,
            data: data
        )
    }

    private var retryableArgumentFailureOutcome: String {
        #"{"status":"failed","action":"memory.remember","reason_code":"tool.invalid_arguments.portability_ceiling","message":"Use contextual portability.","retryable":true,"remediation":"modify_arguments"}"#
    }

    private func retryableArgumentFailureFrame(id: Int, callID: String) -> SSEFrame {
        SSEFrame(
            id: id,
            event: "tool.call.failed",
            data: [
                "call_id": .string(callID),
                "name": .string("memory.remember"),
                "result_item": .object([
                    "content": .array([
                        .object([
                            "type": .string("text"),
                            "text": .string(retryableArgumentFailureOutcome),
                        ]),
                    ]),
                    "is_error": .bool(true),
                    "trust": .string("internal_tool"),
                ]),
            ]
        )
    }

    private func failedToolOutcomeFrame(
        id: Int,
        callID: String,
        status: String,
        reasonCode: String
    ) -> SSEFrame {
        let outcome =
            """
            {"status":"\(status)","action":"web.fetch","reason_code":"\(reasonCode)","message":"A stable message.","retryable":false,"remediation":"none"}
            """
        return SSEFrame(
            id: id,
            event: "tool.call.failed",
            data: [
                "call_id": .string(callID),
                "name": .string("web.fetch"),
                "result_item": .object([
                    "content": .array([
                        .object([
                            "type": .string("text"),
                            "text": .string(outcome),
                        ]),
                    ]),
                    "is_error": .bool(true),
                    "trust": .string("external_untrusted"),
                ]),
            ]
        )
    }

    // MARK: - ADR-0129 task permissions

    @Test
    func testTaskGrantEventsAreRecordedFromTheStream() throws {
        let reducer = RunStateReducer()
        let grantID = try #require(UUID(uuidString: "ecb511f1-2976-5326-9f73-9748dc26211f"))
        let created = try WireModelsTests.contract()["events"] as? [String: Any]
        let createdData = try #require(created?["browser.task_grant.created"] as? [String: Any])
        let createdFrame = SSEFrame(
            id: 7, event: "browser.task_grant.created",
            data: try JSONDecoder.server.decode(
                [String: JSONValue].self, from: JSONSerialization.data(withJSONObject: createdData)
            )
        )

        reducer.reduce(createdFrame)
        #expect(reducer.lastTaskGrantEvent == .created(grantID: grantID))
        #expect(RunStateReducer.taskGrantEvent(from: createdFrame) == .created(grantID: grantID))

        reducer.reduce(
            SSEFrame(
                id: 8, event: "browser.task_grant.ended",
                data: [
                    "grant_id": .string(grantID.uuidString), "reason": .string("revoked"),
                    "actions_used": .number(23), "typed_characters": .number(57),
                ]
            )
        )
        #expect(reducer.lastTaskGrantEvent == .ended(grantID: grantID, reason: "revoked"))
    }

    @Test
    func testAToolAllowedByATaskGrantRecordsTheKindAndTheView() throws {
        let reducer = RunStateReducer()
        let grantID = try #require(UUID(uuidString: "ecb511f1-2976-5326-9f73-9748dc26211f"))
        let events = try #require(try WireModelsTests.contract()["events"] as? [String: Any])
        var authorized = try #require(events["tool.call.authorized"] as? [String: Any])
        authorized["call_id"] = "call-browser-1"
        authorized["name"] = "browser.act"
        let frame = SSEFrame(
            id: 9, event: "tool.call.authorized",
            data: try JSONDecoder.server.decode(
                [String: JSONValue].self, from: JSONSerialization.data(withJSONObject: authorized)
            )
        )

        reducer.reduce(frame)

        let tool = try #require(reducer.tools.first { $0.callID == "call-browser-1" })
        #expect(tool.authorizationKind == "browser_task_grant")
        #expect(tool.authorizationView?["element_name"]?.stringValue == "el gato")
        #expect(tool.authorizationView?["view"]?.stringValue == "browser.act.v1")
        #expect(reducer.lastTaskGrantEvent == .used(grantID: grantID, use: 1))

        reducer.reduce(
            SSEFrame(
                id: 10, event: "tool.call.authorized",
                data: ["call_id": .string("call-plain"), "name": .string("sandbox.run_command")]
            )
        )
        let plain = try #require(reducer.tools.first { $0.callID == "call-plain" })
        #expect(plain.authorizationKind == nil)
        #expect(plain.authorizationView == nil)
        #expect(reducer.lastTaskGrantEvent == .used(grantID: grantID, use: 1))
    }

    private func summaryFrame(_ text: String, runID: UUID? = nil) -> SSEFrame {
        var data: [String: JSONValue] = ["text": .string(text), "is_summary": .bool(true)]
        if let runID { data["run_id"] = .string(runID.uuidString) }
        return SSEFrame(id: nil, event: "reasoning.delta", data: data)
    }

    @Test
    func testTheLatestSummaryHeadingBecomesTheThinkingTitle() {
        let reducer = RunStateReducer()
        for delta in [
            "**Considering travel", " trade-offs**\n\nI'm weighing", " the itinerary.",
            "**Planning day trips**\n\n", "Uji is quieter",
        ] {
            reducer.reduce(summaryFrame(delta))
        }
        #expect(reducer.reasoningTitle == "Planning day trips")
        #expect(reducer.reasoningActive)
        #expect(reducer.timeline.isEmpty)
    }

    @Test
    func testOnlyAPartsOwnShortHeadingBecomesATitle() {
        let reducer = RunStateReducer()
        reducer.reduce(summaryFrame("**Comparing towns**\n\nI prefer **Uji**\n"))
        #expect(reducer.reasoningTitle == "Comparing towns")
        let tooLong = String(repeating: "a", count: 81)
        reducer.reduce(summaryFrame("Done.**\(tooLong)**\n"))
        #expect(reducer.reasoningTitle == "Comparing towns")
    }

    @Test
    func testAHeadingFollowedBySpacesStillBecomesATitle() {
        let reducer = RunStateReducer()
        reducer.reduce(summaryFrame("**Checking sources** \t\n\nI'm reading"))
        #expect(reducer.reasoningTitle == "Checking sources")
        let longest = String(repeating: "a", count: 80)
        reducer.reduce(summaryFrame("**\(longest)**" + String(repeating: " ", count: 12) + "\n"))
        #expect(reducer.reasoningTitle == longest)
    }

    @Test
    func testRawReasoningNeverBecomesATitle() {
        let reducer = RunStateReducer()
        reducer.reduce(
            SSEFrame(
                id: nil,
                event: "reasoning.delta",
                data: ["text": .string("**Private heading**"), "is_summary": .bool(false)]
            )
        )
        #expect(reducer.reasoningTitle == nil)
        #expect(reducer.reasoningActive)
    }

    @Test
    func testTheThinkingTitleClearsWhenTheAnswerStarts() {
        let reducer = RunStateReducer()
        reducer.reduce(summaryFrame("**Checking sources**\n\n"))
        reducer.reduce(SSEFrame(id: nil, event: "message.delta", data: ["text": .string("Here")]))
        #expect(reducer.reasoningTitle == nil)
        #expect(!reducer.reasoningActive)
    }

    @Test
    func testRepeatedReasoningFramesPublishOnlyWhatChanges() {
        let reducer = RunStateReducer()
        let runID = UUID()
        var publishes = 0
        let watcher = reducer.objectWillChange.sink { publishes += 1 }
        reducer.reduce(summaryFrame("**Reading the question**\n\n", runID: runID))
        let afterTitle = publishes
        for _ in 0..<20 {
            reducer.reduce(summaryFrame("more detail ", runID: runID))
        }
        watcher.cancel()
        #expect(publishes == afterTitle)
    }

    @Test
    func testTheActivityLabelNamesTheThinkingStep() {
        #expect(
            RunActivity.label(
                isSending: false, runStatus: .running, reasoningActive: true,
                reasoningTitle: "Planning day trips"
            ) == "Thinking: Planning day trips"
        )
        #expect(
            RunActivity.label(
                isSending: false, runStatus: .running, reasoningActive: true, reasoningTitle: nil
            ) == "Reasoning…"
        )
        #expect(
            RunActivity.label(
                isSending: false, runStatus: .running, reasoningActive: false, reasoningTitle: nil
            ) == "Working…"
        )
        #expect(
            RunActivity.label(
                isSending: false, runStatus: .completed, reasoningActive: false,
                reasoningTitle: nil
            ) == nil
        )
        #expect(
            RunActivity.label(
                isSending: true, runStatus: .running, reasoningActive: true, reasoningTitle: "X"
            ) == "Sending…"
        )
    }

    /// What the dock shows above the composer: a pending approval or a
    /// question, and nothing once the approval has been answered.
    @Test
    func aPendingApprovalOrQuestionDocksAttention() throws {
        let reducer = RunStateReducer()
        #expect(!reducer.docksAttention)

        reducer.mergeApproval(try WireModelsTests.contractApproval("resolved_for_task"))
        #expect(!reducer.docksAttention)

        let waiting = RunStateReducer()
        waiting.mergeApproval(try WireModelsTests.contractApproval("offered"))
        #expect(waiting.docksAttention)

        let runID = UUID()
        reducer.begin(runID: runID, status: .waitingForUser)
        reducer.reduce(
            SSEFrame(
                id: 1,
                event: "run.waiting_for_user",
                data: [
                    "run_id": .string(runID.uuidString),
                    "question_id": .string(UUID().uuidString),
                    "question": .string("Which day?"),
                ]
            )
        )
        #expect(reducer.docksAttention)
    }

    /// A run parked with nothing left for the owner to decide is still working:
    /// an answered approval resuming, or a delegated child, whose wait reuses
    /// the waiting-for-approval status (runtime-loop.md).
    @Test
    func aParkedRunWithNothingLeftToDecideShowsItIsWorking() {
        #expect(
            RunActivity.label(
                isSending: false, runStatus: .waitingForApproval, awaitingApproval: false,
                reasoningActive: false, reasoningTitle: nil
            ) == "Working…"
        )
        #expect(
            RunActivity.label(
                isSending: false, runStatus: .waitingForApproval, awaitingApproval: true,
                reasoningActive: false, reasoningTitle: nil
            ) == nil
        )
        #expect(
            RunActivity.label(
                isSending: false, runStatus: .waitingForUser, awaitingApproval: false,
                reasoningActive: false, reasoningTitle: nil
            ) == nil
        )
    }

    @Test
    func theConversationStatusNamesOnlyWhatTheRunNeedsFromTheOwner() {
        #expect(
            ConversationStatus.label(runStatus: .waitingForApproval, awaitingApproval: true)
                == "Needs your approval"
        )
        #expect(ConversationStatus.label(runStatus: .waitingForApproval, awaitingApproval: false) == nil)
        #expect(ConversationStatus.label(runStatus: .waitingForUser, awaitingApproval: false) == "Needs your answer")
        // ADR-0280: a sign-in pause asks for a sign-in, not an answer.
        #expect(
            ConversationStatus.label(runStatus: .waitingForUser, awaitingApproval: false, awaitingSignIn: true)
                == "Needs you to sign in"
        )
        // A pending card left behind by a run that moved on asks for nothing.
        for status: RunStatus? in [nil, .queued, .running, .completed, .failed, .cancelled] {
            #expect(ConversationStatus.label(runStatus: status, awaitingApproval: true) == nil)
        }
    }
}
