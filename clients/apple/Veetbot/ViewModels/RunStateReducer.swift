import Combine
import Foundation

public struct TimelineItem: Identifiable, Sendable {
    public enum Role: Sendable { case user, assistant }

    public let id: String
    public let role: Role
    public var content: [ContentBlock]
    public var isStreaming: Bool
    /// ADR-0324: a follow-up the working run has not read yet.
    public var isAwaitingRead: Bool

    public init(
        id: String, role: Role, content: [ContentBlock], isStreaming: Bool = false,
        isAwaitingRead: Bool = false
    ) {
        self.id = id
        self.role = role
        self.content = content
        self.isStreaming = isStreaming
        self.isAwaitingRead = isAwaitingRead
    }

    public var text: String {
        content.compactMap(\.text).joined(separator: "\n")
    }
}

public enum ToolActivityStatus: String, Sendable {
    case queued
    case running
    case awaitingApproval = "awaiting approval"
    case completed
    case needsCorrection = "needs correction"
    case correctedAndRetried = "corrected and retried"
    case rejected
    case unavailable
    case failed
    case denied
    case uncertain
}

public struct ToolActivity: Identifiable, Sendable {
    public let callID: String
    public var name: String
    public var status: ToolActivityStatus
    public var arguments: [String: JSONValue]
    public var result: ToolResultView?
    public var sideEffect: SideEffectClass?
    public var risk: RiskLevel?
    public var approvalID: UUID?
    public var browserDiagnostics: BrowserActivityDiagnostics? = nil
    public var browserProgress: BrowserActivityProgress? = nil
    /// How the call was allowed without a card, such as
    /// `browser_task_grant`, and the view of what it did (ADR-0129 G7).
    public var authorizationKind: String? = nil
    public var authorizationView: [String: JSONValue]? = nil
    fileprivate var hasKnownName: Bool
    /// Whether the owner has already decided this call's approval.
    fileprivate var approvalSettled = false

    public var id: String { callID }

    /// Whether a task permission allowed this call without a card.
    public var allowedByTaskGrant: Bool { authorizationKind == "browser_task_grant" }

    /// What a call a task permission allowed did, from its recorded view
    /// (ADR-0129 G7). Website text is quoted as such.
    public var taskGrantSummary: String? {
        guard allowedByTaskGrant, let authorizationView,
            let view = BrowserActionApprovalArguments(arguments: authorizationView), view.described
        else { return nil }
        let host = view.pageOrigin.flatMap { URL(string: $0)?.host } ?? ""
        let page = host + (view.pagePath ?? "")
        let element = [view.elementRole, view.elementName.map { "“\($0)”" }]
            .compactMap { $0 }.joined(separator: " ")
        let target = element.isEmpty ? "on \(page)" : "\(element) on \(page)"
        switch view.kind {
        case "click": return "Click \(target)"
        case "type":
            let sensitive = ["password", "one_time_code", "payment"].contains(view.field ?? "")
            let typed = view.text.flatMap { sensitive || $0 == "[REDACTED]" ? nil : $0 }
            return "Type into \(target): " + (typed.map { "“\($0)”" } ?? "hidden text")
        case "select": return "Choose “\(view.option ?? "")” in \(target)"
        case "check": return "Toggle \(target)"
        case "press": return "Press \(view.key ?? "a key") on \(page)"
        case "scroll": return "Scroll \(page)"
        default: return "Act on \(target)"
        }
    }

    /// Summarize a collapsed call while preserving its target, permission, and outcome.
    public func activitySummary(detail: String?, at date: Date) -> String {
        var parts = [name]
        if let detail { parts.append(detail) }
        if allowedByTaskGrant { parts.append("Allowed by task permission") }
        parts.append(presentationStatus.rawValue.capitalized)
        if let browserProgress { parts.append(browserProgress.summary(at: date)) }
        return parts.joined(separator: " · ")
    }

    /// Present error-bearing completed calls as failed without rewriting their wire status.
    public var presentationStatus: ToolActivityStatus {
        status == .completed && result?.isError == true
            ? .failed : status
    }
    /// Select terminal tool outcomes that can be grouped without hiding a pending approval.
    fileprivate var isBundleCandidate: Bool {
        guard hasKnownName else { return false }
        if approvalID != nil {
            guard approvalSettled else { return false }
            // A refusal the owner made at the approval is no surprise to surface.
            if presentationStatus == .denied { return true }
        }
        return [
            .completed, .rejected, .unavailable, .failed, .needsCorrection, .correctedAndRetried,
        ].contains(presentationStatus)
    }
}

public struct ToolActivityBundle: Identifiable, Sendable {
    public let activities: [ToolActivity]

    public init?(activities: [ToolActivity]) {
        guard activities.count > 1, activities.allSatisfy(\.isBundleCandidate)
        else { return nil }
        self.activities = activities
    }

    public var id: String { activities[0].callID }
    public var count: Int { activities.count }
    public var highestRisk: RiskLevel? {
        activities.compactMap(\.risk).max {
            Self.riskRank($0) < Self.riskRank($1)
        }
    }
    /// Describe the bundle count and each represented outcome.
    public var summary: String {
        let title = "\(count) tool calls"
        let statuses: [ToolActivityStatus] = [
            .completed, .correctedAndRetried, .needsCorrection, .rejected, .unavailable, .failed,
            .denied,
        ]
        let outcomes = statuses.compactMap { status -> (Int, String)? in
            let matchingCount = activities.filter { $0.presentationStatus == status }.count
            return matchingCount > 0 ? (matchingCount, status.rawValue.capitalized) : nil
        }
        if outcomes.count == 1 { return "\(title) · \(outcomes[0].1)" }
        return ([title] + outcomes.map { "\($0.0) \($0.1)" }).joined(separator: " · ")
    }

    private static func riskRank(_ risk: RiskLevel) -> Int {
        switch risk {
        case .low: 0
        case .medium: 1
        case .high: 2
        case .critical: 3
        }
    }
}

public enum ConversationActivity: Identifiable, Sendable {
    case message(TimelineItem)
    case tool(ToolActivity)
    case toolBundle(ToolActivityBundle)

    public var id: String {
        switch self {
        case .message(let item): "message:\(item.id)"
        case .tool(let activity): "tool:\(activity.id)"
        case .toolBundle(let bundle): "tool:\(bundle.id)"
        }
    }
}

/// What the run stream said about the session's task permission (ADR-0129).
public enum TaskGrantEvent: Equatable, Sendable {
    case created(grantID: UUID)
    case ended(grantID: UUID, reason: String)
    /// A call the permission allowed; `use` is its running count.
    case used(grantID: UUID, use: Int?)
}

public struct ClarifyingQuestionPrompt: Identifiable, Sendable {
    public let questionID: UUID
    public let runID: UUID
    public let question: String
    /// Set when the question is the runtime's sign-in pause (ADR-0280).
    public var signIn: BrowserSignInPause? = nil

    public var id: UUID { questionID }
    /// The run resumes on a verified sign-in to a saved website, not on a reply.
    public func awaitsVerifiedSignIn(at now: Date = Date()) -> Bool {
        guard let signIn, signIn.profileID != nil else { return false }
        return signIn.expiresAt.map { now < $0 } ?? true
    }

    /// Past the run's own deadline neither a sign-in nor a reply can continue it.
    public func runDeadlinePassed(at now: Date = Date()) -> Bool {
        signIn?.runDeadlineAt.map { now >= $0 } ?? false
    }

    /// Whether a typed reply can continue the run now.
    public func acceptsReply(at now: Date = Date()) -> Bool {
        !awaitsVerifiedSignIn(at: now) && !runDeadlinePassed(at: now)
    }
}

/// The website a sign-in pause waits on, from the server's trusted wait. Both
/// fields are absent when the run waits for a reply instead.
public struct BrowserSignInPause: Equatable, Sendable {
    public let profileID: UUID?
    public let origin: String?
    /// When the server stops resuming the run by itself.
    public var expiresAt: Date? = nil
    /// When the run itself ends, if it has a deadline.
    public var runDeadlineAt: Date? = nil

    public var host: String? { origin.flatMap { URL(string: $0)?.host } }
}

/// A follow-up shown as waiting, and the server's identifier once it accepted it.
private struct FollowUp {
    let itemID: String
    var pendingInputID: UUID?
    var orphaned = false
}

@MainActor
public final class RunStateReducer: ObservableObject {
    @Published public private(set) var timeline: [TimelineItem] = []
    @Published public private(set) var tools: [ToolActivity] = []
    @Published public private(set) var approvals: [ApprovalView] = []
    @Published public private(set) var workingState: WorkingStateView?
    @Published public private(set) var clarifyingQuestion: ClarifyingQuestionPrompt?
    @Published private(set) var resumedAfterSignIn = false
    @Published public private(set) var runStatus: RunStatus?
    @Published public private(set) var activeRunID: UUID?
    @Published public private(set) var reasoningActive = false
    @Published public private(set) var reasoningTitle: String?
    @Published public private(set) var failure: RunFailureView?
    /// The latest task-permission event the stream carried.
    @Published public private(set) var lastTaskGrantEvent: TaskGrantEvent?

    private var persistedSequences: Set<Int> = []
    private var pendingUserMessageID: String?
    /// ADR-0324: follow-ups shown as waiting, in the order they were sent.
    private var followUps: [FollowUp] = []
    private var readFollowUpIDs: Set<UUID> = []
    private var streamingMessageID: String?
    private var toolIndex: [String: Int] = [:]
    private var pendingApprovalIDs: Set<UUID> = []
    private var activityOrder: [ConversationActivityReference] = []
    /// The durable event sequence behind each placed activity, when it has one.
    private var activitySequences: [ConversationActivityReference: Int] = [:]
    private var summaryHeadings = ReasoningSummaryHeadings()

    public init() {}

    /// Copy a fully reduced snapshot without exposing its intermediate replay states.
    func replace(with snapshot: RunStateReducer) {
        timeline = snapshot.timeline
        tools = snapshot.tools
        approvals = snapshot.approvals
        workingState = snapshot.workingState
        clarifyingQuestion = snapshot.clarifyingQuestion
        resumedAfterSignIn = snapshot.resumedAfterSignIn
        runStatus = snapshot.runStatus
        activeRunID = snapshot.activeRunID
        reasoningActive = snapshot.reasoningActive
        reasoningTitle = snapshot.reasoningTitle
        failure = snapshot.failure
        lastTaskGrantEvent = snapshot.lastTaskGrantEvent
        persistedSequences = snapshot.persistedSequences
        pendingUserMessageID = snapshot.pendingUserMessageID
        followUps = snapshot.followUps
        readFollowUpIDs = snapshot.readFollowUpIDs
        streamingMessageID = snapshot.streamingMessageID
        toolIndex = snapshot.toolIndex
        pendingApprovalIDs = snapshot.pendingApprovalIDs
        activityOrder = snapshot.activityOrder
        activitySequences = snapshot.activitySequences
        summaryHeadings = snapshot.summaryHeadings
    }

    public var isRunActive: Bool { runStatus?.isActive == true }
    public var needsApprovalIDs: [UUID] { Array(pendingApprovalIDs) }
    /// Whether a card waits on the owner above the composer: an approval or a question.
    public var docksAttention: Bool {
        clarifyingQuestion != nil || approvals.contains { $0.status.isPending }
    }
    /// Interleave messages and tool activity, then group eligible adjacent tool outcomes.
    public var activityTimeline: [ConversationActivity] {
        let activities = activityOrder.compactMap { reference in
            switch reference {
            case .message(let id):
                return timeline.first(where: { $0.id == id }).map(ConversationActivity.message)
            case .tool(let callID):
                guard let index = toolIndex[callID], tools.indices.contains(index) else {
                    return nil
                }
                return .tool(tools[index])
            }
        }
        return bundleSuccessiveTools(activities)
    }

    /// The task-permission event a frame carries, if any.
    public static func taskGrantEvent(from frame: SSEFrame) -> TaskGrantEvent? {
        switch frame.event {
        case "browser.task_grant.created":
            return frame.data["grant_id"]?.stringValue.flatMap(UUID.init(uuidString:))
                .map { .created(grantID: $0) }
        case "browser.task_grant.ended":
            guard let grantID = frame.data["grant_id"]?.stringValue.flatMap(UUID.init(uuidString:))
            else { return nil }
            return .ended(grantID: grantID, reason: frame.data["reason"]?.stringValue ?? "")
        case "tool.call.authorized":
            guard frame.data["authorization_kind"]?.stringValue == "browser_task_grant",
                let grantID = frame.data["authorization_ref"]?.stringValue
                    .flatMap(UUID.init(uuidString:))
            else { return nil }
            return .used(grantID: grantID, use: frame.data["authorization_use"]?.intValue)
        default:
            return nil
        }
    }

    public func reset() {
        resumedAfterSignIn = false
        lastTaskGrantEvent = nil
        timeline = []
        tools = []
        approvals = []
        workingState = nil
        clarifyingQuestion = nil
        runStatus = nil
        activeRunID = nil
        reasoningActive = false
        reasoningTitle = nil
        summaryHeadings = ReasoningSummaryHeadings()
        failure = nil
        persistedSequences = []
        pendingUserMessageID = nil
        followUps = []
        readFollowUpIDs = []
        streamingMessageID = nil
        toolIndex = [:]
        pendingApprovalIDs = []
        activityOrder = []
        activitySequences = [:]
    }

    public func restore(messages: [SessionMessageView]) {
        reset()
        merge(messages: messages)
    }

    func merge(messages: [SessionMessageView]) {
        for message in messages.sorted(by: { $0.sequence < $1.sequence }) {
            guard persistedSequences.insert(message.sequence).inserted else { continue }
            let id = "event-\(message.sequence)"
            let role: TimelineItem.Role = message.role == .user ? .user : .assistant
            place(.message(id), sequence: message.sequence)
            timeline.append(
                TimelineItem(id: id, role: role, content: message.content)
            )
        }
    }

    /// Apply an authoritative point read without carrying progress across run transitions.
    public func seed(run: RunView) {
        if activeRunID != run.id || (run.status != .queued && run.status != .running) {
            resumedAfterSignIn = false
        }
        if activeRunID != run.id || run.status != .running { clearBrowserProgress() }
        let historicalDeadline = activeRunID == run.id && runStatus == .cancelled
            && run.status == .cancelled && failure?.reason == .deadlineExceeded
            && run.failure == nil
        activeRunID = run.id
        runStatus = run.status
        if !historicalDeadline { failure = run.failure }
        if run.status != .waitingForUser { clarifyingQuestion = nil }
        // ADR-0324: what another device, or this one before a restart, left waiting.
        for held in run.pendingInputs ?? []
        where !readFollowUpIDs.contains(held.id)
            && !followUps.contains(where: { $0.pendingInputID == held.id })
        {
            addFollowUp(
                itemID: "pending-input-\(held.id.uuidString.lowercased())",
                content: held.content, pendingInputID: held.id
            )
        }
    }

    /// Only an accepted answer retires its own card. The stream may already
    /// have advanced to another question or finished while the reply was in flight.
    func acceptedAnswer(questionID: UUID, runID: UUID, status: RunStatus) {
        guard activeRunID == runID, clarifyingQuestion?.questionID == questionID else { return }
        clarifyingQuestion = nil
        begin(runID: runID, status: status)
    }

    /// Begin or refresh a run, retaining live progress only for the same running task.
    public func begin(runID: UUID, status: RunStatus) {
        if activeRunID != runID || (status != .queued && status != .running) {
            resumedAfterSignIn = false
        }
        if activeRunID != runID || status != .running { clearBrowserProgress() }
        activeRunID = runID
        runStatus = status
        failure = nil
    }

    func beginPendingUserMessage(content: [ContentBlock], submissionID: String) {
        guard pendingUserMessageID == nil else { return }
        let id = "pending-user-\(submissionID)"
        pendingUserMessageID = id
        activityOrder.append(.message(id))
        timeline.append(TimelineItem(id: id, role: .user, content: content))
    }

    // MARK: - Follow-ups to a working run (ADR-0324)

    public var hasUnreadFollowUps: Bool { !followUps.isEmpty }

    /// Show a follow-up as waiting, before the server has accepted it.
    func beginFollowUp(content: [ContentBlock], submissionID: String) {
        addFollowUp(itemID: "pending-user-\(submissionID)", content: content, pendingInputID: nil)
    }

    /// Record the identifier the server gave an accepted follow-up.
    func confirmFollowUp(submissionID: String, pendingInputID: UUID) {
        let itemID = "pending-user-\(submissionID)"
        guard let index = followUps.firstIndex(where: { $0.itemID == itemID }) else { return }
        if readFollowUpIDs.contains(pendingInputID) {
            // The run read it before the acceptance arrived; its message is already placed.
            removeFollowUp(at: index)
        } else if followUps.contains(where: { $0.pendingInputID == pendingInputID }) {
            // A run snapshot listed it while the acceptance was in flight: one
            // waiting bubble is enough, and the snapshot's already has the id.
            removeFollowUp(at: index)
        } else {
            followUps[index].pendingInputID = pendingInputID
        }
    }

    func discardFollowUp(submissionID: String) {
        let itemID = "pending-user-\(submissionID)"
        guard let index = followUps.firstIndex(where: { $0.itemID == itemID }) else { return }
        removeFollowUp(at: index)
    }

    /// The server started a new run from it instead: it is that run's optimistic message.
    func adoptFollowUpAsMessage(submissionID: String) {
        let itemID = "pending-user-\(submissionID)"
        guard let index = followUps.firstIndex(where: { $0.itemID == itemID }) else { return }
        followUps.remove(at: index)
        if let timelineIndex = timeline.firstIndex(where: { $0.id == itemID }) {
            timeline[timelineIndex].isAwaitingRead = false
        }
        if pendingUserMessageID == nil { pendingUserMessageID = itemID }
    }

    /// The run these follow-ups waited for has ended. Whatever the next run
    /// does not carry was dropped; a follow-up sent later belongs to that run.
    func markUnreadFollowUpsOrphaned() {
        for index in followUps.indices { followUps[index].orphaned = true }
    }

    /// Remove the follow-ups the ended run left and return their words, in order.
    func dropOrphanedFollowUps() -> [String] {
        var texts: [String] = []
        for followUp in followUps where followUp.orphaned {
            if let text = timeline.first(where: { $0.id == followUp.itemID })?.text, !text.isEmpty {
                texts.append(text)
            }
        }
        while let index = followUps.firstIndex(where: \.orphaned) { removeFollowUp(at: index) }
        return texts
    }

    /// Remove every follow-up no run read and return their words, in order.
    func dropUnreadFollowUps() -> [String] {
        let texts = followUps.compactMap { followUp in
            timeline.first { $0.id == followUp.itemID }?.text
        }
        while !followUps.isEmpty { removeFollowUp(at: 0) }
        return texts.filter { !$0.isEmpty }
    }

    private func addFollowUp(itemID: String, content: [ContentBlock], pendingInputID: UUID?) {
        guard !followUps.contains(where: { $0.itemID == itemID }) else { return }
        followUps.append(FollowUp(itemID: itemID, pendingInputID: pendingInputID))
        activityOrder.append(.message(itemID))
        timeline.append(
            TimelineItem(id: itemID, role: .user, content: content, isAwaitingRead: true)
        )
    }

    private func removeFollowUp(at index: Int) {
        let itemID = followUps.remove(at: index).itemID
        timeline.removeAll { $0.id == itemID }
        activityOrder.removeAll { $0 == .message(itemID) }
    }

    /// Take a read or carried follow-up's waiting bubble away; its message follows.
    private func settleFollowUps(for frame: SSEFrame) {
        var settled: [UUID] = []
        if let read = frame.data["pending_input_id"]?.stringValue.flatMap(UUID.init(uuidString:)) {
            settled.append(read)
        }
        if case .array(let carried)? = frame.data["pending_input_ids"] {
            settled += carried.compactMap { $0.stringValue.flatMap(UUID.init(uuidString:)) }
        }
        for pendingInputID in settled {
            readFollowUpIDs.insert(pendingInputID)
            if let index = followUps.firstIndex(where: { $0.pendingInputID == pendingInputID }) {
                removeFollowUp(at: index)
            }
        }
    }

    func discardPendingUserMessage(submissionID: String) {
        let id = "pending-user-\(submissionID)"
        guard pendingUserMessageID == id else { return }
        timeline.removeAll { $0.id == id }
        activityOrder.removeAll { reference in
            if case .message(let messageID) = reference {
                return messageID == id
            }
            return false
        }
        pendingUserMessageID = nil
    }

    /// Reduce durable events once and admit transient progress without changing replay state.
    public func reduce(_ frame: SSEFrame) {
        if frame.event == "tool.call.progress" {
            reduceBrowserProgress(frame)
            return
        }
        if let id = frame.id {
            guard persistedSequences.insert(id).inserted else {
                // A restored message is not reduced twice, but its replay still
                // says which follow-up it was (ADR-0324).
                if frame.event == "user.message.created" { settleFollowUps(for: frame) }
                return
            }
        }
        let previousRunID = activeRunID
        defer {
            if activeRunID != previousRunID || runStatus != .running { clearBrowserProgress() }
            if resumedAfterSignIn && (activeRunID != previousRunID || (runStatus != .queued && runStatus != .running)) {
                resumedAfterSignIn = false
            }
        }
        let runID = frame.data["run_id"]?.stringValue.flatMap(UUID.init(uuidString:))
        // The server has requeued this question's run. A saved login alone
        // does not mean the task resumed, and a worker may not have claimed it yet.
        if frame.event == "browser.authentication.resumed" {
            guard let runID, runID == activeRunID, runStatus == .waitingForUser,
                let prompt = clarifyingQuestion, prompt.runID == runID,
                frame.data["question_id"]?.stringValue.flatMap(UUID.init(uuidString:)) == prompt.questionID
            else { return }
            clarifyingQuestion = nil
            endReasoning()
            runStatus = .queued
            resumedAfterSignIn = true
            return
        }
        // Streamed frames arrive many times a second; publish only what changed.
        if let runID, runID != activeRunID { activeRunID = runID }
        if let event = Self.taskGrantEvent(from: frame) { lastTaskGrantEvent = event }

        switch frame.event {
        case "session.created":
            break
        case "user.message.created":
            appendUserMessage(frame)
        case "run.queued":
            runStatus = .queued
        case "run.started", "run.resumed", "run.claimed":
            runStatus = .running
            clarifyingQuestion = nil
        case "message.delta":
            appendDelta(frame.data["text"]?.stringValue)
        case "reasoning.delta", "reasoning.summary.delta":
            // Raw reasoning text is discarded at the reducer boundary. A provider's
            // summary contributes only the heading of its latest part (ADR-0144).
            if !reasoningActive { reasoningActive = true }
            if frame.data["is_summary"]?.boolValue == true,
                let heading = summaryHeadings.consume(frame.data["text"]?.stringValue ?? ""),
                heading != reasoningTitle
            {
                reasoningTitle = heading
            }
        case "assistant.message.completed":
            endReasoning()
            if let message = frame.data["message"] {
                reconcileAssistantMessage(message, from: frame)
            }
        case "model.response.completed":
            endReasoning()
            reduceModelResponse(frame)
        case "tool.call.proposed":
            updateTool(from: frame, status: .queued)
        case "tool.call.authorized", "tool.call.started":
            updateTool(from: frame, status: .running)
        case "tool.call.completed":
            updateTool(from: frame, status: .completed)
        case "tool.call.failed":
            updateTool(from: frame, status: .failed)
        case "tool.call.denied":
            updateTool(from: frame, status: .denied)
        case "tool.call.uncertain":
            updateTool(from: frame, status: .uncertain)
        case "approval.requested":
            if let id = approvalID(from: frame.data) { pendingApprovalIDs.insert(id) }
        case "approval.resolved":
            if let id = approvalID(from: frame.data) { pendingApprovalIDs.remove(id) }
        case "context.working_state.updated":
            reduceWorkingState(frame.data["working_state"])
        case "run.waiting_for_approval":
            runStatus = .waitingForApproval
            if let id = approvalID(from: frame.data) { pendingApprovalIDs.insert(id) }
        case "run.waiting_for_user":
            runStatus = .waitingForUser
            reduceQuestion(frame, runID: runID)
        case "run.completed":
            if let final = frame.data["final_message"] {
                reconcileAssistantMessage(final, from: frame)
            }
            transitionToTerminal(.completed)
        case "run.failed":
            failure = frame.data["failure"].flatMap { decode(RunFailureView.self, from: $0) }
            transitionToTerminal(.failed)
        case "run.cancelled":
            if frame.data["reason"]?.stringValue == "deadline" {
                failure = RunFailureView(
                    reason: .deadlineExceeded,
                    message: "The run ran out of time before producing an answer. Retry the request to continue.",
                    stepNumber: nil, attemptNumber: nil, occurredAt: Date()
                )
            }
            transitionToTerminal(.cancelled)
        default:
            break
        }
    }

    public func mergeApproval(_ approval: ApprovalView) {
        if let index = approvals.firstIndex(where: { $0.id == approval.id }) {
            // First resolution wins on the server. An older in-flight read must
            // not restore the controls after the owner has already decided.
            if !approvals[index].status.isPending && approval.status.isPending { return }
            approvals[index] = approval
        } else {
            approvals.append(approval)
            approvals.sort { $0.createdAt < $1.createdAt }
        }
        if approval.status.isPending {
            pendingApprovalIDs.insert(approval.id)
        } else {
            pendingApprovalIDs.remove(approval.id)
        }
        let associatedCallID =
            tools.last(where: { $0.approvalID == approval.id })?.callID
            ?? tools.reversed().first(where: {
                $0.name == approval.toolName
                    && $0.approvalID == nil
                    && [.queued, .running, .awaitingApproval].contains($0.status)
            })?.callID
        if let callID = associatedCallID {
            updateTool(callID: callID) { tool in
                tool.status = approval.status.isPending ? .awaitingApproval : tool.status
                tool.arguments = approval.arguments
                tool.risk = RiskLevel(rawValue: approval.risk.lowercased())
                tool.approvalID = approval.id
                tool.approvalSettled = !approval.status.isPending
            }
        }
    }

    public func removeApproval(_ approvalID: UUID) {
        pendingApprovalIDs.remove(approvalID)
        approvals.removeAll { $0.id == approvalID }
    }

    private func appendUserMessage(_ frame: SSEFrame) {
        guard let content = frame.data["content"].flatMap({ decode([ContentBlock].self, from: $0) })
        else { return }
        let id = frameID(frame)
        settleFollowUps(for: frame)
        if let pendingUserMessageID,
            let timelineIndex = timeline.firstIndex(where: { $0.id == pendingUserMessageID })
        {
            timeline[timelineIndex] = TimelineItem(id: id, role: .user, content: content)
            if let activityIndex = activityOrder.firstIndex(where: { reference in
                if case .message(let messageID) = reference {
                    return messageID == pendingUserMessageID
                }
                return false
            }) {
                activityOrder[activityIndex] = .message(id)
                activitySequences[.message(id)] = frame.id
            }
            self.pendingUserMessageID = nil
            return
        }
        place(.message(id), sequence: frame.id)
        timeline.append(
            TimelineItem(id: id, role: .user, content: content)
        )
    }

    private func appendDelta(_ text: String?) {
        guard let text, !text.isEmpty else { return }
        endReasoning()
        if let streamingMessageID,
            let index = timeline.firstIndex(where: { $0.id == streamingMessageID })
        {
            let previous = timeline[index].text
            timeline[index].content = [.text(previous + text)]
        } else {
            let id = "transient-assistant-\(UUID().uuidString)"
            streamingMessageID = id
            activityOrder.append(.message(id))
            timeline.append(
                TimelineItem(id: id, role: .assistant, content: [.text(text)], isStreaming: true)
            )
        }
    }

    private func reconcileAssistantMessage(_ value: JSONValue, from frame: SSEFrame) {
        guard let message = decode(AssistantMessagePayload.self, from: value) else { return }
        if let streamingMessageID,
            let index = timeline.firstIndex(where: { $0.id == streamingMessageID })
        {
            timeline[index].content = message.content
            timeline[index].isStreaming = false
            self.streamingMessageID = nil
            return
        }
        guard !timeline.contains(where: { $0.role == .assistant && $0.content == message.content })
        else { return }
        let id = frameID(frame)
        place(.message(id), sequence: frame.id)
        timeline.append(
            TimelineItem(id: id, role: .assistant, content: message.content)
        )
    }

    private func reduceModelResponse(_ frame: SSEFrame) {
        guard let items = frame.data["conversation_items"]?.arrayValue else { return }
        for item in items {
            guard let object = item.objectValue, object["kind"]?.stringValue == "tool_call" else {
                continue
            }
            let callID = object["call_id"]?.stringValue ?? "tool-\(tools.count)"
            let suppliedName = object["name"]?.stringValue
            let name = suppliedName ?? "tool"
            let arguments = object["arguments"]?.objectValue ?? [:]
            ensureTool(
                callID: callID,
                name: name,
                hasKnownName: suppliedName != nil,
                status: .queued,
                sequence: frame.id
            )
            updateTool(callID: callID) { tool in
                tool.arguments = arguments
                if let suppliedName {
                    tool.name = suppliedName
                    tool.hasKnownName = true
                }
            }
        }
    }

    /// Accept only bounded progress for the current running browser call.
    private func reduceBrowserProgress(_ frame: SSEFrame) {
        guard frame.id == nil,
            let runID = frame.data["run_id"]?.stringValue.flatMap(UUID.init(uuidString:)),
            runID == activeRunID, runStatus == .running,
            let callID = frame.data["call_id"]?.stringValue,
            let index = toolIndex[callID], tools[index].status == .running,
            let name = frame.data["name"]?.stringValue, name == tools[index].name,
            ["browser.navigate", "browser.observe", "browser.act", "browser.upload"].contains(name),
            let payload = frame.data["browser_progress"],
            let fields = payload.objectValue,
            Set(fields.keys) == Set(["version", "phase", "placement", "elapsed_ms"]),
            let progress = decode(BrowserActivityProgress.self, from: payload), progress.isValid
        else { return }
        updateTool(callID: callID) { $0.browserProgress = progress }
    }

    /// Apply the authoritative call update and retire any previous transient phase.
    private func updateTool(from frame: SSEFrame, status: ToolActivityStatus) {
        let suppliedName =
            frame.data["name"]?.stringValue
            ?? frame.data["tool_name"]?.stringValue
        let name = suppliedName ?? "tool"
        let runID =
            frame.data["run_id"]?.stringValue
            ?? activeRunID?.uuidString
            ?? "unknown-run"
        let callID = frame.data["call_id"]?.stringValue ?? "tool-\(runID)-\(name)"
        let result = frame.data["result_item"].flatMap({
            decode(ToolResultPayload.self, from: $0)
        })
        let presentedStatus =
            status == .failed
            ? result?.failurePresentationStatus ?? status
            : status
        ensureTool(
            callID: callID,
            name: name,
            hasKnownName: suppliedName != nil,
            status: presentedStatus,
            sequence: frame.id
        )
        updateTool(callID: callID) { tool in
            tool.status = presentedStatus
            tool.browserProgress = nil
            if let suppliedName {
                tool.name = suppliedName
                tool.hasKnownName = true
            }
            if let arguments = frame.data["arguments"]?.objectValue {
                tool.arguments = arguments
            }
            if let value = frame.data["side_effect"]?.stringValue {
                tool.sideEffect = SideEffectClass(rawValue: value)
            }
            if let value = frame.data["risk"]?.stringValue {
                tool.risk = RiskLevel(rawValue: value.lowercased())
            }
            if let kind = frame.data["authorization_kind"]?.stringValue {
                tool.authorizationKind = kind
            }
            if let view = frame.data["authorization_view"]?.objectValue {
                tool.authorizationView = view
            }
            if let payload = frame.data["browser_diagnostics"] {
                let report = decode(BrowserActivityDiagnostics.self, from: payload)
                tool.browserDiagnostics = name.hasPrefix("browser.") && report?.isValid == true
                    ? report : nil
            }
            if let result {
                tool.result = ToolResultView(
                    content: result.content,
                    trust: result.trust,
                    isError: result.isError,
                    structured: frame.data["structured_result"]?.objectValue
                )
            }
        }
        if presentedStatus == .completed {
            markImmediatelyPreviousCorrectionRecovered(
                before: callID,
                toolName: toolIndex[callID].map { tools[$0].name } ?? name
            )
        }
    }

    private func markImmediatelyPreviousCorrectionRecovered(
        before callID: String,
        toolName: String
    ) {
        guard
            let currentActivityIndex = activityOrder.lastIndex(where: {
                guard case .tool(let candidateID) = $0 else { return false }
                return candidateID == callID
            }),
            currentActivityIndex > activityOrder.startIndex
        else { return }
        let previousActivityIndex = activityOrder.index(before: currentActivityIndex)
        guard
            case .tool(let previousCallID) = activityOrder[previousActivityIndex],
            let previousToolIndex = toolIndex[previousCallID],
            tools[previousToolIndex].name == toolName,
            tools[previousToolIndex].status == .needsCorrection
        else { return }
        tools[previousToolIndex].status = .correctedAndRetried
    }

    private func ensureTool(
        callID: String,
        name: String,
        hasKnownName: Bool,
        status: ToolActivityStatus,
        sequence: Int?
    ) {
        guard toolIndex[callID] == nil else { return }
        toolIndex[callID] = tools.count
        place(.tool(callID), sequence: sequence)
        tools.append(
            ToolActivity(
                callID: callID,
                name: name,
                status: status,
                arguments: [:],
                result: nil,
                sideEffect: nil,
                risk: nil,
                approvalID: nil,
                hasKnownName: hasKnownName
            )
        )
    }

    /// Place an activity by its durable event sequence. A reopened chat restores
    /// its saved messages before replaying its last run, so a replayed call
    /// belongs ahead of the restored answer it produced. Live and transient
    /// activity arrives in order and lands at the end.
    private func place(_ reference: ConversationActivityReference, sequence: Int?) {
        guard let sequence else {
            activityOrder.append(reference)
            return
        }
        activitySequences[reference] = sequence
        let index =
            activityOrder.firstIndex { activitySequences[$0].map { $0 > sequence } ?? false }
            ?? activityOrder.endIndex
        activityOrder.insert(reference, at: index)
    }

    private func updateTool(callID: String, update: (inout ToolActivity) -> Void) {
        guard let index = toolIndex[callID], tools.indices.contains(index) else { return }
        update(&tools[index])
    }

    /// Group adjacent eligible tool outcomes without crossing approval or unfinished-call boundaries.
    private func bundleSuccessiveTools(
        _ activities: [ConversationActivity]
    ) -> [ConversationActivity] {
        var bundled: [ConversationActivity] = []
        var pending: [ToolActivity] = []

        func flushPending() {
            guard !pending.isEmpty else { return }
            if pending.count == 1 {
                bundled.append(.tool(pending[0]))
            } else if let bundle = ToolActivityBundle(activities: pending) {
                bundled.append(.toolBundle(bundle))
            } else {
                bundled.append(contentsOf: pending.map(ConversationActivity.tool))
            }
            pending.removeAll(keepingCapacity: true)
        }

        for activity in activities {
            guard case .tool(let tool) = activity,
                tool.isBundleCandidate
            else {
                flushPending()
                bundled.append(activity)
                continue
            }
            pending.append(tool)
        }
        flushPending()
        return bundled
    }

    private func reduceWorkingState(_ value: JSONValue?) {
        guard let value, let state = decode(WorkingStateView.self, from: value) else { return }
        workingState = state
        if let prompt = clarifyingQuestion,
            !state.openQuestions.contains(prompt.question)
        {
            clarifyingQuestion = nil
        }
    }

    /// The question the run waits on, and the website a sign-in pause waits
    /// for when the event's suspension carries `sign_in` (ADR-0280).
    private func reduceQuestion(_ frame: SSEFrame, runID: UUID?) {
        let nested = frame.data["suspension"]?.objectValue
        guard
            let idString = frame.data["question_id"]?.stringValue
                ?? nested?["question_id"]?.stringValue,
            let questionID = UUID(uuidString: idString),
            let runID = runID ?? activeRunID
        else { return }
        let question =
            frame.data["question"]?.stringValue
            ?? workingState?.openQuestions.last
            ?? "The agent needs more information."
        let signIn = (nested?["sign_in"]?.objectValue).map { fields in
            BrowserSignInPause(
                profileID: fields["browser_profile_id"]?.stringValue.flatMap(UUID.init(uuidString:)),
                origin: fields["origin"]?.stringValue,
                expiresAt: fields["expires_at"]?.stringValue.flatMap(ServerDates.date(from:)),
                runDeadlineAt: fields["run_deadline_at"]?.stringValue.flatMap(ServerDates.date(from:))
            )
        }
        clarifyingQuestion = ClarifyingQuestionPrompt(
            questionID: questionID,
            runID: runID,
            question: question,
            signIn: signIn
        )
    }

    /// The answer, the end of a model response or the end of the run ends the thinking shown.
    private func endReasoning() {
        if reasoningActive { reasoningActive = false }
        if reasoningTitle != nil { reasoningTitle = nil }
        summaryHeadings = ReasoningSummaryHeadings()
    }

    /// Remove transient phase labels without changing authoritative tool outcomes.
    private func clearBrowserProgress() {
        for index in tools.indices where tools[index].browserProgress != nil {
            tools[index].browserProgress = nil
        }
    }

    /// Finish run presentation and retire transient reasoning, questions, and browser progress.
    private func transitionToTerminal(_ status: RunStatus) {
        clearBrowserProgress()
        runStatus = status
        endReasoning()
        clarifyingQuestion = nil
        pendingApprovalIDs.removeAll()
    }

    private func approvalID(from data: [String: JSONValue]) -> UUID? {
        let direct = data["approval_id"]?.stringValue
        let nested = data["suspension"]?.objectValue?["approval_id"]?.stringValue
        return (direct ?? nested).flatMap(UUID.init(uuidString:))
    }

    private func frameID(_ frame: SSEFrame) -> String {
        frame.id.map { "event-\($0)" } ?? "transient-\(UUID().uuidString)"
    }

    private func decode<Value: Decodable>(_ type: Value.Type, from value: JSONValue) -> Value? {
        guard let data = try? JSONEncoder.server.encode(value) else { return nil }
        return try? JSONDecoder.server.decode(Value.self, from: data)
    }
}

private enum ConversationActivityReference: Hashable {
    case message(String)
    case tool(String)
}

private struct AssistantMessagePayload: Decodable {
    let content: [ContentBlock]
}

private struct ToolResultPayload: Decodable {
    let content: [ContentBlock]
    let isError: Bool
    let trust: TrustLabel?

    private var outcome: ToolOutcomePayload? {
        guard
            isError,
            let text = content.compactMap(\.text).first,
            let data = text.data(using: .utf8)
        else { return nil }
        return try? JSONDecoder.server.decode(ToolOutcomePayload.self, from: data)
    }

    var failurePresentationStatus: ToolActivityStatus? {
        guard let outcome else { return nil }
        if outcome.status == "failed"
            && outcome.retryable
            && outcome.remediation == "modify_arguments"
            && (outcome.reasonCode == "tool.arguments_invalid"
                || outcome.reasonCode.hasPrefix("tool.invalid_arguments."))
        {
            return .needsCorrection
        }
        if outcome.reasonCode == "tool.web.provider_rejected" {
            return .rejected
        }
        switch outcome.status {
        case "unavailable": return .unavailable
        case "uncertain": return .uncertain
        case "denied": return .denied
        default: return nil
        }
    }

    enum CodingKeys: String, CodingKey {
        case content, trust
        case isError = "is_error"
    }
}

private struct ToolOutcomePayload: Decodable {
    let status: String
    let reasonCode: String
    let retryable: Bool
    let remediation: String

    enum CodingKeys: String, CodingKey {
        case status, retryable, remediation
        case reasonCode = "reason_code"
    }
}

/// The one-line status a chat shows while its run is in flight.
/// The line under a conversation's title names only what the run needs from
/// the owner. A run parked as waiting for approval with no approval left to
/// decide is resuming, or waiting on a delegated child, and asks for nothing.
public enum ConversationStatus {
    /// What the run needs from the owner, or nil when it needs nothing.
    public static func label(runStatus: RunStatus?, awaitingApproval: Bool, awaitingSignIn: Bool = false) -> String? {
        switch runStatus {
        case .waitingForApproval where awaitingApproval: return "Needs your approval"
        case .waitingForUser: return awaitingSignIn ? "Needs you to sign in" : "Needs your answer"
        default: return nil
        }
    }
}

public enum RunActivity {
    public static func label(
        isSending: Bool, runStatus: RunStatus?, awaitingApproval: Bool = false,
        reasoningActive: Bool, reasoningTitle: String?, resumedAfterSignIn: Bool = false
    ) -> String? {
        if isSending { return "Sending…" }
        let working =
            runStatus == .running || runStatus == .queued
            || (runStatus == .waitingForApproval && !awaitingApproval)
        guard working else { return nil }
        if let reasoningTitle { return "Thinking: \(reasoningTitle)" }
        if resumedAfterSignIn && !reasoningActive {
            return runStatus == .queued ? "Sign-in verified. Resuming…" : "Sign-in verified. Task resumed."
        }
        return reasoningActive ? "Reasoning…" : "Working…"
    }
}

/// Picks the part headings out of a streamed reasoning summary (ADR-0144).
///
/// OpenAI opens each summary part with a bold title on a line of its own,
/// `**Title**`, and streams the parts back to back in arbitrary chunks, so a
/// title is the bold span that ends a line. Only the end of the current line
/// is kept; the summary itself is never stored.
struct ReasoningSummaryHeadings {
    static let maximumTitleLength = 80

    private var lineEnd = ""
    /// Whether white space follows `lineEnd`; at a line's end it is not part of it.
    private var spaceFollows = false

    /// The newest heading the delta completes, if any.
    mutating func consume(_ delta: String) -> String? {
        var heading: String?
        for character in delta {
            if character.isNewline {
                heading = Self.heading(endingLine: lineEnd) ?? heading
                lineEnd = ""
                spaceFollows = false
            } else if character.isWhitespace {
                spaceFollows = true
            } else {
                if spaceFollows { lineEnd.append(" ") }
                spaceFollows = false
                lineEnd.append(character)
                // The longest title, its four asterisks and the character before it.
                while lineEnd.count > Self.maximumTitleLength + 5 { lineEnd.removeFirst() }
            }
        }
        return heading
    }

    private static func heading(endingLine line: String) -> String? {
        guard line.hasSuffix("**") else { return nil }
        let body = line.dropLast(2)
        guard let open = body.range(of: "**", options: .backwards) else { return nil }
        // Bold after a space is emphasis inside a sentence, not a part's title.
        if let before = body[..<open.lowerBound].last, before.isWhitespace { return nil }
        let title = body[open.upperBound...].trimmingCharacters(in: .whitespaces)
        guard !title.isEmpty, title.count <= maximumTitleLength, !title.contains("*") else {
            return nil
        }
        return title
    }
}

/// Content-free terminal browser phase evidence (ADR-0158).
public struct BrowserActivityDiagnostics: Decodable, Sendable {
    public struct Phase: Decodable, Sendable {
        public let phase: String
        public let placement: String
        public let outcome: String
        public let failure: String
        public let elapsedMS: Int
        enum CodingKeys: String, CodingKey {
            case phase, placement, outcome, failure
            case elapsedMS = "elapsed_ms"
        }
    }
    public let version: Int
    public let phases: [Phase]
    public let truncated: Bool
    public let elapsedMS: Int
    enum CodingKeys: String, CodingKey {
        case version, phases, truncated
        case elapsedMS = "elapsed_ms"
    }

    public var isValid: Bool {
        version == 1 && phases.count <= 64 && (0...3_600_000).contains(elapsedMS)
            && phases.allSatisfy {
                Self.phaseLabels[$0.phase] != nil && Self.failureLabels[$0.failure] != nil
                    && ["orchestrator", "hosted", "runtime"].contains($0.placement)
                    && ["completed", "failed", "cancelled", "bound_expired"].contains($0.outcome)
                    && (0...3_600_000).contains($0.elapsedMS)
            }
    }

    public var summary: String {
        let duration = String(format: "%.1f s", Double(elapsedMS) / 1000)
        let failure = phases.first { $0.failure == "outcome_unknown" }
            ?? phases.first { $0.failure != "none" }
        if let failure, let message = Self.failureLabels[failure.failure] {
            return "\(duration) · \(message)"
        }
        return duration
    }

    public var detail: String {
        var rows = phases.map {
            let label = Self.phaseLabels[$0.phase] ?? "Browser operation"
            let duration = String(format: "%.1f s", Double($0.elapsedMS) / 1000)
            let outcome = $0.outcome == "bound_expired" ? "wait limit reached" : $0.outcome
            return "\(label): \(outcome) · \(duration)"
        }
        if truncated { rows.append("Additional phase details omitted.") }
        rows.append("Nested phase times overlap.")
        return rows.joined(separator: "\n")
    }

    fileprivate static let phaseLabels = [
        "binding": "Website connection", "acquisition": "Browser session", "launch": "Browser launch",
        "navigation": "Open page", "readiness": "Wait for page", "observation": "Read page",
        "dispatch": "Send action", "projection": "Prepare result", "cleanup": "Close browser",
        "operation": "Browser operation", "postcondition": "Check expected result",
    ]
    private static let failureLabels = [
        "none": "", "stale_page": "Page changed; refresh before acting.",
        "target_missing": "Control unavailable; refresh the page.", "login_needed": "Sign in again.",
        "profile_unavailable": "Website profile unavailable.",
        "browser_unavailable": "Browser connection unavailable.", "access_refused": "Website access refused.",
        "unsupported": "This browser operation is unsupported.",
        "outcome_unknown": "The action may have happened; check before repeating it.",
        "output_invalid": "The browser returned an invalid result.",
        "grant_refused": "Task permission does not cover this action.",
        "timeout": "The browser operation timed out.", "internal": "The browser operation failed.",
        "cancelled": "The browser operation was interrupted.",
    ]
}

/// Transient display state for one running browser call (ADR-0306).
public struct BrowserActivityProgress: Decodable, Sendable {
    public let version: Int
    public let phase: String
    public let placement: String
    public let elapsedMS: Int
    private let receivedAt = Date()

    enum CodingKeys: String, CodingKey {
        case version, phase, placement
        case elapsedMS = "elapsed_ms"
    }

    public var isValid: Bool {
        version == 1 && BrowserActivityDiagnostics.phaseLabels[phase] != nil
            && ["orchestrator", "hosted", "runtime"].contains(placement)
            && (0...3_600_000).contains(elapsedMS)
    }

    public var summary: String { summary(at: receivedAt) }

    /// Render a fixed phase label with locally advancing, bounded elapsed time.
    public func summary(at date: Date) -> String {
        let label = BrowserActivityDiagnostics.phaseLabels[phase] ?? "Browser operation"
        let seconds = min(3600, Double(elapsedMS) / 1000 + max(0, date.timeIntervalSince(receivedAt)))
        return "\(label) · \(String(format: "%.1f s", seconds))"
    }
}
