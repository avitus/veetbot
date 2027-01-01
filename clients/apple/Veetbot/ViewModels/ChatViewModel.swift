import Combine
import Foundation
import OSLog
import UserNotifications

public struct LoadedArtifact: Sendable {
    public let metadata: ArtifactView
    public let data: Data
}

private enum MissingSessionResolution: Sendable {
    case found(SessionView)
    case deleted(UUID)
}

private func resolveMissingSession(
    _ sessionID: UUID,
    using api: VeetbotAPIClient
) async throws -> MissingSessionResolution {
    do {
        return .found(try await api.getSession(sessionID))
    } catch let error as HTTPTransportError {
        if case .api(let apiError) = error, apiError.statusCode == 404 {
            return .deleted(sessionID)
        }
        throw error
    }
}

private func resolveMissingSessions(
    _ sessionIDs: Set<UUID>,
    using api: VeetbotAPIClient,
    maximumConcurrency: Int = 8
) async throws -> [MissingSessionResolution] {
    let orderedIDs = sessionIDs.sorted { $0.uuidString < $1.uuidString }
    let concurrency = min(max(1, maximumConcurrency), orderedIDs.count)
    return try await withThrowingTaskGroup(of: MissingSessionResolution.self) { group in
        for sessionID in orderedIDs.prefix(concurrency) {
            group.addTask { try await resolveMissingSession(sessionID, using: api) }
        }
        var nextIndex = concurrency
        var resolutions: [MissingSessionResolution] = []
        resolutions.reserveCapacity(orderedIDs.count)
        while let resolution = try await group.next() {
            resolutions.append(resolution)
            if nextIndex < orderedIDs.count {
                let sessionID = orderedIDs[nextIndex]
                nextIndex += 1
                group.addTask { try await resolveMissingSession(sessionID, using: api) }
            }
        }
        return resolutions
    }
}

/// Guards a keyset paginator against a server that returns the cursor it was
/// given, which would otherwise spin the client in a fetch loop forever.
/// Shared by every view model that walks a `Page` by cursor.
func nextPageCursor(
    _ cursor: String?,
    seen: inout Set<String>
) throws -> String? {
    guard let cursor else { return nil }
    guard seen.insert(cursor).inserted else {
        throw HTTPTransportError.invalidResponse
    }
    return cursor
}

/// One file in the composer: staged, uploading, uploaded, or failed (ADR-0120).
public struct ComposerAttachment: Identifiable, Equatable, Sendable {
    public enum State: Equatable, Sendable {
        case uploading(progress: Double)
        case uploaded(artifactID: UUID, mediaType: String)
        case failed(message: String)
    }

    public let id: UUID
    public let filename: String
    public let mediaType: String
    public internal(set) var state: State

    public var isImage: Bool { mediaType.hasPrefix("image/") }

    public var artifactID: UUID? {
        guard case .uploaded(let artifactID, _) = state else { return nil }
        return artifactID
    }

    /// The block a sent message carries; the server decides from the stored bytes
    /// which uploads are images, so an image block names only a server image.
    var contentBlock: ContentBlock? {
        guard case .uploaded(let artifactID, let storedType) = state else { return nil }
        if ComposerAttachment.imageMediaTypes.contains(storedType) {
            return .image(artifactID: artifactID, mediaType: storedType, detail: "auto")
        }
        return .file(artifactID: artifactID, mediaType: storedType, filename: filename)
    }

    static let imageMediaTypes: Set<String> = ["image/png", "image/jpeg", "image/gif", "image/webp"]
    public static let maximumPerMessage = 10
}

/// Whatever owns the platform's push registration — the application delegate
/// in the shipping app. A capability the owner switches on has to reach the
/// server through a fresh registration, and only the delegate may ask the
/// operating system for the token that carries it.
@MainActor
public protocol PushRegistrationRequesting: AnyObject {
    func requestPushRegistration()
}

@MainActor
public final class ChatViewModel: ObservableObject {
    @Published public var composerText = ""
    /// Files waiting to be sent with the next message (ADR-0120).
    @Published public private(set) var attachments: [ComposerAttachment] = []
    @Published public private(set) var connectionGeneration = UUID()
    @Published public private(set) var isReconfiguring = false
    public var currentAPIClient: VeetbotAPIClient? { api }
    /// The client of the connection `connectionGeneration` names, or nil while
    /// a reconfiguration has published its generation but not finished
    /// installing it: until then `api` may still be the previous connection's.
    public var settledAPIClient: VeetbotAPIClient? { isReconfiguring ? nil : api }
    /// Brings Chat forward for a notification it answers: a call result, or a
    /// run's session.
    public var chatNotificationHandler: (() -> Void)?
    @Published public private(set) var callResult: CallResultViewData?
    public var emailNotificationHandler: ((UUID?, UUID?) async -> Void)?
    @Published public private(set) var history: [SessionHistoryEntry] = []
    @Published public private(set) var selectedSessionID: UUID?
    @Published public private(set) var baseURL: URL?
    /// Keep Chat visible until saved credentials and connection restoration settle.
    @Published public private(set) var isBootstrapping = true
    @Published public private(set) var isConfigured = false
    @Published public private(set) var requiresReauthentication = false
    @Published public private(set) var isSending = false
    @Published public private(set) var sessionBusy = false
    @Published public private(set) var errorMessage: String?
    @Published private(set) var removalRefused = false
    @Published public private(set) var notificationFeatureAvailable: Bool?
    @Published public private(set) var notificationFocus: NotificationFocus?
    @Published public private(set) var notificationNavigationID: UUID?
    @Published public private(set) var browserProfiles: [BrowserProfileView] = []
    private var browserProfileReload: (id: UUID, task: Task<Void, Error>)?
    private var websiteConnectionSessionID: UUID?
    @Published public private(set) var selectedBrowserProfileID: UUID?
    /// ADR-0251: the open chat's offer to connect a website the owner named.
    @Published public private(set) var websiteOffer: WebsiteOffer?
    private var dismissedWebsiteOfferIDs: Set<UUID> = []
    /// Advances when an answer closes the offer, so a read begun before it is discarded.
    private var websiteOfferGeneration = 0
    /// Advances with every offer read, so only the latest one is applied.
    private var websiteOfferReadSequence = 0
    private var pendingWebsiteOffer: (offerID: UUID, profileID: UUID, sessionID: UUID)?
    @Published public private(set) var browserAuthentication: BrowserAuthenticationView?
    /// The one-time launch capability of the in-flight ceremony. It is held only
    /// in memory, only while its ceremony is live, and is surrendered with the
    /// ceremony so no view can offer it after the ceremony ends.
    @Published public private(set) var websiteAuthenticationLaunchURL: URL?
    @Published public private(set) var isManagingWebsiteAccess = false
    /// The device sign-in window on screen, if any (ADR-0128). It carries no
    /// launch URL, capability or session value: those live only in the locals
    /// of `completeDeviceSignIn`.
    @Published public private(set) var deviceSignInRequest: DeviceSignInRequest?
    /// Content-free progress for bounded fresh-ceremony retries (ADR-0316).
    @Published public private(set) var deviceSignInAttempt = 0
    /// Which surface started the open sign-in, and so presents its window.
    @Published public private(set) var deviceSignInSurface: DeviceSignInSurface = .websiteAccess
    /// The open conversation's active task permission, if any (ADR-0129).
    @Published public private(set) var activeTaskGrant: BrowserTaskGrantView?
    /// Only a conversation bound to a website profile can hold one.
    /// The website the open chat uses, for Website Access's row (ADR-0251).
    @Published public private(set) var connectedWebsiteProfileID: UUID?
    private var selectedSessionUsesWebsiteProfile: Bool { connectedWebsiteProfileID != nil }
    /// Every active task permission, for Settings > Website Access.
    @Published public private(set) var taskScopePolicy: BrowserTaskScopePolicy?
    @Published public private(set) var taskScopeError: String?
    @Published public private(set) var isSavingTaskScopes = false

    @Published public private(set) var activeTaskGrants: [BrowserTaskGrantView] = []
    /// The `device.sms.send` invocation whose compose sheet the owner should
    /// see now, if any. Its recipient and body live only here and in the sheet.
    @Published public private(set) var pendingSmsInvocation: SmsInvocation?
    /// This installation's server-side device id, learned from its own
    /// registration. Nil until the push token has been registered this launch.
    @Published public private(set) var registeredDeviceID: UUID?
    /// The server's folders and open grouping proposals, refreshed with the
    /// history; memory only, because the server index is the authority.
    @Published public private(set) var folders: [FolderView] = []
    @Published public private(set) var folderProposals: [FolderProposalView] = []
    /// False until a server answers the folder list; a 404 or 405 keeps the
    /// flat history and hides every folder control without an error.
    @Published public private(set) var foldersAvailable = false
    /// The name sheet's inline error — create, rename, or accepting a proposal
    /// under a new name; never the global banner.
    @Published public private(set) var folderEditorError: String?
    @Published public private(set) var pendingFolderProposalIDs: Set<UUID> = []
    /// The decision on its way to the server for each approval the owner has
    /// just answered; its card shows progress and accepts no second decision.
    @Published public private(set) var approvalsInFlight: [UUID: ApprovalDecision] = [:]
    /// Presented from the conversation's toolbar, which on the Mac belongs to the window.
    @Published public var isPeopleLookupPresented = false
    /// The open chat's Website Access sheet, from its toolbar button or a sign-in card.
    @Published public var isWebsiteAccessPresented = false

    /// Whether an approval still waits on the owner; one whose decision is on its way does not.
    public var awaitingOwnerApproval: Bool {
        runState.needsApprovalIDs.contains { approvalsInFlight[$0] == nil }
    }

    /// The open conversation's sidebar title.
    public var selectedConversationTitle: String {
        guard let selectedSessionID else { return "New conversation" }
        return history.first { $0.sessionID == selectedSessionID }?.title ?? "Conversation"
    }

    public var groupedHistory: GroupedConversationHistory {
        .make(history: history, folders: folders, available: foldersAvailable)
    }

    public var suggestedFolders: [FolderProposalPresentation] {
        FolderProposalPresentation.make(proposals: folderProposals, folders: folders, history: history)
    }

    /// Set by the application delegate when it attaches.
    public weak var pushRegistrar: (any PushRegistrationRequesting)?

    public let runState: RunStateReducer

    private let tokenStore: any TokenStore
    /// A saved, restored or forgotten connection is taking effect.
    @Published public private(set) var isChangingConnection = false {
        didSet {
            guard !isChangingConnection else { return }
            let waiting = connectionChangeWaiters
            connectionChangeWaiters = []
            waiting.forEach { $0.resume() }
        }
    }
    private var connectionChangeWaiters: [CheckedContinuation<Void, Never>] = []
    private let configurationStore: ConnectionConfigurationStore
    private let historyStore: any SessionHistoryStore
    private let artifactCache: ArtifactCache
    private let toasts: ToastCenter
    /// When an authenticated request last succeeded: the session list that
    /// connecting and the ten-second refresh both read.
    @Published public private(set) var lastVerifiedAt: Date?
    private let deviceRegistrationCoordinator: DeviceRegistrationCoordinator
    private let urlSession: URLSession?
    private let deviceHandoffClient: DeviceSignInHandoffClient
    let kindleLogins = KindleDeviceLogins()
    private let deviceSignInTiming: DeviceSignInTiming
    /// How long after a watched reply ends the sidebar reads the list again,
    /// for the title the server writes a few seconds later (ADR-0155).
    private let titleRefreshDelay: TimeInterval
    private var titleRefreshTask: Task<Void, Never>?
    /// The profile a device sign-in window created and that has not become
    /// ready, so closing the window can remove it.
    private var deviceSignInCreatedProfile: (requestID: UUID, profileID: UUID, origins: [String])?
    /// The saved login an open remote ceremony signs in again; backing out of
    /// that ceremony keeps it (ADR-0288).
    private var remoteSignInKeepsProfileID: UUID?
    /// The device sign-in whose I'm signed in is being handled, if any.
    private var confirmingDeviceSignInID: UUID?
    /// A device sign-in whose window closed while I'm signed in was being
    /// handled. That attempt stops at its next step and cleans up itself, in
    /// order: its ceremony, then the profile the window created. A connection
    /// change clears this, since nothing may be sent once the credential that
    /// began the attempt is being replaced.
    private var closedDuringDeviceSignInID: UUID?
    private var deviceSignInCleanupTasks: [UUID: Task<Void, Never>] = [:]
    private var ceremoniesBeingCancelledByRemoval: Set<UUID> = []
    private var websiteStarts: Set<UUID> = []
    private var websiteStartsDrained: CheckedContinuation<Void, Never>?
    private var deviceSignInConnectionChanges = 0
    var notificationAttention = NotificationAttentionCoordinator(store: SystemDeliveredNotificationStore())
    @Published var notificationSyncActive = false
    @Published var notificationAttentionEnabled = false
    @Published var notificationTranscriptVisible = false
    @Published var notificationOverlayPresented = false
    @Published private var loadedNotificationSessionID: UUID?
    private var observedTerminalNotificationRunID: UUID?
    private var notificationSyncInProgress = false
    @Published private(set) var unreadScheduledRunIDs: Set<UUID> = []
    /// Every conversation whose run waits on an approval the owner has not
    /// answered, as the server last listed them, for the sidebar's Needs you
    /// group. The open conversation's own stream is the fresher source for it.
    @Published private(set) var sessionsAwaitingApproval: Set<UUID> = []

    func hasUnreadReport(_ entry: SessionHistoryEntry) -> Bool {
        entry.scheduleID != nil && entry.lastRunID.map { unreadScheduledRunIDs.contains($0) } == true
    }

    /// The listed set, corrected by what the open conversation's stream knows.
    var sessionsNeedingApproval: Set<UUID> {
        var sessions = sessionsAwaitingApproval
        if let selectedSessionID {
            if awaitingOwnerApproval {
                sessions.insert(selectedSessionID)
            } else {
                sessions.remove(selectedSessionID)
            }
        }
        return sessions
    }

    /// Reads the server's pending approvals across every conversation. A
    /// background attention read: a failure keeps the last answer and is never
    /// presented, so a sidebar refresh cannot interrupt the conversation.
    func refreshSessionsAwaitingApproval() async {
        guard let api, isConfigured, !isReconfiguring else { return }
        let generation = connectionGeneration
        var pending: [ApprovalView] = []
        var cursor: String?
        var seenCursors: Set<String> = []
        do {
            repeat {
                let page = try await api.listPendingApprovals(cursor: cursor)
                guard generation == connectionGeneration else { return }
                pending.append(contentsOf: page.items.filter { $0.status.isPending })
                cursor = try nextPageCursor(page.nextCursor, seen: &seenCursors)
            } while cursor != nil
        } catch {
            return
        }
        let sessions = Set(pending.map(\.sessionID))
        if sessionsAwaitingApproval != sessions { sessionsAwaitingApproval = sessions }
        if let selectedSessionID {
            let listed = pending.filter { $0.sessionID == selectedSessionID }
            await recoverApprovalsTheStreamMissed(listed, in: selectedSessionID)
            // A loaded card the server no longer lists was decided elsewhere.
            let listedIDs = Set(listed.map(\.id))
            let leftTheList = runState.approvals.contains {
                $0.status.isPending && !listedIDs.contains($0.id) && approvalsInFlight[$0.id] == nil
            }
            if leftTheList { await refreshPendingApprovals(presentingFailure: false) }
        }
    }

    /// The server says the open conversation waits on the owner and no card shows it.
    /// The stream may be down, the details may have failed to load, or another device may
    /// have started the run, so each approval names its own run, newest first, until one
    /// is still active in this conversation. A background read, so a failure is left for
    /// the next one.
    private func recoverApprovalsTheStreamMissed(_ approvals: [ApprovalView], in sessionID: UUID) async {
        guard let api else { return }
        let loaded = Set(runState.approvals.filter { $0.status.isPending }.map(\.id))
        let missed = approvals
            .filter { !loaded.contains($0.id) && approvalsInFlight[$0.id] == nil }
            .sorted { $0.createdAt > $1.createdAt }
        let generation = connectionGeneration
        let knownRunID = runState.activeRunID
        let knownStatus = runState.runStatus
        var tried: Set<UUID> = []
        for approval in missed where tried.insert(approval.runID).inserted {
            let read = try? await api.getRun(approval.runID)
            guard generation == connectionGeneration, sessionID == selectedSessionID,
                knownRunID == runState.activeRunID
            else { return }
            guard let run = read, run.sessionID == sessionID, run.status.isActive else { continue }
            if knownRunID == run.id {
                // A terminal stream event outranks a slower read of the same run.
                guard !(runState.runStatus?.isTerminal ?? false) else { return }
                // So does any status the stream delivered during the read.
                if runState.runStatus == knownStatus { runState.seed(run: run) }
            } else {
                runState.seed(run: run)
                watch(runID: run.id)
            }
            // Read the run's approvals afresh: what was listed before the run read can
            // have been decided since.
            await refreshPendingApprovals(presentingFailure: false)
            return
        }
    }

    var visibleNotificationSessionID: UUID? {
        guard isConfigured, !isReconfiguring, errorMessage == nil, notificationAttentionEnabled,
            notificationTranscriptVisible, !notificationOverlayPresented,
            loadedNotificationSessionID == selectedSessionID else { return nil }
        return selectedSessionID
    }

    func synchronizeNotifications() async {
        guard let api, isConfigured, notificationSyncActive, !isReconfiguring, !notificationSyncInProgress else { return }
        notificationSyncInProgress = true
        defer { notificationSyncInProgress = false }
        let generation = connectionGeneration
        let visible = visibleNotificationSessionID
        let seen = visible != nil && observedTerminalNotificationRunID == runState.activeRunID
            ? observedTerminalNotificationRunID.map { [$0] } ?? [] : []
        let reportRunIDs = history.filter { $0.scheduleID != nil }.compactMap(\.lastRunID)
        await notificationAttention.synchronize(
            using: api, seenRunIDs: seen, queryRunIDs: reportRunIDs,
            onReadState: { [weak self] queried, unread in
                guard let self else { return }
                self.unreadScheduledRunIDs.subtract(queried)
                self.unreadScheduledRunIDs.formUnion(unread)
            }
        ) { [weak self] in
            guard let self else { return false }
            return self.isConfigured && self.notificationSyncActive && !self.isReconfiguring && self.connectionGeneration == generation
                && self.visibleNotificationSessionID == visible
        }
    }

    private var api: VeetbotAPIClient?
    private var eventStream: ReconnectingEventStream?
    private let watchTasks = WatchTaskBox()
    private var loadedApprovalIDs: Set<UUID> = []
    private var selectionRequestID: UUID?
    private var operationalAttentionSessionID: UUID?
    private var callResultRequestID: UUID?
    private var removedHistorySessionIDs: Set<UUID> = []
    private var deletingHistorySessionIDs: Set<UUID> = []
    private var historyReconciliationID: UUID?
    private var pendingSubmission: (signature: String, key: String)?
    private var stagedAttachments: [UUID: StagedAttachment] = [:]
    private var attachmentUploads: [UUID: Task<Void, Never>] = [:]
    /// Changes whenever the conversation does, so a late upload result is dropped.
    private var attachmentGeneration = UUID()
    private var sessionCreation: Task<SessionView, Error>?
    private var pendingNotificationPayload: NotificationPushPayload?
    private var smsInvocations = SmsInvocationQueue()
    private var smsInvocationDeviceID: UUID?
    #if os(macOS)
    @Published private(set) var sharedFolders: [WritableFolder] = []
    @Published private(set) var registeredFolderCapabilities: Set<String> = []
    var folderCapabilities: [String] { sharedFolders.flatMap(\.capabilities).sorted() }
    private var folderAccount: String?
    private var folderRegistrationTask: Task<Void, Never>?
    private var folderRegistrationRequest: UUID?

    func updateFolders(_ change: (String) throws -> Void) {
        guard let folderAccount, isConfigured, !isReconfiguring else { return }
        do {
            try change(folderAccount)
            sharedFolders = WritableFolder.all(for: folderAccount)
            requestDeviceCapabilityRegistration()
        } catch { present(error) }
    }

    func receiveFolderRequests() async {
        guard isConfigured, !isReconfiguring, !sharedFolders.isEmpty,
              let api, let deviceID = registeredDeviceID else { return }
        let generation = connectionGeneration
        guard let pending = try? await api.pendingInvocations(deviceID: deviceID) else { return }
        let receipts = URL.applicationSupportDirectory
            .appending(path: "Veetbot/FolderWrites/receipts.json")
        for call in pending.invocations {
            guard !Task.isCancelled, generation == connectionGeneration, isConfigured,
                  !isReconfiguring, registeredDeviceID == deviceID else { return }
            guard let grant = sharedFolders.first(where: { $0.capabilities.contains(call.toolName) }),
                  grant.account == folderAccount else { continue }
            let reply = (try? grant.perform(call, receipts: receipts)) ?? FolderResponse(status: .failed)
            _ = try? await api.postInvocationResult(deviceID: deviceID, invocationID: call.id,
                                                   result: reply.status, output: reply.output)
        }
    }
    #endif

    /// Reuse the service while it has unacknowledged SMS results.
    private var smsService: DeviceInvocationService?
    private var smsServiceBaseURL: URL?

    public init(
        tokenStore: any TokenStore = KeychainTokenStore(),
        configurationStore: ConnectionConfigurationStore = ConnectionConfigurationStore(),
        historyStore: (any SessionHistoryStore)? = nil,
        artifactCache: ArtifactCache = ArtifactCache(),
        deviceRegistrationCoordinator: DeviceRegistrationCoordinator =
            DeviceRegistrationCoordinator(),
        runState: RunStateReducer? = nil,
        urlSession: URLSession? = nil,
        deviceHandoffClient: DeviceSignInHandoffClient? = nil,
        deviceSignInTiming: DeviceSignInTiming = .standard,
        titleRefreshDelay: TimeInterval = 10,
        toasts: ToastCenter? = nil
    ) {
        self.toasts = toasts ?? .shared
        self.titleRefreshDelay = titleRefreshDelay
        self.tokenStore = tokenStore
        self.configurationStore = configurationStore
        self.historyStore = historyStore ?? SessionHistoryStoreFactory.makeDefault()
        self.artifactCache = artifactCache
        self.deviceRegistrationCoordinator = deviceRegistrationCoordinator
        self.runState = runState ?? RunStateReducer()
        self.urlSession = urlSession
        self.deviceHandoffClient = deviceHandoffClient ?? DeviceSignInHandoffClient()
        self.deviceSignInTiming = deviceSignInTiming
        Task { await bootstrap() }
    }

    @discardableResult
    public func configure(baseURLString: String, token: String) async -> Bool {
        guard !isChangingConnection else { return false }
        errorMessage = nil
        isChangingConnection = true
        deviceSignInConnectionChanges += 1
        defer {
            isChangingConnection = false
            deviceSignInConnectionChanges -= 1
        }
        do {
            let configuration = try ConnectionConfiguration(baseURLString: baseURLString)
            let trimmedToken = token.trimmingCharacters(in: .whitespacesAndNewlines)
            let previousConfiguration = await configurationStore.load()
            let previousToken = try await tokenStore.readToken(for: previousConfiguration ?? configuration)?
                .trimmingCharacters(in: .whitespacesAndNewlines)
            // A saved bearer belongs to the address it was saved for.
            let sameAddress = previousConfiguration?.baseURL == configuration.baseURL
                || previousConfiguration == nil
            let reusableToken = sameAddress ? previousToken : nil
            guard let bearerToken = trimmedToken.isEmpty ? reusableToken : trimmedToken,
                !bearerToken.isEmpty
            else { throw HTTPTransportError.missingToken }
            let credentialsChanged = bearerToken != previousToken
            await finishWebsiteCleanup()
            if credentialsChanged || previousConfiguration?.baseURL != configuration.baseURL {
                #if os(macOS)
                WritableFolder.remove()
                sharedFolders = []
                folderAccount = nil
                #endif
                await abandonWebsiteAuthenticationCeremony(using: api)
                await kindleLogins.disconnect()
            }
            try await install(configuration, bearerToken: bearerToken)
            if previousConfiguration?.baseURL != configuration.baseURL {
                selectedBrowserProfileID = nil
                browserProfiles = []
                clearWebsiteAuthenticationState()
                await configurationStore.saveBrowserProfileID(nil)
            } else if credentialsChanged {
                browserProfiles = []
                clearWebsiteAuthenticationState()
                if selectedBrowserProfileID != nil, let api {
                    do {
                        try await reloadBrowserProfiles(using: api)
                    } catch {
                        selectedBrowserProfileID = nil
                        await configurationStore.saveBrowserProfileID(nil)
                        await clearInstalledConnection()
                        throw error
                    }
                }
            }
            do {
                try await tokenStore.saveToken(bearerToken, for: configuration)
            } catch {
                await clearInstalledConnection()
                throw error
            }
            await configurationStore.save(configuration)
            requiresReauthentication = false
            return true
        } catch {
            present(error)
            return false
        }
    }

    /// Both connection transitions close admission first. Let removals use
    /// the original credential through cancellation, revocation and deletion.
    private func finishWebsiteCleanup() async {
        for cleanup in Array(deviceSignInCleanupTasks.values) {
            await cleanup.value
        }
    }

    /// Waits for a connection change already under way, then forgets whatever
    /// it left. False when the token could not be deleted from this device.
    @discardableResult
    public func forgetCredentials() async -> Bool {
        while isChangingConnection {
            await withCheckedContinuation { connectionChangeWaiters.append($0) }
        }
        isChangingConnection = true
        defer { isChangingConnection = false }
        // Close normal use before yielding. Already admitted cleanup holds
        // this transport and needs its generation until it finishes.
        let retiring = api
        api = nil
        eventStream = nil
        isConfigured = false
        // Invalidate an open handoff now. Retain the created profile and
        // remote ceremony for cleanup through the original transport.
        deviceSignInRequest = nil
        websiteAuthenticationLaunchURL = nil
        deviceSignInConnectionChanges += 1
        defer { deviceSignInConnectionChanges -= 1 }
        selectionRequestID = nil
        historyReconciliationID = nil
        watchTasks.cancel()
        browserProfileReload?.task.cancel()
        browserProfileReload = nil
        let erasure = kindleLogins.beginDisconnect()
        #if os(macOS)
        WritableFolder.remove()
        sharedFolders = []
        folderAccount = nil
        #endif
        dismissCallResult()
        resetFolderState()
        unreadScheduledRunIDs = []
        composerText = ""
        clearAttachments()
        // Preserve the saved credential through the device revocation
        // attempt, independently of any outstanding browser requests.
        var revokeError: Error?
        if let retiring {
            do {
                _ = try await deviceRegistrationCoordinator.revoke(using: retiring)
            } catch {
                revokeError = error
            }
        }
        // A process exit after deleting the token can strand a hosted
        // sign-in. Attempt cancellation while the connection is recoverable.
        await abandonWebsiteAuthenticationCeremony(using: retiring)
        var tokenDeletionError: Error?
        do {
            try await tokenStore.deleteToken()
        } catch {
            tokenDeletionError = error
        }
        // A start without a published ceremony only needs the retiring
        // transport for its reply and cleanup, never the saved credential.
        if !websiteStarts.isEmpty {
            await withCheckedContinuation { websiteStartsDrained = $0 }
        }
        await finishWebsiteCleanup()
        connectionGeneration = UUID()
        // A device sign-in may have returned during cleanup.
        await abandonWebsiteAuthenticationCeremony(using: retiring)
        await retiring?.transport.retire()
        await erasure.value
        browserProfiles = []
        selectedBrowserProfileID = nil
        clearWebsiteAuthenticationState()
        clearPendingSmsInvocations()
        await configurationStore.saveBrowserProfileID(nil)
        await artifactCache.removeAll()
        activeTaskGrants = []
        taskScopePolicy = nil
        taskScopeError = nil
        isSavingTaskScopes = false
        activeTaskGrant = nil
        isConfigured = false
        requiresReauthentication = true
        if let tokenDeletionError {
            present(tokenDeletionError)
        } else if let revokeError {
            present(revokeError)
        }
        return tokenDeletionError == nil
    }

    public func registerRemoteNotifications(
        deviceToken: Data,
        descriptor: AppleDeviceDescriptor
    ) async {
        #if os(macOS)
        // Send successive grants in order. A delayed registration for the old
        // folder must not arrive at the server after its replacement.
        let previous = folderRegistrationTask
        let request = UUID()
        let generation = connectionGeneration
        let task = Task { @MainActor in
            await previous?.value
            guard generation == connectionGeneration else { return }
            await performDeviceRegistration(deviceToken: deviceToken, descriptor: descriptor)
        }
        folderRegistrationTask = task
        folderRegistrationRequest = request
        await task.value
        if folderRegistrationRequest == request { folderRegistrationTask = nil }
        #else
        await performDeviceRegistration(deviceToken: deviceToken, descriptor: descriptor)
        #endif
    }

    private func performDeviceRegistration(deviceToken: Data, descriptor: AppleDeviceDescriptor) async {
        guard let api else { return }
        let generation = connectionGeneration
        do {
            let outcome = try await deviceRegistrationCoordinator.register(
                deviceToken: deviceToken,
                descriptor: descriptor,
                using: api
            )
            guard generation == connectionGeneration else { return }
            notificationFeatureAvailable = outcome != .unsupported
            if case .registered(let deviceID, let folderCapabilities) = outcome {
                registeredDeviceID = deviceID
                #if os(macOS)
                registeredFolderCapabilities = folderCapabilities
                #endif
            }
        } catch {
            present(error)
        }
    }

    /// Asks the operating system for the push token again so the delegate
    /// re-registers this device with whatever capabilities are now declared.
    /// The registration digest covers the capability set, so the repost is a
    /// real update rather than an idempotent replay.
    public func requestDeviceCapabilityRegistration() {
        pushRegistrar?.requestPushRegistration()
    }

    /// The owner chose Allow notifications: ask the system now and register
    /// this device for pushes if it agrees.
    public func requestNotificationPermission() {
        pushRegistrar?.requestPushRegistration()
    }

    /// Stages an editable follow-up without submitting, redialing, or trusting call content.
    @discardableResult
    public func prepareCallFollowUp(_ action: CallFollowUpAction) -> Bool {
        guard isConfigured, let prompt = callResult?.followUpPrompt(for: action) else { return false }
        composerText += composerText.isEmpty ? prompt : "\n\n" + prompt
        dismissCallResult()
        chatNotificationHandler?()
        return true
    }

    public func dismissCallResult() {
        callResultRequestID = nil
        callResult = nil
    }

    public func deleteCallResult() async {
        guard let api, let selected = callResult else { return }
        let generation = connectionGeneration
        do {
            let erased = try await api.deleteCallResult(selected.callID)
            guard generation == connectionGeneration, callResult?.callID == selected.callID else { return }
            callResult = erased
            resetSelectedSession()
        } catch {
            guard generation == connectionGeneration else { return }
            present(error)
        }
    }

    /// Resolve the authenticated notification target and open its owning surface.
    public func openNotification(_ payload: NotificationPushPayload) async {
        if payload.kind == .callFinished {
            guard let callID = payload.callID else { return }
            guard let api else { pendingNotificationPayload = payload; return }
            let generation = connectionGeneration
            let requestID = UUID()
            callResultRequestID = requestID
            do {
                let result = try await api.callResult(callID)
                guard generation == connectionGeneration, callResultRequestID == requestID else { return }
                chatNotificationHandler?()
                callResult = result
            } catch {
                guard generation == connectionGeneration, callResultRequestID == requestID else { return }
                present(error)
            }
            return
        }
        if payload.kind == .deviceInvocation {
            await openDeviceInvocation(payload)
            return
        }
        guard let link = NotificationDeepLinkReducer.reduce(payload) else { return }
        guard let api else {
            pendingNotificationPayload = payload
            return
        }
        do {
            let session = try await api.getSession(link.sessionID)
            let emailThreadID = session.metadata["email_thread_id"]?.stringValue.flatMap(UUID.init(uuidString:))
            if session.isOperational, link.focus == nil {
                try await hideOperationalSession(session.id)
                if session.metadata["email_operational"]?.boolValue == true {
                    await emailNotificationHandler?(emailThreadID, nil)
                }
                return
            }
            if let emailNotificationHandler {
                if let threadID = emailThreadID,
                    await emailAnswers(link.focus, threadID: threadID, api: api) {
                    let approvalID: UUID?
                    if case .approval(let id) = link.focus { approvalID = id } else { approvalID = nil }
                    await emailNotificationHandler(threadID, approvalID)
                    return
                }
            }
            let entry: SessionHistoryEntry
            if session.isOperational {
                // A focused approval/question uses the shared attention cards,
                // without persisting an internal audit session as a conversation.
                entry = Self.mergedHistoryEntry(
                    session: session, existing: nil, lastRunID: link.runID,
                    suggestedTitle: nil, touchedAt: nil
                )
            } else if let existing = history.first(where: { $0.sessionID == link.sessionID }) {
                entry = existing
            } else {
                try await store(
                    session: session,
                    lastRunID: link.runID
                )
                guard let stored = history.first(where: { $0.sessionID == link.sessionID }) else {
                    throw HTTPTransportError.invalidResponse
                }
                entry = stored
            }
            await selectSession(
                entry, preferredRunID: link.runID, operationalAttention: session.isOperational
            )
            guard selectedSessionID == link.sessionID, runState.activeRunID == link.runID else {
                return
            }
            chatNotificationHandler?()
            if case .approval(let approvalID) = link.focus {
                let approval = try await api.getApproval(approvalID)
                guard approval.sessionID == link.sessionID, approval.runID == link.runID else {
                    throw HTTPTransportError.invalidResponse
                }
                loadedApprovalIDs.insert(approval.id)
                runState.mergeApproval(approval)
            }
            notificationFocus = link.focus
            notificationNavigationID = UUID()
        } catch {
            present(error)
        }
    }

    /// Email answers a notification from a thread's session only for the send
    /// approval the thread's draft awaits (email-experience.md:148-150). Discuss
    /// in Chat runs in that same session, so its questions and its other
    /// approvals, such as `sandbox.run`, open the conversation in Chat. A thread
    /// or draft that cannot be read leaves the approval to Chat, which can
    /// resolve any approval.
    private func emailAnswers(
        _ focus: NotificationFocus?,
        threadID: UUID,
        api: VeetbotAPIClient
    ) async -> Bool {
        switch focus {
        case nil:
            return true
        case .question:
            return false
        case .approval(let approvalID):
            guard let thread = try? await api.emailThread(threadID) else { return false }
            if let draft = thread.draft { return draft.approvalID == approvalID }
            guard let draftID = thread.draftID else { return false }
            return (try? await api.emailDraft(draftID))?.approvalID == approvalID
        }
    }

    /// The owner tapped a device-invocation push. The payload names only the
    /// invocation and the device, so the arguments come from the authenticated
    /// fetch rather than from the notification.
    private func openDeviceInvocation(_ payload: NotificationPushPayload) async {
        guard let deviceID = payload.deviceID else { return }
        guard api != nil else {
            pendingNotificationPayload = payload
            return
        }
        #if os(macOS)
        if deviceID == registeredDeviceID, !sharedFolders.isEmpty {
            await receiveFolderRequests()
            return
        }
        #endif
        await loadSmsInvocations(deviceID: deviceID, reportingFailures: true)
    }

    /// Re-reads the pending queue when the app comes forward, so an invocation
    /// whose push was missed still reaches the owner before it expires.
    public func refreshPendingSmsInvocations() async {
        guard let deviceID = registeredDeviceID else { return }
        await loadSmsInvocations(deviceID: deviceID, reportingFailures: false)
    }

    /// One service per (connection, device), kept alive so the results it owes
    /// the server survive between a failed post and the next recovery fetch.
    private func smsInvocationService(for deviceID: UUID) -> DeviceInvocationService? {
        guard let api else { return nil }
        if let smsService, smsInvocationDeviceID == deviceID, smsServiceBaseURL == baseURL {
            return smsService
        }
        let service = DeviceInvocationService(api: api, deviceID: deviceID)
        smsService = service
        smsInvocationDeviceID = deviceID
        smsServiceBaseURL = baseURL
        return service
    }

    private func loadSmsInvocations(deviceID: UUID, reportingFailures: Bool) async {
        guard let service = smsInvocationService(for: deviceID) else { return }
        do {
            let invocations = try await service.nextSmsInvocations()
            smsInvocations.merge(invocations)
            pendingSmsInvocation = smsInvocations.presented
        } catch {
            // The recovery fetch is best-effort: an invocation this client
            // never sees expires server-side and surfaces as `tool.device_offline`
            // in the conversation, which beats an alert on every app launch.
            if reportingFailures { present(error) }
        }
    }

    /// Posts the owner's outcome for the invocation that was on screen and
    /// brings forward whatever is waiting behind it. An outcome for anything
    /// other than the presented invocation — a sheet dismissal that arrives
    /// after the head advanced — settles nothing and posts nothing.
    public func completeSmsInvocation(
        _ invocation: SmsInvocation,
        with result: DeviceInvocationResult
    ) async {
        guard smsInvocations.settle(invocation.id) else { return }
        pendingSmsInvocation = smsInvocations.presented
        guard
            let deviceID = smsInvocationDeviceID ?? registeredDeviceID,
            let service = smsInvocationService(for: deviceID)
        else { return }
        await service.complete(invocation, with: result)
    }

    /// Drops every invocation this client was holding without posting a
    /// result: the credential that authorized the fetch is gone, so the server
    /// expires whatever is outstanding.
    private func clearPendingSmsInvocations() {
        smsInvocations.removeAll()
        smsInvocationDeviceID = nil
        smsService = nil
        smsServiceBaseURL = nil
        registeredDeviceID = nil
        #if os(macOS)
        registeredFolderCapabilities = []
        #endif
        pendingSmsInvocation = nil
    }

    public func acknowledgeNotificationNavigation() {
        notificationNavigationID = nil
    }

    public func reportNotificationRegistrationFailure(_ error: Error) {
        let systemError = error as NSError
        // A saved denial is a preference, not a failed conversation. In
        // particular, macOS may return this error when permission is requested
        // again; leave any unrelated application error intact.
        if systemError.domain == UNErrorDomain,
            systemError.code == UNError.notificationsNotAllowed.rawValue
        {
            return
        }
        present(error)
    }

    public func newSession() {
        resetSelectedSession()
    }

    // MARK: - Conversation folders (Milestone 29)

    /// Create a folder and, when asked, file one conversation in it. A refused
    /// or duplicate name lands in `folderEditorError` for the sheet.
    @discardableResult
    public func createFolder(named name: String, moving sessionID: UUID? = nil) async -> FolderView? {
        guard let api else { return nil }
        let generation = connectionGeneration
        folderEditorError = nil
        do {
            let folder = try await api.createFolder(
                name: name.trimmingCharacters(in: .whitespacesAndNewlines)
            )
            guard generation == connectionGeneration else { return nil }
            // A reconciliation begun while the create was in flight may hold a
            // folder page read before it; this answer is newer.
            historyReconciliationID = nil
            upsertFolder(folder)
            if let sessionID {
                await moveSession(sessionID, toFolder: folder.id)
            }
            return folder
        } catch {
            guard generation == connectionGeneration else { return nil }
            folderEditorError = Self.folderErrorMessage(error)
            return nil
        }
    }

    @discardableResult
    public func renameFolder(_ folderID: UUID, to name: String) async -> Bool {
        guard let api else { return false }
        let generation = connectionGeneration
        folderEditorError = nil
        do {
            let folder = try await api.renameFolder(
                folderID, name: name.trimmingCharacters(in: .whitespacesAndNewlines)
            )
            guard generation == connectionGeneration else { return false }
            // A reconciliation begun while the rename was in flight may hold a
            // folder page read before it; this answer is newer.
            historyReconciliationID = nil
            upsertFolder(folder)
            return true
        } catch {
            guard generation == connectionGeneration else { return false }
            folderEditorError = Self.folderErrorMessage(error)
            return false
        }
    }

    /// Delete a folder; its conversations return to History and nothing is deleted.
    public func deleteFolder(_ folderID: UUID) async {
        guard let api else { return }
        let generation = connectionGeneration
        historyReconciliationID = nil
        do {
            try await api.deleteFolder(folderID)
            guard generation == connectionGeneration else { return }
            // A reconciliation begun while the delete was in flight may hold an
            // index read before it; this answer is newer.
            historyReconciliationID = nil
            folders.removeAll { $0.id == folderID }
            folderProposals.removeAll { $0.targetFolderID == folderID }
            let members = history.filter { $0.folderID == folderID }.map(\.sessionID)
            try await applyFolderMembership(sessionIDs: members, folderID: nil)
        } catch {
            guard generation == connectionGeneration else { return }
            present(error)
        }
    }

    /// File a conversation in a folder, or unfile it with an explicit null.
    public func moveSession(_ sessionID: UUID, toFolder folderID: UUID?) async {
        guard let api else { return }
        let generation = connectionGeneration
        historyReconciliationID = nil
        do {
            let session = try await api.setSessionFolder(sessionID, folderID: folderID)
            guard generation == connectionGeneration else { return }
            // A reconciliation begun while the move was in flight may hold an
            // index read before it; this answer is newer.
            historyReconciliationID = nil
            let existing = history.first { $0.sessionID == sessionID }
            try await store(session: session, lastRunID: session.lastRunID ?? existing?.lastRunID)
            folderProposals.removeAll { $0.memberSessionIDs.contains(sessionID) }
        } catch {
            guard generation == connectionGeneration else { return }
            present(error)
        }
    }

    /// Accept a proposal, under a name the owner typed when one is given. From
    /// the name sheet, a taken or refused name — or any other failure — stays in
    /// `folderEditorError` with the proposal still open; a proposal resolved
    /// elsewhere is a refresh either way. True once the proposal is no longer
    /// open here, which is when the sheet may close.
    @discardableResult
    public func acceptFolderProposal(_ proposalID: UUID, name: String? = nil) async -> Bool {
        guard let api else { return false }
        guard let proposal = folderProposals.first(where: { $0.id == proposalID }) else { return true }
        let generation = connectionGeneration
        let override = name?.trimmingCharacters(in: .whitespacesAndNewlines)
        if override != nil { folderEditorError = nil }
        pendingFolderProposalIDs.insert(proposalID)
        defer { pendingFolderProposalIDs.remove(proposalID) }
        historyReconciliationID = nil
        do {
            let resolved = try await api.acceptFolderProposal(proposalID, name: override)
            guard generation == connectionGeneration else { return false }
            folderProposals.removeAll { $0.id == proposalID }
            if let folderID = resolved.resultingFolderID {
                try await applyFolderMembership(
                    sessionIDs: proposal.memberSessionIDs, folderID: folderID
                )
            }
            try? await reconcileHistory()
            return true
        } catch {
            guard generation == connectionGeneration else { return false }
            if override != nil, !Self.isResolvedElsewhere(error) {
                folderEditorError = Self.folderErrorMessage(error)
                return false
            }
            await handleProposalResolutionFailure(error, proposalID: proposalID)
            return !folderProposals.contains { $0.id == proposalID }
        }
    }

    public func declineFolderProposal(_ proposalID: UUID) async {
        guard let api else { return }
        let generation = connectionGeneration
        pendingFolderProposalIDs.insert(proposalID)
        defer { pendingFolderProposalIDs.remove(proposalID) }
        do {
            _ = try await api.declineFolderProposal(proposalID)
            guard generation == connectionGeneration else { return }
            folderProposals.removeAll { $0.id == proposalID }
            try? await reconcileHistory()
        } catch {
            guard generation == connectionGeneration else { return }
            await handleProposalResolutionFailure(error, proposalID: proposalID)
        }
    }

    public func clearFolderEditorError() { folderEditorError = nil }

    /// A proposal resolved elsewhere is a refresh, not an error.
    private func handleProposalResolutionFailure(_ error: Error, proposalID: UUID) async {
        if Self.isResolvedElsewhere(error) {
            folderProposals.removeAll { $0.id == proposalID }
            try? await reconcileHistory()
            return
        }
        present(error)
    }

    /// A 404, or a 409 other than a taken name: the proposal was resolved or
    /// withdrawn elsewhere. A taken name leaves it open for another name.
    private static func isResolvedElsewhere(_ error: Error) -> Bool {
        guard case HTTPTransportError.api(let apiError) = error else { return false }
        switch apiError.statusCode {
        case 404: return true
        case 409: return apiError.details.reason != "folder_name_taken"
        default: return false
        }
    }

    private func upsertFolder(_ folder: FolderView) {
        var next = folders.filter { $0.id != folder.id }
        next.append(folder)
        folders = next.sorted(by: GroupedConversationHistory.folderOrder)
    }

    private func applyFolderMembership(sessionIDs: [UUID], folderID: UUID?) async throws {
        for sessionID in sessionIDs {
            guard var entry = history.first(where: { $0.sessionID == sessionID }) else { continue }
            entry.folderID = folderID
            try await historyStore.upsert(entry)
        }
        history = try await historyStore.list()
    }

    /// Never throws: the folder surface is optional, and its absence or a
    /// transient failure must not turn history reconciliation into a banner.
    private func reconcileFolders(
        using api: VeetbotAPIClient, reconciliationID: UUID, supported: Bool
    ) async {
        guard supported else {
            // An older server, or an empty index: nothing to ask for.
            publishFolderSurface(folders: [], proposals: [], available: false)
            return
        }
        do {
            var loaded: [FolderView] = []
            var cursor: String?
            var seenCursors: Set<String> = []
            repeat {
                let page = try await api.listFolders(cursor: cursor)
                guard historyReconciliationID == reconciliationID else { return }
                loaded.append(contentsOf: page.items)
                cursor = try nextPageCursor(page.nextCursor, seen: &seenCursors)
            } while cursor != nil
            let proposals = try await api.listFolderProposals().items
            guard historyReconciliationID == reconciliationID else { return }
            publishFolderSurface(
                folders: loaded.sorted(by: GroupedConversationHistory.folderOrder),
                proposals: proposals,
                available: true
            )
        } catch let error as VeetbotAPIClientError {
            guard case .foldersUnavailable = error,
                historyReconciliationID == reconciliationID
            else { return }
            publishFolderSurface(folders: [], proposals: [], available: false)
        } catch {
            // Any other failure keeps the previous folder state.
        }
    }

    /// The sidebar sync runs every 30 seconds. Publishing unchanged values would
    /// redraw the sidebar and the open conversation each time, so only changes
    /// are published. The folders are in place before the surface appears and
    /// are cleared only after it has gone.
    private func publishFolderSurface(
        folders newFolders: [FolderView], proposals: [FolderProposalView], available: Bool
    ) {
        if !available, foldersAvailable { foldersAvailable = false }
        if folders != newFolders { folders = newFolders }
        if folderProposals != proposals { folderProposals = proposals }
        if available, !foldersAvailable { foldersAvailable = true }
    }

    private func resetFolderState() {
        folders = []
        folderProposals = []
        foldersAvailable = false
        folderEditorError = nil
        pendingFolderProposalIDs = []
    }

    private static func folderErrorMessage(_ error: Error) -> String {
        if case HTTPTransportError.api(let apiError) = error {
            return apiError.message
        }
        return error.localizedDescription
    }

    public func reportConnectionError(_ error: Error) { present(error) }

    public func openSharedSession(_ id: UUID) async {
        guard let api else { return }
        do {
            let session = try await api.getSession(id)
            try await store(session: session, lastRunID: session.activeRunID ?? session.lastRunID)
            if let entry = history.first(where: { $0.sessionID == id }) { await selectSession(entry) }
        } catch { present(error) }
    }

    /// Clear selection, attention focus and in-flight observation state together.
    private func resetSelectedSession() {
        selectionRequestID = nil
        operationalAttentionSessionID = nil
        watchTasks.cancel()
        observedTerminalNotificationRunID = nil
        loadedNotificationSessionID = nil
        selectedSessionID = nil
        sessionBusy = false
        loadedApprovalIDs.removeAll()
        pendingSubmission = nil
        clearAttachments()
        notificationFocus = nil
        notificationNavigationID = nil
        activeTaskGrant = nil
        connectedWebsiteProfileID = nil
        websiteOffer = nil
        pendingWebsiteOffer = nil
        runState.reset()
    }

    /// Restore one conversation while retaining explicit attention to a hidden operational run.
    public func selectSession(
        _ entry: SessionHistoryEntry,
        preferredRunID: UUID? = nil,
        operationalAttention: Bool = false
    ) async {
        guard let api, !removedHistorySessionIDs.contains(entry.sessionID) else { return }
        let requestID = UUID()
        selectionRequestID = requestID
        operationalAttentionSessionID = operationalAttention ? entry.sessionID : nil
        watchTasks.cancel()
        if selectedSessionID != entry.sessionID { clearAttachments() }
        observedTerminalNotificationRunID = nil
        loadedNotificationSessionID = nil
        selectedSessionID = entry.sessionID
        sessionBusy = false
        loadedApprovalIDs.removeAll()
        pendingSubmission = nil
        notificationFocus = nil
        notificationNavigationID = nil
        activeTaskGrant = nil
        connectedWebsiteProfileID = nil
        websiteOffer = nil
        runState.reset()
        let log = ConversationDiagnostics.logger
        let trace = requestID.uuidString.prefix(8)
        log.notice("select \(trace, privacy: .public) session=\(entry.sessionID.uuidString, privacy: .public)")
        do {
            let session = try await api.getSession(entry.sessionID)
            guard selectionRequestID == requestID,
                !removedHistorySessionIDs.contains(entry.sessionID)
            else { return }
            connectedWebsiteProfileID = Self.websiteProfileID(session)
            if session.isOperational, operationalAttention {
                try await historyStore.delete(sessionID: session.id)
                history = try await historyStore.list()
            } else {
                try await store(
                    session: session,
                    lastRunID: session.activeRunID ?? session.lastRunID ?? entry.lastRunID
                )
            }
            guard selectionRequestID == requestID else {
                if removedHistorySessionIDs.contains(entry.sessionID) {
                    try? await historyStore.delete(sessionID: entry.sessionID)
                    history =
                        (try? await historyStore.list())
                        ?? history.filter {
                            $0.sessionID != entry.sessionID
                        }
                }
                log.notice("select \(trace, privacy: .public) superseded after history store")
                return
            }
            // Read status before the transcript so a terminal snapshot guarantees
            // the following message pages include its persisted final result.
            let restoredRun: RunView?
            if let runID = preferredRunID
                ?? session.activeRunID
                ?? session.lastRunID
                ?? entry.lastRunID
            {
                let run = try await api.getRun(runID)
                guard selectionRequestID == requestID else { return }
                guard run.sessionID == session.id else {
                    throw HTTPTransportError.invalidResponse
                }
                restoredRun = run
            } else {
                restoredRun = nil
            }
            let messages = try await loadSessionMessages(
                api: api,
                sessionID: session.id,
                requestID: requestID
            )
            guard selectionRequestID == requestID else {
                log.notice("select \(trace, privacy: .public) superseded after messages")
                return
            }
            runState.restore(messages: messages)
            log.notice(
                "select \(trace, privacy: .public) restored messages=\(messages.count) rows=\(self.runState.activityTimeline.count) run=\(restoredRun?.id.uuidString ?? "none", privacy: .public) status=\(restoredRun.map { String(describing: $0.status) } ?? "none", privacy: .public)"
            )
            if let run = restoredRun {
                runState.seed(run: run)
                // Historical reports need not wait for their activity replay to
                // reach the terminal event before acknowledging a loaded result.
                if run.status.isTerminal { observedTerminalNotificationRunID = run.id }
                watch(runID: run.id, touchHistoryOnCompletion: run.status.isActive, historical: run.status.isTerminal)
                // The stream is a fast path. A run waiting on the owner has to show
                // its approval even when the stream cannot connect; if this read
                // fails too, the stream reports it.
                if run.status == .waitingForApproval {
                    Task { await refreshPendingApprovals(presentingFailure: false) }
                }
            }
            loadedNotificationSessionID = session.id
            Task { await synchronizeNotifications() }
            if selectedSessionUsesWebsiteProfile {
                await loadTaskGrant()
            }
        } catch {
            log.notice(
                "select \(trace, privacy: .public) failed current=\(self.selectionRequestID == requestID) error=\(String(describing: type(of: error)), privacy: .public)"
            )
            if selectionRequestID == requestID {
                present(error)
            }
        }
    }

    private func loadSessionMessages(
        api: VeetbotAPIClient,
        sessionID: UUID,
        requestID: UUID?
    ) async throws -> [SessionMessageView] {
        var messages: [SessionMessageView] = []
        var cursor: String?
        var seenCursors: Set<String> = []
        repeat {
            let page = try await api.listSessionMessages(
                sessionID: sessionID,
                cursor: cursor
            )
            guard selectionRequestID == requestID else { return [] }
            messages.append(contentsOf: page.items)
            cursor = try nextPageCursor(page.nextCursor, seen: &seenCursors)
        } while cursor != nil
        return messages
    }

    public func deleteSessionEverywhere(_ entry: SessionHistoryEntry) async {
        guard let api else { return }
        historyReconciliationID = nil
        deletingHistorySessionIDs.insert(entry.sessionID)
        defer { deletingHistorySessionIDs.remove(entry.sessionID) }
        do {
            try await api.deleteSession(entry.sessionID)
            removedHistorySessionIDs.insert(entry.sessionID)
            historyReconciliationID = nil
            if selectedSessionID == entry.sessionID { newSession() }
            history.removeAll { $0.sessionID == entry.sessionID }
            try await historyStore.delete(sessionID: entry.sessionID)
            history = try await historyStore.list()
            await artifactCache.removeAll()
        } catch {
            present(error)
        }
    }

    public func synchronizeHistory() async {
        do {
            try await reconcileHistory()
        } catch let error as VeetbotAPIClientError {
            present(error)
        } catch let error as HTTPTransportError {
            if case .reauthenticationRequired = error {
                present(error)
            }
        } catch {
            // Background reconciliation is best effort; direct user actions
            // still surface their own failures.
        }
    }

    /// Empties this device's cache of the server's chats and artifacts, then
    /// reloads the list from the server. Conversations stay on the server;
    /// a failure leaves its error in place of the confirmation.
    @discardableResult
    public func clearLocalCache() async -> Bool {
        guard isConfigured else { return false }
        do {
            for entry in try await historyStore.list() {
                try await historyStore.delete(sessionID: entry.sessionID)
            }
            await artifactCache.removeAll()
            history = []
            try await reconcileHistory()
            history = try await historyStore.list()
            toasts.show("Cleared. Chats reload from the server.")
            return true
        } catch {
            history = (try? await historyStore.list()) ?? history
            present(error)
            return false
        }
    }

    func refreshScheduledReportHistory() async {
        guard isConfigured, notificationSyncActive, !isReconfiguring,
            historyReconciliationID == nil else { return }
        let selection = selectionRequestID
        let sessionID = selectedSessionID
        let previousRun = runState.activeRunID
        let generation = connectionGeneration
        do {
            try await reconcileHistory()
            guard let api, let sessionID, let previousRun,
                let latest = history.first(where: { $0.sessionID == sessionID })?.lastRunID,
                latest != previousRun else { return }
            func stillOpen() -> Bool {
                generation == connectionGeneration && selection == selectionRequestID
                    && sessionID == selectedSessionID && sessionID == loadedNotificationSessionID
                    && previousRun == runState.activeRunID && runState.runStatus?.isTerminal == true
                    && !isSending && !runState.hasUnreadFollowUps
            }
            guard stillOpen() else { return }
            let run = try await api.getRun(latest)
            guard stillOpen(), run.sessionID == sessionID, run.status.isTerminal else { return }
            let messages = try await loadSessionMessages(api: api, sessionID: sessionID, requestID: selection)
            guard stillOpen() else { return }
            watchTasks.cancel()
            runState.merge(messages: messages)
            runState.seed(run: run)
            observedTerminalNotificationRunID = run.id
            watch(runID: run.id, touchHistoryOnCompletion: false, historical: true)
        } catch {
            // The next foreground refresh retries a report that could not be loaded.
        }
    }

    /// Refresh paginated history without overriding newer selections or restoring internal rows.
    private func reconcileHistory() async throws {
        guard let api else { return }
        let reconciliationID = UUID()
        historyReconciliationID = reconciliationID
        defer {
            if historyReconciliationID == reconciliationID {
                historyReconciliationID = nil
            }
        }
        let locallyKnownAtStart = Set(history.map(\.sessionID))
        var cursor: String?
        var seenCursors: Set<String> = []
        var serverIDs: Set<UUID> = []
        var serverSpeaksFolders = false
        repeat {
            let page = try await api.listSessions(cursor: cursor)
            lastVerifiedAt = Date()
            guard historyReconciliationID == reconciliationID else { return }
            for session in page.items {
                // A cached internal session left unlisted is pruned below.
                guard !session.isOperational else { continue }
                serverIDs.insert(session.id)
                serverSpeaksFolders = serverSpeaksFolders || session.folderSupported
                guard !removedHistorySessionIDs.contains(session.id),
                    !deletingHistorySessionIDs.contains(session.id)
                else { continue }
                let existing = history.first { $0.sessionID == session.id }
                let entry = Self.mergedHistoryEntry(
                    session: session,
                    existing: existing,
                    lastRunID: session.lastRunID,
                    suggestedTitle: nil,
                    touchedAt: session.updatedAt
                )
                try await historyStore.upsert(entry)
                guard historyReconciliationID == reconciliationID else {
                    await discardSuccessfullyDeletedHistory()
                    return
                }
            }
            cursor = try nextPageCursor(page.nextCursor, seen: &seenCursors)
        } while cursor != nil

        let missingResolutions = try await resolveMissingSessions(
            locallyKnownAtStart.subtracting(serverIDs),
            using: api
        )
        guard historyReconciliationID == reconciliationID else { return }
        var prunedHistory = false
        for resolution in missingResolutions {
            switch resolution {
            case .found(let session) where session.isOperational:
                // Preserve the server audit session; remove only its local Chat row.
                try await historyStore.delete(sessionID: session.id)
                guard historyReconciliationID == reconciliationID else { return }
                if selectedSessionID == session.id, operationalAttentionSessionID != session.id {
                    resetSelectedSession()
                }
            case .found(let session):
                guard !removedHistorySessionIDs.contains(session.id),
                    !deletingHistorySessionIDs.contains(session.id)
                else { continue }
                let existing = history.first { $0.sessionID == session.id }
                let entry = Self.mergedHistoryEntry(
                    session: session,
                    existing: existing,
                    lastRunID: session.lastRunID,
                    suggestedTitle: nil,
                    touchedAt: session.updatedAt
                )
                try await historyStore.upsert(entry)
                guard historyReconciliationID == reconciliationID else {
                    await discardSuccessfullyDeletedHistory()
                    return
                }
            case .deleted(let sessionID):
                try await historyStore.delete(sessionID: sessionID)
                guard historyReconciliationID == reconciliationID else { return }
                prunedHistory = true
                if selectedSessionID == sessionID {
                    resetSelectedSession()
                }
            }
        }
        let reconciledHistory = try await historyStore.list()
        guard historyReconciliationID == reconciliationID else { return }
        if history != reconciledHistory {
            history = reconciledHistory
        }
        if prunedHistory {
            await artifactCache.removeAll()
        }
        await reconcileFolders(
            using: api, reconciliationID: reconciliationID, supported: serverSpeaksFolders
        )
    }

    private func discardSuccessfullyDeletedHistory() async {
        for sessionID in removedHistorySessionIDs {
            try? await historyStore.delete(sessionID: sessionID)
        }
    }

    /// Submits one optimistic turn, preserving the prior history on failure.
    @discardableResult
    public func send(_ rawText: String) async -> Bool {
        let text = rawText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty || !attachments.isEmpty, isConfigured, let api else { return false }
        guard !isSending else { return false }

        if runState.isRunActive {
            if runState.runStatus == .waitingForUser,
                let prompt = runState.clarifyingQuestion
            {
                // An answer is text; staged attachments wait for the next message.
                guard !text.isEmpty else { return false }
                return await answerQuestion(prompt, answer: text)
            } else {
                return await sendFollowUp(text, api: api)
            }
        }

        guard attachmentsReady else {
            errorMessage = "Wait for the attachments to finish uploading, or remove them."
            return false
        }
        // A follow-up takes ownership before its first suspension; a delayed
        // historical replay must not replace the optimistic message or new run.
        let interruptedRunID = runState.runStatus?.isTerminal == true ? runState.activeRunID : nil
        let submissionSelectionID = selectionRequestID
        watchTasks.cancel()
        isSending = true
        sessionBusy = false
        defer {
            isSending = false
            // A failed submission leaves the previous terminal run in place.
            // Resume its history only while it still owns this selection.
            if let interruptedRunID, selectionRequestID == submissionSelectionID,
                runState.activeRunID == interruptedRunID, runState.runStatus?.isTerminal == true {
                watch(runID: interruptedRunID, touchHistoryOnCompletion: false, historical: true)
            }
        }
        let sentAttachments = attachments
        let content: [ContentBlock] =
            sentAttachments.compactMap(\.contentBlock) + (text.isEmpty ? [] : [.text(text)])
        let suggestedTitle = text.isEmpty ? (sentAttachments.first?.filename ?? "") : text
        // The key covers the attachments too: the same words with other files
        // are a different message, never a replay of the first.
        let signature = ([text, selectedBrowserProfileID?.uuidString ?? ""]
            + sentAttachments.compactMap { $0.artifactID?.uuidString })
            .joined(separator: "\u{1F}")
        let idempotencyKey: String
        if let pendingSubmission, pendingSubmission.signature == signature {
            idempotencyKey = pendingSubmission.key
        } else {
            idempotencyKey = UUID().uuidString.lowercased()
            pendingSubmission = (signature, idempotencyKey)
        }
        runState.beginPendingUserMessage(
            content: content,
            submissionID: idempotencyKey
        )
        do {
            let session: SessionView
            if let selectedSessionID {
                // A follow-up sent while a deploy restarts the API waits for it.
                session = try await api.getSession(
                    selectedSessionID, restartWindow: TransportRequest.serverRestartWindow)
            } else {
                session = try await createSelectedSession(suggestedTitle: suggestedTitle)
            }
            let submit = try await api.submitMessage(
                sessionID: session.id,
                content: content,
                idempotencyKey: idempotencyKey,
                browserProfileID: session.metadata["browser_profile_id"] == nil
                    ? selectedBrowserProfileID : nil
            )
            connectedWebsiteProfileID = Self.websiteProfileID(session) ?? selectedBrowserProfileID
            // The new message closes the previous offer on the server.
            websiteOffer = nil
            runState.begin(runID: submit.runID, status: submit.status)
            removeSentAttachments(sentAttachments)
            do {
                try await store(
                    session: session,
                    lastRunID: submit.runID,
                    suggestedTitle: suggestedTitle,
                    touchedNow: true
                )
            } catch {
                // The server accepted the message; a local cache failure must
                // not invite a second submission with a new idempotency key.
                present(error)
            }
            watch(runID: submit.runID)
            pendingSubmission = nil
            return true
        } catch {
            runState.discardPendingUserMessage(submissionID: idempotencyKey)
            // The owner moved to another conversation while this one was created.
            if error is CancellationError { return false }
            if let apiError = apiError(from: error),
                apiError.code == .conflict,
                apiError.details.reason == "active_run_exists",
                let runID = apiError.details.runID
            {
                pendingSubmission = nil
                sessionBusy = true
                errorMessage = "This session is busy; attached to its active run."
                do {
                    let run = try await api.getRun(runID)
                    runState.seed(run: run)
                    watch(runID: runID, touchHistoryOnCompletion: run.status.isActive)
                } catch {
                    present(error)
                }
            } else if let apiError = apiError(from: error),
                apiError.statusCode == 404,
                apiError.message == "artifact not found"
            {
                // An upload that expired or was removed cannot be sent; the owner
                // attaches the file again.
                pendingSubmission = nil
                markAttachmentsFailed(
                    sentAttachments,
                    message: "This file is no longer available. Remove it and attach it again."
                )
                present(error)
            } else {
                present(error)
            }
            return false
        }
    }

    // MARK: - Follow-ups to a working run (ADR-0324)

    /// False once the server has refused a follow-up the way it did before
    /// steering; the composer then waits for the run, as it used to.
    @Published public private(set) var acceptsFollowUps = true
    private var pendingFollowUpSubmission: (signature: String, key: String)?
    /// The ended run whose unread follow-ups wait for an in-flight submission.
    private var settlementAwaitingSubmission: UUID?

    /// Send words to the run that is already working. Staged files stay staged
    /// for the next message, because a follow-up is text.
    private func sendFollowUp(_ text: String, api: VeetbotAPIClient) async -> Bool {
        guard !text.isEmpty, acceptsFollowUps, let sessionID = selectedSessionID else {
            sessionBusy = true
            errorMessage = "Veetbot is still working. Wait for it to finish, or stop it."
            return false
        }
        // The same words retried after an unclear failure keep their key, so
        // a follow-up the server did accept is replayed, not sent twice.
        let signature = "\(sessionID.uuidString)\u{1F}\(text)"
        let key: String
        if let pendingFollowUpSubmission, pendingFollowUpSubmission.signature == signature {
            key = pendingFollowUpSubmission.key
        } else {
            key = UUID().uuidString.lowercased()
            pendingFollowUpSubmission = (signature, key)
        }
        isSending = true
        defer {
            isSending = false
            if let runID = settlementAwaitingSubmission {
                // The run ended while this was in flight; settle now that its
                // identifier is known.
                settlementAwaitingSubmission = nil
                Task { await self.settleUnreadFollowUps(after: runID) }
            }
        }
        runState.beginFollowUp(content: [.text(text)], submissionID: key)
        // An answer belongs to the chat and connection that asked. After either
        // changes, even back to the same chat, it must not touch what is shown.
        let selection = selectionRequestID
        let connection = connectionGeneration
        func stillShown() -> Bool {
            selectedSessionID == sessionID && selectionRequestID == selection
                && connectionGeneration == connection
        }
        do {
            let submit = try await api.submitMessage(
                sessionID: sessionID, content: [.text(text)], idempotencyKey: key
            )
            guard stillShown() else { return true }
            pendingFollowUpSubmission = nil
            if let pendingInputID = submit.pendingInputID {
                runState.confirmFollowUp(submissionID: key, pendingInputID: pendingInputID)
            } else {
                // The run ended first, so the server started a new one from these words.
                runState.adoptFollowUpAsMessage(submissionID: key)
                runState.begin(runID: submit.runID, status: submit.status)
                watch(runID: submit.runID)
            }
            return true
        } catch {
            guard stillShown() else { return false }
            runState.discardFollowUp(submissionID: key)
            if error is CancellationError { return false }
            guard let apiError = apiError(from: error), apiError.code == .conflict else {
                present(error)
                return false
            }
            // A conflict is the server's definite answer: nothing was accepted.
            pendingFollowUpSubmission = nil
            switch apiError.details.reason {
            case "active_run_exists":
                acceptsFollowUps = false
                sessionBusy = true
                errorMessage = "Veetbot is still working. Wait for it to finish, or stop it."
            case "pending_input_limit":
                errorMessage = "Veetbot is holding as many follow-ups as it can. Wait for it to read one."
            default:
                present(error)
            }
            return false
        }
    }

    /// Put follow-ups no run read back in the message box, ahead of any draft.
    private func returnToComposer(_ texts: [String]) {
        guard !texts.isEmpty else { return }
        composerText = (texts + (composerText.isEmpty ? [] : [composerText]))
            .joined(separator: "\n")
        errorMessage = texts.count == 1
            ? "Veetbot stopped before reading your follow-up. It is back in the message box."
            : "Veetbot stopped before reading your follow-ups. They are back in the message box."
    }

    /// After a run ends with follow-ups unread: follow the run the server
    /// started from them, or return them to the composer. Called last in the
    /// watch task, because watching the next run replaces that task.
    private func settleUnreadFollowUps(after runID: UUID) async {
        guard runState.hasUnreadFollowUps, runState.activeRunID == runID,
            runState.runStatus?.isTerminal == true, let api, let sessionID = selectedSessionID
        else { return }
        guard !isSending else {
            // The run may already have read the follow-up whose acceptance is
            // still in flight; decide once its identifier is known.
            settlementAwaitingSubmission = runID
            return
        }
        // A failed read must not strand the follow-ups as waiting: try again a
        // few times, for this chat only, before reporting it.
        for attempt in 1...Self.settlementAttempts {
            do {
                let session = try await api.getSession(sessionID)
                guard selectedSessionID == sessionID, runState.activeRunID == runID else { return }
                let next =
                    session.activeRunID ?? (session.lastRunID == runID ? nil : session.lastRunID)
                guard let next else {
                    returnToComposer(runState.dropUnreadFollowUps())
                    return
                }
                let run = try await api.getRun(next)
                guard selectedSessionID == sessionID, runState.activeRunID == runID else { return }
                // Only what the ended run left can be dropped when the next run starts.
                runState.markUnreadFollowUpsOrphaned()
                runState.seed(run: run)
                watch(runID: next)
                return
            } catch is CancellationError {
                return
            } catch {
                guard selectedSessionID == sessionID, runState.activeRunID == runID else { return }
                guard attempt < Self.settlementAttempts else {
                    present(error)
                    return
                }
                try? await Task.sleep(nanoseconds: UInt64(attempt) * 300_000_000)
            }
        }
    }

    private static let settlementAttempts = 3

    // MARK: - Attachments (ADR-0120)

    /// Every staged file has finished uploading; a message may carry them now.
    public var attachmentsReady: Bool {
        attachments.allSatisfy { $0.artifactID != nil }
    }

    /// Stage files picked or dropped by URL and start uploading each.
    public func attach(fileURLs: [URL]) async {
        guard isConfigured else { return }
        for url in fileURLs {
            guard reserveAttachmentSlot() else { return }
            do {
                let staged = try await Task.detached(priority: .userInitiated) {
                    try AttachmentStaging.stage(fileURL: url)
                }.value
                enqueue(staged)
            } catch {
                present(error)
            }
        }
    }

    /// Stage what a drag or the photo picker carries and start uploading each.
    public func attach(itemProviders: [NSItemProvider]) async {
        guard isConfigured else { return }
        for provider in itemProviders {
            guard reserveAttachmentSlot() else { return }
            do {
                enqueue(try await AttachmentStaging.stage(itemProvider: provider))
            } catch {
                present(error)
            }
        }
    }

    public func removeAttachment(_ id: UUID) {
        attachmentUploads.removeValue(forKey: id)?.cancel()
        stagedAttachments.removeValue(forKey: id)
        attachments.removeAll { $0.id == id }
    }

    public func retryAttachment(_ id: UUID) {
        guard stagedAttachments[id] != nil,
            let index = attachments.firstIndex(where: { $0.id == id })
        else { return }
        attachments[index].state = .uploading(progress: 0)
        startUpload(id)
    }

    private func reserveAttachmentSlot() -> Bool {
        guard attachments.count < ComposerAttachment.maximumPerMessage else {
            errorMessage =
                "A message can carry at most \(ComposerAttachment.maximumPerMessage) attachments."
            return false
        }
        return true
    }

    private func enqueue(_ staged: StagedAttachment) {
        guard reserveAttachmentSlot() else { return }
        let id = UUID()
        stagedAttachments[id] = staged
        attachments.append(
            ComposerAttachment(
                id: id,
                filename: staged.filename,
                mediaType: staged.mediaType,
                state: .uploading(progress: 0)
            )
        )
        startUpload(id)
    }

    private func startUpload(_ id: UUID) {
        guard let api, let staged = stagedAttachments[id] else { return }
        let generation = attachmentGeneration
        let reportProgress: @Sendable (Double) -> Void = { [weak self] fraction in
            Task { @MainActor in
                self?.updateUploadProgress(id, fraction, generation: generation)
            }
        }
        attachmentUploads[id]?.cancel()
        attachmentUploads[id] = Task { [weak self] in
            guard let self else { return }
            do {
                let sessionID = try await self.uploadSessionID(suggestedTitle: staged.filename)
                guard self.attachmentGeneration == generation else { return }
                let artifact = try await api.uploadArtifact(
                    sessionID: sessionID,
                    data: staged.data,
                    filename: staged.filename,
                    mediaType: staged.mediaType,
                    // One key per staged file: a retry replays the stored upload.
                    idempotencyKey: id.uuidString.lowercased(),
                    progress: reportProgress
                )
                guard self.attachmentGeneration == generation else { return }
                self.setAttachmentState(
                    id,
                    .uploaded(artifactID: artifact.id, mediaType: artifact.mediaType)
                )
            } catch is CancellationError {
                return
            } catch {
                guard self.attachmentGeneration == generation else { return }
                self.setAttachmentState(id, .failed(message: Self.uploadFailureMessage(error)))
            }
            self.attachmentUploads[id] = nil
        }
    }

    private func updateUploadProgress(_ id: UUID, _ fraction: Double, generation: UUID) {
        guard attachmentGeneration == generation,
            let index = attachments.firstIndex(where: { $0.id == id }),
            case .uploading = attachments[index].state
        else { return }
        attachments[index].state = .uploading(progress: fraction)
    }

    private func setAttachmentState(_ id: UUID, _ state: ComposerAttachment.State) {
        guard let index = attachments.firstIndex(where: { $0.id == id }) else { return }
        attachments[index].state = state
    }

    private func removeSentAttachments(_ sent: [ComposerAttachment]) {
        for attachment in sent {
            stagedAttachments.removeValue(forKey: attachment.id)
            attachmentUploads.removeValue(forKey: attachment.id)?.cancel()
        }
        let sentIDs = Set(sent.map(\.id))
        attachments.removeAll { sentIDs.contains($0.id) }
    }

    private func markAttachmentsFailed(_ failed: [ComposerAttachment], message: String) {
        for attachment in failed {
            stagedAttachments.removeValue(forKey: attachment.id)
            setAttachmentState(attachment.id, .failed(message: message))
        }
    }

    private func clearAttachments() {
        attachmentGeneration = UUID()
        for task in attachmentUploads.values { task.cancel() }
        attachmentUploads.removeAll()
        stagedAttachments.removeAll()
        attachments.removeAll()
        sessionCreation?.cancel()
        sessionCreation = nil
    }

    /// The conversation an upload belongs to, creating it at most once for
    /// several files dropped together.
    private func uploadSessionID(suggestedTitle: String) async throws -> UUID {
        if let selectedSessionID { return selectedSessionID }
        return try await createSelectedSession(suggestedTitle: suggestedTitle).id
    }

    private func createSelectedSession(suggestedTitle: String) async throws -> SessionView {
        if let sessionCreation { return try await sessionCreation.value }
        guard let api else { throw HTTPTransportError.notConfigured }
        let generation = attachmentGeneration
        let browserProfileID = selectedBrowserProfileID
        let creation = Task { try await api.createSession(browserProfileID: browserProfileID) }
        sessionCreation = creation
        let session: SessionView
        do {
            session = try await creation.value
        } catch {
            if sessionCreation == creation { sessionCreation = nil }
            throw error
        }
        guard attachmentGeneration == generation else { throw CancellationError() }
        if sessionCreation == creation {
            sessionCreation = nil
            selectedSessionID = session.id
            loadedNotificationSessionID = session.id
            connectedWebsiteProfileID = Self.websiteProfileID(session)
            try await store(session: session, lastRunID: nil, suggestedTitle: suggestedTitle)
        }
        return session
    }

    private static func uploadFailureMessage(_ error: Error) -> String {
        if let attachmentError = error as? VeetbotAPIClientError {
            return attachmentError.localizedDescription
        }
        if case HTTPTransportError.api(let apiError) = error, apiError.statusCode == 413 {
            return "This file is larger than the server accepts."
        }
        return (error as? LocalizedError)?.errorDescription ?? "The upload failed."
    }

    @discardableResult
    public func answerQuestion(
        _ prompt: ClarifyingQuestionPrompt,
        answer rawAnswer: String
    ) async -> Bool {
        guard let api, runState.runStatus == .waitingForUser else { return false }
        guard prompt.acceptsReply() else { return false }
        let answer = rawAnswer.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !answer.isEmpty else { return false }
        isSending = true
        defer { isSending = false }
        do {
            let result = try await api.deliverInput(
                runID: prompt.runID,
                content: [.text(answer)],
                questionID: prompt.questionID
            )
            // The answer is the owner's next message, which closes the offer.
            websiteOffer = nil
            websiteOfferGeneration += 1
            runState.acceptedAnswer(questionID: prompt.questionID, runID: result.runID, status: result.status)
            try await touchSelectedHistory(lastRunID: result.runID)
            // The existing SSE connection remains open while the run is suspended.
            return true
        } catch {
            present(error)
            return false
        }
    }

    /// ADR-0280: the sign-in card's main button opens the device sign-in for
    /// the website the run waits on; without one, Website Access.
    public func signInToContinue(_ prompt: ClarifyingQuestionPrompt) async {
        guard let profileID = prompt.signIn?.profileID else {
            isWebsiteAccessPresented = true
            return
        }
        let sessionID = selectedSessionID
        if !browserProfiles.contains(where: { $0.id == profileID }), let api {
            try? await reloadBrowserProfiles(using: api)
        }
        // The owner may have moved on, or the run resumed or ended, while the
        // saved logins loaded: open nothing unless this card still waits.
        guard selectedSessionID == sessionID, runState.activeRunID == prompt.runID,
            runState.clarifyingQuestion?.questionID == prompt.questionID
        else { return }
        guard let profile = browserProfiles.first(where: { $0.id == profileID }),
            await beginSignIn(profile: profile, startOrigin: prompt.signIn?.origin, from: .chat)
        else {
            isWebsiteAccessPresented = true
            return
        }
    }

    public func cancelActiveRun() async {
        guard let api, let runID = runState.activeRunID, runState.isRunActive else { return }
        do {
            let run = try await api.cancelRun(runID)
            runState.seed(run: run)
        } catch {
            present(error)
        }
    }

    /// What the server withdrew, by the reason it gives for the conflict.
    private static let withdrawnOffers: [String: String] = [
        "task_grant_unavailable": "Task permission",
        "task_grant_offer_mismatch": "Task permission",
        "request_grant_unavailable": "Allow for this request",
        "request_grant_offer_mismatch": "Allow for this request",
    ]

    /// What the card says when the server withdrew the permission it offered.
    /// It names the card's own single-use button: "Allow once" on a website
    /// card, "Approve once" on every other.
    private static func withdrawnOfferMessage(_ reason: String, on approval: ApprovalView) -> String? {
        guard let offer = withdrawnOffers[reason] else { return nil }
        let websiteCard = BrowserActionApprovalPresentation(approval: approval, activeGrant: nil) != nil
        return "\(offer) is no longer available. \(websiteCard ? "Allow" : "Approve") once or Deny."
    }

    /// Resolve the owner's decision and refresh an offer that the server withdrew.
    /// A decision already on its way makes any further tap on that card a no-op.
    public func resolveApproval(
        _ approval: ApprovalView,
        decision: ApprovalDecision,
        reason: String? = nil,
        taskGrant: TaskGrantEcho? = nil
    ) async {
        guard let api, approvalsInFlight[approval.id] == nil else { return }
        let generation = connectionGeneration
        let sessionID = selectedSessionID
        approvalsInFlight[approval.id] = decision
        defer { approvalsInFlight[approval.id] = nil }
        do {
            // ADR-0302, ADR-0344, ADR-0342: allowing the request repeats the
            // card's own offer, the website login's, the job's or the script's.
            let requestGrant = decision == .approveForRequest
                ? approval.requestGrantOffer.map(RequestGrantEcho.init(offer:))
                    ?? approval.jobRequestGrantOffer.map(RequestGrantEcho.init(jobOffer:))
                    ?? approval.scriptRequestGrantOffer.map(RequestGrantEcho.init(scriptOffer:))
                : nil
            let stored = try await api.resolveApproval(
                approval.id,
                decision: decision,
                reason: reason,
                taskGrant: taskGrant,
                requestGrant: requestGrant
            )
            guard generation == connectionGeneration, sessionID == selectedSessionID else { return }
            runState.mergeApproval(stored)
            if decision == .approveForTask {
                await loadTaskGrant()
            }
            if runState.activeRunID == stored.runID {
                do {
                    let run = try await api.getRun(stored.runID)
                    guard generation == connectionGeneration, sessionID == selectedSessionID,
                        runState.activeRunID == stored.runID else { return }
                    // A slower point read cannot roll a terminal stream event back.
                    if !(runState.runStatus?.isTerminal ?? false) || run.status.isTerminal {
                        runState.seed(run: run)
                    }
                } catch {
                    guard generation == connectionGeneration, sessionID == selectedSessionID else { return }
                    errorMessage = "Your decision was saved, but progress could not be refreshed. Reopen the conversation to check the result."
                }
            }
        } catch {
            guard generation == connectionGeneration, sessionID == selectedSessionID else { return }
            if let apiError = apiError(from: error),
                apiError.code == .conflict,
                let reason = apiError.details.reason,
                Self.withdrawnOffers[reason] != nil
            {
                // The offer is gone or changed: show the card as it is now.
                do {
                    let stored = try await api.getApproval(approval.id)
                    guard generation == connectionGeneration, sessionID == selectedSessionID else { return }
                    runState.mergeApproval(stored)
                    errorMessage = Self.withdrawnOfferMessage(reason, on: stored)
                } catch {
                    guard generation == connectionGeneration, sessionID == selectedSessionID else { return }
                    present(error)
                }
            } else if let apiError = apiError(from: error),
                apiError.code == .conflict,
                apiError.details.reason == "approval_already_resolved"
            {
                do {
                    let stored = try await api.getApproval(approval.id)
                    guard generation == connectionGeneration, sessionID == selectedSessionID else { return }
                    runState.mergeApproval(stored)
                    errorMessage =
                        "This approval was already resolved; the first decision is shown."
                } catch {
                    guard generation == connectionGeneration, sessionID == selectedSessionID else { return }
                    present(error)
                }
            } else {
                present(error)
            }
        }
    }

    /// Website Access always reads the server's shared list.
    public func refreshTaskScopes() async {
        guard let api, !isSavingTaskScopes else { return }
        let generation = connectionGeneration
        do {
            let current = try await api.getBrowserTaskScopes()
            guard generation == connectionGeneration, !isSavingTaskScopes else { return }
            // A refresh started before an edit cannot roll a newer revision back.
            if current.revision >= (taskScopePolicy?.revision ?? -1) { taskScopePolicy = current }
            taskScopeError = nil
        } catch {
            guard generation == connectionGeneration else { return }
            taskScopeError = error is VeetbotAPIClientError
                ? "Task approval websites are unavailable on this server."
                : "Couldn't load task approval websites. Try again."
        }
    }

    public func addTaskScope(_ scope: TaskGrantEcho) async -> Bool {
        guard let policy = taskScopePolicy else { return false }
        if policy.scopes.contains(scope) { return true }
        return await saveTaskScopes(policy.scopes + [scope], revision: policy.revision)
    }

    public func removeTaskScope(_ scope: TaskGrantEcho) async -> Bool {
        guard let policy = taskScopePolicy else { return false }
        return await saveTaskScopes(policy.scopes.filter { $0 != scope }, revision: policy.revision)
    }

    private func saveTaskScopes(_ scopes: [TaskGrantEcho], revision: Int) async -> Bool {
        guard let api, !isSavingTaskScopes else { return false }
        let generation = connectionGeneration
        isSavingTaskScopes = true
        taskScopeError = nil
        defer { if generation == connectionGeneration { isSavingTaskScopes = false } }
        do {
            let saved = try await api.updateBrowserTaskScopes(BrowserTaskScopePolicy(revision: revision, scopes: scopes))
            guard generation == connectionGeneration else { return false }
            taskScopePolicy = saved
            await refreshTaskPermissions()
            await reconcileTaskGrant()
            return true
        } catch {
            guard generation == connectionGeneration else { return false }
            if apiError(from: error)?.code == .conflict {
                if let current = try? await api.getBrowserTaskScopes(), generation == connectionGeneration {
                    taskScopePolicy = current
                }
                guard generation == connectionGeneration else { return false }
                taskScopeError = "The website list changed on another device. Review it and try again."
            } else if let status = apiError(from: error)?.statusCode, status == 400 || status == 422 {
                taskScopeError = "Couldn't save the website list. Use a public HTTPS address with one safe path, such as https://www.duolingo.com/lesson, then try again."
            } else {
                taskScopeError = "Couldn't save the website list. Try again."
                present(error)
            }
            return false
        }
    }

    // MARK: - Task permissions (ADR-0129)

    /// Re-reads the open conversation's active task permission. The chat view
    /// calls this every 30 seconds while it is visible.
    public func reconcileTaskGrant() async {
        await loadTaskGrant()
    }

    /// The banner above the composer, while the open conversation holds an
    /// active task permission.
    public func taskGrantBannerText(now: Date = Date()) -> String? {
        guard let grant = activeTaskGrant, grant.isActive, grant.sessionID == selectedSessionID
        else { return nil }
        return grant.bannerText(now: now)
    }

    /// Settings lists every active task permission. Quiet when the server has
    /// task permissions turned off.
    public func refreshTaskPermissions() async {
        guard let api else { return }
        let generation = connectionGeneration
        do {
            let page = try await api.listBrowserTaskGrants(status: .active, limit: 200)
            guard generation == connectionGeneration else { return }
            activeTaskGrants = page.items.filter(\.isActive)
        } catch VeetbotAPIClientError.taskGrantsUnavailable {
            activeTaskGrants = []
        } catch {
            // Best effort; Settings keeps what it showed.
        }
    }

    /// Stops one task permission from Settings; no confirmation.
    public func stopTaskGrant(_ grantID: UUID) async {
        guard let api else { return }
        do {
            _ = try await api.revokeBrowserTaskGrant(grantID)
            if activeTaskGrant?.id == grantID { activeTaskGrant = nil }
        } catch VeetbotAPIClientError.taskGrantsUnavailable {
            if activeTaskGrant?.id == grantID { activeTaskGrant = nil }
        } catch {
            present(error)
        }
        await refreshTaskPermissions()
    }

    /// Ends the active task permission at once; no confirmation.
    public func stopTaskGrant() async {
        guard let api, let grant = activeTaskGrant else { return }
        do {
            let ended = try await api.revokeBrowserTaskGrant(grant.id)
            if activeTaskGrant?.id == grant.id, !ended.isActive {
                activeTaskGrant = nil
            }
            activeTaskGrants.removeAll { $0.id == grant.id }
        } catch VeetbotAPIClientError.taskGrantsUnavailable {
            activeTaskGrant = nil
        } catch {
            present(error)
        }
    }

    /// Applies one run-stream frame's task-permission meaning: a use counts
    /// locally (by its running number, so a replayed frame counts once); a
    /// created or ended permission is re-read.
    func applyTaskGrantFrame(_ frame: SSEFrame) async {
        guard let event = RunStateReducer.taskGrantEvent(from: frame) else { return }
        switch event {
        case .used(let grantID, let use):
            guard var grant = activeTaskGrant, grant.id == grantID else { return }
            grant.actionsUsed = min(grant.maxActions, max(grant.actionsUsed, use ?? grant.actionsUsed + 1))
            activeTaskGrant = grant
            syncTaskPermissions(sessionID: grant.sessionID, with: grant)
        case .created, .ended:
            await loadTaskGrant()
        }
    }

    /// Reads the open conversation's active task permission. A server with
    /// task permissions turned off answers as if there were none, quietly.
    private func loadTaskGrant() async {
        guard let api, let sessionID = selectedSessionID, selectedSessionUsesWebsiteProfile else {
            activeTaskGrant = nil
            return
        }
        do {
            let page = try await api.listBrowserTaskGrants(
                sessionID: sessionID, status: .active, limit: 1
            )
            guard selectedSessionID == sessionID else { return }
            activeTaskGrant = page.items.first { $0.isActive && $0.sessionID == sessionID }
            syncTaskPermissions(sessionID: sessionID, with: activeTaskGrant)
        } catch VeetbotAPIClientError.taskGrantsUnavailable {
            if selectedSessionID == sessionID {
                activeTaskGrant = nil
                syncTaskPermissions(sessionID: sessionID, with: nil)
            }
        } catch {
            // Best effort: the next reconcile or stream event tries again.
        }
    }

    /// Keeps Settings' list in step with what was just learned about one
    /// conversation, which holds at most one active permission: a Settings
    /// window left open on the Mac never re-reads it on appearing.
    private func syncTaskPermissions(sessionID: UUID, with grant: BrowserTaskGrantView?) {
        activeTaskGrants.removeAll { $0.sessionID == sessionID && $0.id != grant?.id }
        guard let grant, grant.isActive else { return }
        if let index = activeTaskGrants.firstIndex(where: { $0.id == grant.id }) {
            activeTaskGrants[index] = grant
        } else {
            activeTaskGrants.insert(grant, at: 0)
        }
    }

    /// Loads the active run's pending approvals and reconciles cards that left the list.
    /// A background caller passes `presentingFailure: false` and retries on its next read.
    public func refreshPendingApprovals(presentingFailure: Bool = true) async {
        guard let api, let sessionID = selectedSessionID else { return }
        let generation = connectionGeneration
        let runID = runState.activeRunID
        let knownPending = Set(runState.approvals.filter { $0.status.isPending }.map(\.id))
        do {
            var cursor: String?
            var seenCursors: Set<String> = []
            var stillPending: Set<UUID> = []
            repeat {
                let page = try await api.listPendingApprovals(
                    runID: runID,
                    sessionID: sessionID,
                    cursor: cursor
                )
                guard generation == connectionGeneration, sessionID == selectedSessionID,
                    runID == runState.activeRunID else { return }
                for approval in page.items {
                    stillPending.insert(approval.id)
                    loadedApprovalIDs.insert(approval.id)
                    runState.mergeApproval(approval)
                }
                cursor = try nextPageCursor(page.nextCursor, seen: &seenCursors)
            } while cursor != nil
            // A resolved card disappears from this list. Read its stored decision
            // so every device updates even if the resolution stream was missed.
            for approvalID in knownPending.subtracting(stillPending) {
                do {
                    let stored = try await api.getApproval(approvalID)
                    guard generation == connectionGeneration, sessionID == selectedSessionID,
                        runID == runState.activeRunID else { return }
                    runState.mergeApproval(stored)
                } catch {
                    // One card's failed read must not stop the others leaving.
                    guard generation == connectionGeneration, sessionID == selectedSessionID,
                        runID == runState.activeRunID else { return }
                    if presentingFailure { present(error) }
                }
            }
        } catch {
            guard generation == connectionGeneration, sessionID == selectedSessionID,
                runID == runState.activeRunID else { return }
            if presentingFailure { present(error) }
        }
    }

    public func loadArtifact(_ artifactID: UUID) async throws -> LoadedArtifact {
        guard let api else { throw HTTPTransportError.notConfigured }
        let metadata = try await api.getArtifact(artifactID)
        let cached = await artifactCache.value(for: artifactID)
        let response = try await api.getArtifactContent(artifactID, etag: cached?.etag)
        switch response {
        case .content(let data, let etag):
            let value = CachedArtifactContent(data: data, etag: etag)
            await artifactCache.insert(value, for: artifactID)
            return LoadedArtifact(metadata: metadata, data: data)
        case .notModified:
            if let cached { return LoadedArtifact(metadata: metadata, data: cached.data) }
            let retry = try await api.getArtifactContent(artifactID)
            guard case .content(let data, let etag) = retry else {
                throw HTTPTransportError.invalidResponse
            }
            await artifactCache.insert(
                CachedArtifactContent(data: data, etag: etag),
                for: artifactID
            )
            return LoadedArtifact(metadata: metadata, data: data)
        }
    }

    public func clearError() { errorMessage = nil }

    public func clearCachedArtifacts() async {
        await artifactCache.removeAll()
    }

    public func refreshBrowserProfiles() async {
        guard let api else { return }
        isManagingWebsiteAccess = true
        defer { isManagingWebsiteAccess = false }
        do {
            try await reloadBrowserProfiles(using: api)
            errorMessage = nil
        } catch {
            present(error)
            return
        }
        await reconcileOpenCeremonies(using: api)
    }

    /// A sign-in the owner finished without checking its status would stay
    /// unknown: for each profile that is not ready, read the status of its
    /// newest open, unexpired ceremony, which records a ready outcome (D16).
    /// Best effort and silent; there is no timer.
    private func reconcileOpenCeremonies(using api: VeetbotAPIClient) async {
        let generation = connectionGeneration
        let now = Date()
        var becameReady = false
        for profile in browserProfiles where profile.status != .ready && profile.status != .revoked {
            guard
                let ceremonies = try? await api.listBrowserAuthentications(profileID: profile.id),
                let open = ceremonies
                    .filter({ !$0.status.isTerminal && $0.expiresAt > now })
                    .max(by: { $0.expiresAt < $1.expiresAt }),
                let refreshed = try? await api.getBrowserAuthentication(open.id),
                generation == connectionGeneration
            else { continue }
            if browserAuthentication?.id == refreshed.id {
                browserAuthentication = refreshed
                if refreshed.status.isTerminal { websiteAuthenticationLaunchURL = nil }
            }
            becameReady = becameReady || refreshed.status == .ready
        }
        if becameReady, generation == connectionGeneration {
            try? await reloadBrowserProfiles(using: api)
        }
    }

    /// Only the start and its compensating cleanup hold the connection.
    /// A list refresh after publication never delays Forget.
    private func registerWebsiteStart() -> UUID {
        let id = UUID()
        websiteStarts.insert(id)
        return id
    }

    private func finishWebsiteStart(_ id: UUID) {
        guard websiteStarts.remove(id) != nil, websiteStarts.isEmpty else { return }
        websiteStartsDrained?.resume()
        websiteStartsDrained = nil
    }

    @discardableResult
    /// Creates a new website's login and begins its remote ceremony, returning the launch link.
    public func createWebsiteAccess(
        websiteURL: String,
        additionalOrigins: String = ""
    ) async -> URL? {
        guard !isChangingConnection, let api else { return nil }
        guard let target = Self.websiteLoginTarget(websiteURL) else {
            errorMessage = Self.invalidWebsiteURLMessage
            return nil
        }
        let normalizedLoginURL = target.loginURL
        let primaryOrigin = target.origin
        let extraOrigins = additionalOrigins
            .components(separatedBy: CharacterSet(charactersIn: ",\n\r"))
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        var normalizedOrigins = [primaryOrigin]
        for origin in extraOrigins where !normalizedOrigins.contains(origin) {
            normalizedOrigins.append(origin)
        }
        let generation = connectionGeneration
        isManagingWebsiteAccess = true
        defer { isManagingWebsiteAccess = false }
        var createdProfileID: UUID?
        let start = registerWebsiteStart()
        defer { finishWebsiteStart(start) }
        do {
            websiteConnectionSessionID = selectedSessionID
            let profile = try await api.createBrowserProfile(
                allowedOrigins: normalizedOrigins
            )
            // After a connection change this sends nothing more: the old client
            // would carry the new credential.
            guard generation == connectionGeneration else { return nil }
            createdProfileID = profile.id
            guard !isChangingConnection else {
                await discardLateWebsite(profile.id, ceremony: nil, using: api)
                return nil
            }
            let ceremony = try await api.beginBrowserAuthentication(
                profileID: profile.id,
                loginURL: normalizedLoginURL
            )
            guard generation == connectionGeneration else { return nil }
            guard !isChangingConnection else {
                await discardLateWebsite(profile.id, ceremony: ceremony, using: api)
                return nil
            }
            browserAuthentication = ceremony
            websiteAuthenticationLaunchURL = ceremony.launchURL
            browserProfiles.removeAll { $0.id == profile.id }
            browserProfiles.append(profile)
            errorMessage = nil
            finishWebsiteStart(start)
            do {
                try await reloadBrowserProfiles(using: api)
            } catch {
                if generation == connectionGeneration && !isChangingConnection { present(error) }
            }
            guard generation == connectionGeneration, !isChangingConnection,
                browserAuthentication?.id == ceremony.id else { return nil }
            return ceremony.launchURL
        } catch {
            guard generation == connectionGeneration else { return nil }
            let creationError = error
            if let createdProfileID {
                let cleanupError = await discardUnusedBrowserProfile(
                    using: api,
                    profileID: createdProfileID,
                    authenticationID: nil
                )
                guard generation == connectionGeneration else { return nil }
                browserProfiles.removeAll { $0.id == createdProfileID }
                if browserAuthentication?.profileID == createdProfileID {
                    clearWebsiteAuthenticationState()
                }
                if let cleanupError {
                    errorMessage =
                        "\(displayMessage(for: creationError)) The unused browser profile could not be fully removed: \(displayMessage(for: cleanupError))"
                } else {
                    present(creationError)
                }
            } else {
                present(creationError)
            }
            return nil
        }
    }

    private func discardLateWebsite(
        _ profileID: UUID, ceremony: BrowserAuthenticationView?, using api: VeetbotAPIClient
    ) async {
        let error = await discardUnusedBrowserProfile(
            using: api, profileID: profileID,
            authenticationID: ceremony?.status.isTerminal == false ? ceremony?.id : nil
        )
        if error != nil { removalRefused = true }
    }

    /// The handoff succeeded, so the client stops offering the one-time launch
    /// capability. The ceremony itself stays live until the runtime reports it.
    public func websiteAuthenticationLaunchOpened() {
        websiteAuthenticationLaunchURL = nil
    }

    /// The secure login page could not open: ends the ceremony, keeping a saved login.
    public func websiteAuthenticationLaunchFailed() async {
        await discardCurrentWebsiteAccess(
            successMessage: remoteSignInKeepsProfileID == nil
                ? "Veetbot couldn’t open the secure login page. The unused login was removed; try again."
                : "Veetbot couldn’t open the secure login page. Your saved login was kept; try again."
        )
    }

    public func cancelWebsiteAccessSetup() async {
        await discardCurrentWebsiteAccess(successMessage: nil)
    }

    public func refreshBrowserAuthentication() async {
        guard let api, let browserAuthentication else { return }
        let generation = connectionGeneration
        func current() -> Bool {
            generation == connectionGeneration && self.browserAuthentication?.id == browserAuthentication.id
        }
        isManagingWebsiteAccess = true
        defer { isManagingWebsiteAccess = false }
        do {
            let updated = try await api.getBrowserAuthentication(browserAuthentication.id)
            guard current() else { return }
            self.browserAuthentication = updated
            if updated.status.isTerminal {
                websiteAuthenticationLaunchURL = nil
            }
            try await reloadBrowserProfiles(using: api)
            guard current() else { return }
            errorMessage = nil
            if updated.status == .ready,
                browserProfiles.contains(where: {
                    $0.id == updated.profileID && $0.status == .ready
                })
            {
                selectedBrowserProfileID = updated.profileID
                await configurationStore.saveBrowserProfileID(updated.profileID)
                guard current() else { return }
                await connectWebsiteToConversation(updated.profileID, sessionID: websiteConnectionSessionID)
            }
        } catch {
            guard current() else { return }
            present(error)
        }
    }

    // MARK: - Device sign-in (ADR-0128)

    /// Opens the sign-in window for a new website; same URL rules as the
    /// remote path. The window first loads the address as typed.
    @discardableResult
    public func beginDeviceSignIn(websiteURL: String) -> DeviceSignInRequest? {
        guard deviceSignInConnectionChanges == 0, api != nil else { return nil }
        websiteConnectionSessionID = selectedSessionID
        guard let target = Self.websiteLoginTarget(websiteURL),
            let startURL = URL(string: target.loginURL)
        else {
            errorMessage = Self.invalidWebsiteURLMessage
            return nil
        }
        let request = DeviceSignInRequest(
            startURL: startURL,
            allowedOrigins: [target.origin],
            profileID: nil,
            adoptableOrigin: DeviceSignInNavigationPolicy.adoptableOrigin(for: target.origin)
        )
        openDeviceSignIn(request)
        return request
    }

    /// Opens the sign-in window to sign in again to an existing, unrevoked
    /// profile, at the root of its first origin.
    @discardableResult
    public func beginDeviceSignIn(
        profile: BrowserProfileView, startOrigin: String? = nil, from surface: DeviceSignInSurface = .websiteAccess
    ) -> DeviceSignInRequest? {
        // A start origin the profile does not allow falls back to its first.
        guard deviceSignInConnectionChanges == 0, api != nil, profile.status != .revoked,
            let origin = startOrigin.flatMap({ profile.allowedOrigins.contains($0) ? $0 : nil })
                ?? profile.allowedOrigins.first,
            let startURL = URL(string: origin + "/")
        else { return nil }
        websiteConnectionSessionID = selectedSessionID
        let request = DeviceSignInRequest(
            startURL: startURL,
            allowedOrigins: profile.allowedOrigins,
            profileID: profile.id,
            adoptableOrigin: nil
        )
        openDeviceSignIn(request, from: surface)
        return request
    }

    /// Signs a saved login in again the way its latest sign-in began (ADR-0297): a
    /// site such as Chase refuses the device window, so a login saved through the
    /// remote browser goes back there. Returns whether a sign-in opened.
    @discardableResult
    public func beginSignIn(
        profile: BrowserProfileView, startOrigin: String? = nil, from surface: DeviceSignInSurface = .websiteAccess
    ) async -> Bool {
        guard profile.lastSignInMode == .remote else {
            return beginDeviceSignIn(profile: profile, startOrigin: startOrigin, from: surface) != nil
        }
        guard api != nil, profile.status != .revoked,
            let origin = startOrigin.flatMap({ profile.allowedOrigins.contains($0) ? $0 : nil })
                ?? profile.allowedOrigins.first
        else { return false }
        websiteConnectionSessionID = selectedSessionID
        return await beginRemoteSignIn(profileID: profile.id, loginURL: origin + "/", from: surface) != nil
    }

    private func rememberDeviceSignIn(for profileID: UUID) {
        browserProfiles = browserProfiles.map { profile in
            guard profile.id == profileID else { return profile }
            return BrowserProfileView(
                id: profile.id,
                allowedOrigins: profile.allowedOrigins,
                status: profile.status,
                generation: profile.generation,
                createdAt: profile.createdAt,
                updatedAt: profile.updatedAt,
                lastUsedAt: profile.lastUsedAt,
                lastSignInMode: .device
            )
        }
    }

    /// The owner tapped I'm signed in: create the profile if it is new, begin
    /// a device ceremony, hand the session over once per ceremony and learn the outcome
    /// (0128-design §5.2). The launch URL and its capability exist only in
    /// this function's locals.
    public func completeDeviceSignIn(
        _ request: DeviceSignInRequest,
        handoff: DeviceSessionHandoff,
        adoptedOrigin: String?,
        addedOrigins: [String] = []
    ) async -> DeviceSignInResult {
        /// The remote browser is the alternative when this device cannot start
        /// or carry the sign-in (B5, ADR-0288).
        func failure(_ message: String, canRetry: Bool = true) -> DeviceSignInResult {
            let remoteMayHelp =
                message == DeviceSignInMessage.couldNotStart
                || message == DeviceSignInMessage.tooMuchData
            return .failed(
                DeviceSignInFailure(
                    message: message,
                    canRetry: canRetry,
                    offersRemoteBrowser: remoteMayHelp
                )
            )
        }
        guard deviceSignInConnectionChanges == 0, let api else {
            return failure(DeviceSignInMessage.couldNotStart)
        }
        let generation = connectionGeneration
        let origins = request.profileID == nil
            ? (adoptedOrigin.map { [$0] } ?? request.allowedOrigins) + addedOrigins
            : request.allowedOrigins
        let body: Data
        do {
            body = try WebsiteSessionScope(allowedOrigins: origins).encode(handoff)
        } catch WebsiteSessionScopeError.tooLarge {
            return failure(DeviceSignInMessage.tooMuchData, canRetry: false)
        } catch {
            return failure(DeviceSignInMessage.couldNotStart)
        }
        guard let confirmed = URL(string: handoff.confirmedURL),
            let confirmedOrigin = WebsiteSessionScope.origin(of: confirmed)
        else { return failure(DeviceSignInMessage.couldNotStart) }
        // An attempt belongs to the window on screen.
        guard deviceSignInRequest?.id == request.id else {
            return failure(DeviceSignInMessage.couldNotStart)
        }

        isManagingWebsiteAccess = true
        confirmingDeviceSignInID = request.id
        defer {
            isManagingWebsiteAccess = false
            if confirmingDeviceSignInID == request.id {
                confirmingDeviceSignInID = nil
                deviceSignInAttempt = 0
            }
        }

        // The window can close, or the connection change, during any await
        // below, so each step after one checks first.
        func superseded() -> Bool {
            Task.isCancelled || deviceSignInConnectionChanges > 0
                || deviceSignInRequest?.id != request.id || generation != connectionGeneration
        }
        // What a superseded attempt undoes: the profile a new website's window
        // created, and a ceremony that may still be open.
        var createdProfileID: UUID?
        var openCeremonyID: UUID?
        let stopped = failure(DeviceSignInMessage.couldNotFinish, canRetry: false)
        /// A superseded attempt ends here and selects nothing. If its window
        /// closed, it ends its ceremony and then removes the profile the window
        /// created, as closing the window would have (§5.2). After a connection
        /// change it sends nothing: the old client would carry the new
        /// credential.
        func settle(_ result: DeviceSignInResult) async -> DeviceSignInResult {
            guard superseded() else { return result }
            guard closedDuringDeviceSignInID == request.id || Task.isCancelled,
                deviceSignInConnectionChanges == 0, generation == connectionGeneration
            else {
                return stopped
            }
            // An unstructured task does not inherit the cancelled caller's flag.
            // Keep ownership until deletion succeeds, so closing can retry it.
            let cleanupID = UUID()
            let cleanup = Task { @MainActor in
                guard generation == connectionGeneration else { return }
                if closedDuringDeviceSignInID == request.id {
                    closedDuringDeviceSignInID = nil
                }
                if let openCeremonyID {
                    _ = try? await api.cancelBrowserAuthentication(openCeremonyID)
                }
                guard generation == connectionGeneration else { return }
                if let createdProfileID,
                    await discardDeviceSignInProfile(createdProfileID, using: api),
                    generation == connectionGeneration,
                    deviceSignInCreatedProfile?.profileID == createdProfileID
                {
                    deviceSignInCreatedProfile = nil
                }
            }
            deviceSignInCleanupTasks[cleanupID] = cleanup
            await cleanup.value
            deviceSignInCleanupTasks.removeValue(forKey: cleanupID)
            return stopped
        }

        let profileID: UUID
        if let existing = request.profileID {
            profileID = existing
        } else if let created = deviceSignInCreatedProfile, created.requestID == request.id,
            created.origins == origins
        {
            profileID = created.profileID
            createdProfileID = profileID
        } else {
            // The owner allowed another address after an earlier attempt. A
            // profile's origins never change, so its unused one gives way.
            if let unused = deviceSignInCreatedProfile, unused.requestID == request.id {
                guard await discardDeviceSignInProfile(unused.profileID, using: api) else {
                    return await settle(failure(DeviceSignInMessage.couldNotFinish))
                }
                guard !superseded() else { return await settle(stopped) }
                if deviceSignInCreatedProfile?.profileID == unused.profileID {
                    deviceSignInCreatedProfile = nil
                }
            }
            let profile: BrowserProfileView
            do {
                profile = try await api.createBrowserProfile(allowedOrigins: origins)
            } catch {
                return await settle(failure(DeviceSignInMessage.couldNotStart))
            }
            createdProfileID = profile.id
            if generation == connectionGeneration {
                deviceSignInCreatedProfile = (request.id, profile.id, origins)
            }
            guard !superseded() else { return await settle(stopped) }
            profileID = profile.id
        }

        var attempt = 1
        while true {
            guard !superseded() else { return await settle(stopped) }
            deviceSignInAttempt = attempt
            // D19: the begin names the root of the confirmed page's origin, which
            // is allowed by construction and keeps the page's path and query off
            // the API.
            let ceremony: BrowserAuthenticationView
            switch await beginCeremony(
                using: api, profileID: profileID, loginURL: confirmedOrigin + "/", mode: .device,
                recover: attempt == 1, while: { !superseded() }
            ) {
            case .success(let begun):
                ceremony = begun
                openCeremonyID = begun.id
                // Beginning recorded this on the server; a failure below reloads nothing (ADR-0297).
                rememberDeviceSignIn(for: profileID)
            case .failure(let error):
                return await settle(failure(error.message))
            }
            guard !superseded() else { return await settle(stopped) }
            guard let target = DeviceSignInHandoffTarget(launchURL: ceremony.launchURL) else {
                _ = try? await api.cancelBrowserAuthentication(ceremony.id)
                openCeremonyID = nil
                return await settle(failure(DeviceSignInMessage.couldNotStart))
            }

            let outcome = await deviceHandoffClient.send(body, to: target)
            // A sealed session made the ceremony ready: there is nothing to end.
            if outcome == .sealed { openCeremonyID = nil }
            guard !superseded() else { return await settle(stopped) }
            let status: BrowserAuthenticationStatus?
            switch outcome {
            case .sealed, .transportFailed:
                status = await deviceCeremonyStatus(
                    using: api, id: ceremony.id, polling: true, while: { !superseded() }
                )
            case .capabilityRejected:
                status = await deviceCeremonyStatus(
                    using: api, id: ceremony.id, polling: false, while: { !superseded() }
                )
            case .tooLarge:
                _ = try? await api.cancelBrowserAuthentication(ceremony.id)
                openCeremonyID = nil
                return await settle(failure(DeviceSignInMessage.tooMuchData, canRetry: false))
            case .verificationUnavailable:
                // Only a definite failed handoff plus authoritative closure permits
                // a fresh ceremony. A lost answer never permits resending a session.
                let closed = try? await api.cancelBrowserAuthentication(ceremony.id)
                let confirmedClosed = closed?.id == ceremony.id
                    && closed?.profileID == profileID && closed?.status == .cancelled
                if confirmedClosed { openCeremonyID = nil }
                guard !superseded() else { return await settle(stopped) }
                guard confirmedClosed, attempt < 3 else {
                    return await settle(failure(DeviceSignInMessage.couldNotCheck))
                }
                do {
                    try await Task.sleep(nanoseconds: UInt64(attempt) * 500_000_000)
                } catch {
                    return await settle(stopped)
                }
                guard !superseded() else { return await settle(stopped) }
                attempt += 1
                continue
            case .rejected(let code) where code == "internal_error" || code.hasPrefix("http_5"):
                status = await deviceCeremonyStatus(
                    using: api, id: ceremony.id, polling: false, while: { !superseded() }
                )
            case .rejected(let code):
                _ = try? await api.cancelBrowserAuthentication(ceremony.id)
                openCeremonyID = nil
                if code == "tool.browser.profile_unavailable" {
                    if !superseded() { try? await reloadBrowserProfiles(using: api) }
                    return await settle(failure(DeviceSignInMessage.profileUnavailable, canRetry: false))
                }
                return await settle(failure(Self.deviceSignInMessage(for: code)))
            }
            if status?.isTerminal ?? false { openCeremonyID = nil }
            guard !superseded() else { return await settle(stopped) }

            guard status == .ready else {
                if !(status?.isTerminal ?? false) {
                    _ = try? await api.cancelBrowserAuthentication(ceremony.id)
                    openCeremonyID = nil
                }
                return await settle(failure(DeviceSignInMessage.couldNotConfirm))
            }
            break
        }
        // The profile is signed in: a remote ceremony still remembered for it
        // is superseded, and Start over must not remove the ready profile.
        if browserAuthentication?.profileID == profileID {
            clearWebsiteAuthenticationState()
        }
        if deviceSignInCreatedProfile?.profileID == profileID {
            deviceSignInCreatedProfile = nil
        }
        try? await reloadBrowserProfiles(using: api)
        guard !superseded() else { return await settle(stopped) }
        errorMessage = nil
        if browserProfiles.contains(where: { $0.id == profileID && $0.status == .ready }) {
            selectedBrowserProfileID = profileID
            await configurationStore.saveBrowserProfileID(profileID)
            await connectWebsiteToConversation(profileID, sessionID: websiteConnectionSessionID)
        }
        return .signedIn(profileID: profileID)
    }

    /// The window closed after a successful sign-in. A window that is no
    /// longer the current one changes nothing.
    public func finishDeviceSignIn(_ request: DeviceSignInRequest) {
        guard deviceSignInRequest?.id == request.id else { return }
        deviceSignInRequest = nil
        deviceSignInCreatedProfile = nil
    }

    /// The window closed without a sign-in: a profile it created and that never
    /// became ready is removed. While I'm signed in is being handled, that
    /// attempt stops at its next step and does the removal itself, after it
    /// ends its ceremony.
    public func abandonDeviceSignIn() async {
        if let request = deviceSignInRequest, confirmingDeviceSignInID == request.id {
            deviceSignInRequest = nil
            closedDuringDeviceSignInID = request.id
            return
        }
        let created = deviceSignInCreatedProfile?.profileID
        deviceSignInRequest = nil
        guard let api, let created else { return }
        let generation = connectionGeneration
        isManagingWebsiteAccess = true
        defer { isManagingWebsiteAccess = false }
        if await discardDeviceSignInProfile(created, using: api),
            generation == connectionGeneration,
            deviceSignInCreatedProfile?.profileID == created
        { deviceSignInCreatedProfile = nil }
    }

    /// Removes a profile a device sign-in window created and no longer needs.
    @discardableResult
    private func discardDeviceSignInProfile(_ profileID: UUID, using api: VeetbotAPIClient) async -> Bool {
        let generation = connectionGeneration
        let cleanupError = await discardUnusedBrowserProfile(
            using: api, profileID: profileID, authenticationID: nil
        )
        guard generation == connectionGeneration else { return false }
        browserProfiles.removeAll { $0.id == profileID }
        try? await reloadBrowserProfiles(using: api)
        if let cleanupError {
            errorMessage =
                "The unused website login could not be fully removed: \(displayMessage(for: cleanupError)). Refresh Website Access and use the trash button to try again."
        }
        return cleanupError == nil
    }

    /// The owner chose the remote browser from the sign-in window: the device
    /// attempt is abandoned and the remote path begins, on the saved login if
    /// the window has one (ADR-0288).
    @discardableResult
    public func switchDeviceSignInToRemoteBrowser(_ request: DeviceSignInRequest) async -> URL? {
        guard !isChangingConnection, deviceSignInRequest?.id == request.id else { return nil }
        let generation = connectionGeneration
        let surface = deviceSignInSurface
        await abandonDeviceSignIn()
        guard generation == connectionGeneration, !isChangingConnection else { return nil }
        guard let profileID = request.profileID else {
            return await createWebsiteAccess(websiteURL: request.startURL.absoluteString)
        }
        return await beginRemoteSignIn(
            profileID: profileID, loginURL: request.startURL.absoluteString, from: surface
        )
    }

    /// Signs a saved login in again through the remote browser. Only Website
    /// Access shows the launch link, so a chat's sign-in opens it.
    private func beginRemoteSignIn(
        profileID: UUID, loginURL: String, from surface: DeviceSignInSurface
    ) async -> URL? {
        guard !isChangingConnection, let api else { return nil }
        let generation = connectionGeneration
        let start = registerWebsiteStart()
        defer { finishWebsiteStart(start) }
        isManagingWebsiteAccess = true
        defer { isManagingWebsiteAccess = false }
        switch await beginCeremony(
            using: api, profileID: profileID, loginURL: loginURL, mode: .remote,
            while: { generation == connectionGeneration && !isChangingConnection }
        ) {
        case .success(let ceremony):
            // After a connection change this sends nothing more: the old client
            // would carry the new credential.
            guard generation == connectionGeneration else { return nil }
            guard !isChangingConnection else {
                if !ceremony.status.isTerminal {
                    do {
                        _ = try await api.cancelBrowserAuthentication(ceremony.id)
                    } catch {
                        removalRefused = true
                    }
                }
                return nil
            }
            browserAuthentication = ceremony
            websiteAuthenticationLaunchURL = ceremony.launchURL
            remoteSignInKeepsProfileID = profileID
            errorMessage = nil
            finishWebsiteStart(start)
            try? await reloadBrowserProfiles(using: api)
            guard generation == connectionGeneration, !isChangingConnection,
                browserAuthentication?.id == ceremony.id else { return nil }
            if surface == .chat { isWebsiteAccessPresented = true }
            return ceremony.launchURL
        case .failure(let error):
            guard generation == connectionGeneration, !isChangingConnection else { return nil }
            errorMessage = error.message == DeviceSignInMessage.couldNotStart
                ? DeviceSignInMessage.couldNotStartRemote : error.message
            return nil
        }
    }

    /// The app became active or Website Access appeared: re-read an open remote
    /// ceremony, whose outcome the owner may have finished elsewhere (D16).
    public func refreshOpenRemoteAuthentication() async {
        guard let browserAuthentication, !browserAuthentication.status.isTerminal else { return }
        await refreshBrowserAuthentication()
    }

    /// The sign-in a surface presents: only one it started.
    public func deviceSignInRequest(for surface: DeviceSignInSurface) -> DeviceSignInRequest? {
        deviceSignInSurface == surface ? deviceSignInRequest : nil
    }

    /// Opens a sign-in window on the surface that started it.
    private func openDeviceSignIn(_ request: DeviceSignInRequest, from surface: DeviceSignInSurface = .websiteAccess) {
        deviceSignInCreatedProfile = nil
        deviceSignInSurface = surface
        deviceSignInRequest = request
        errorMessage = nil
    }

    /// Begin, recovering once from a lost answer or an open ceremony by
    /// cancelling the newest open one (D20, 0128-design §2.5 item 9).
    /// `isCurrent` is checked before each request after the first: a closed
    /// window or a changed connection stops the recovery.
    private func beginCeremony(
        using api: VeetbotAPIClient,
        profileID: UUID,
        loginURL: String,
        mode: BrowserAuthenticationMode,
        recover: Bool = true,
        while isCurrent: () -> Bool
    ) async -> Result<BrowserAuthenticationView, DeviceSignInError> {
        func begin() async throws -> BrowserAuthenticationView {
            try await api.beginBrowserAuthentication(
                profileID: profileID, loginURL: loginURL, mode: mode
            )
        }
        let conflict: Bool
        do {
            return .success(try await begin())
        } catch HTTPTransportError.connection {
            conflict = false
        } catch {
            guard apiError(from: error)?.statusCode == 409 else {
                return .failure(DeviceSignInError(DeviceSignInMessage.couldNotStart))
            }
            conflict = true
        }
        // A retry must not displace a different sign-in that acquired this profile.
        guard recover else {
            return .failure(DeviceSignInError(
                conflict ? DeviceSignInMessage.websiteInUse : DeviceSignInMessage.couldNotStart
            ))
        }
        guard isCurrent() else { return .failure(DeviceSignInError(DeviceSignInMessage.couldNotStart)) }
        let ceremonies: [BrowserAuthenticationView]
        do {
            ceremonies = try await api.listBrowserAuthentications(profileID: profileID)
        } catch {
            return .failure(DeviceSignInError(DeviceSignInMessage.couldNotStart))
        }
        let now = Date()
        let open = ceremonies
            .filter {
                ($0.status == .authenticationRequired || $0.status == .needsUser) && $0.expiresAt > now
            }
            .max { $0.expiresAt < $1.expiresAt }
        guard isCurrent() else { return .failure(DeviceSignInError(DeviceSignInMessage.couldNotStart)) }
        if let open {
            do {
                _ = try await api.cancelBrowserAuthentication(open.id)
            } catch {
                return .failure(DeviceSignInError(DeviceSignInMessage.couldNotStart))
            }
            // A remote ceremony it cancelled is over: its link and Start over
            // no longer apply.
            if browserAuthentication?.id == open.id {
                clearWebsiteAuthenticationState()
            }
        } else if conflict {
            return .failure(DeviceSignInError(DeviceSignInMessage.websiteInUse))
        }
        guard isCurrent() else { return .failure(DeviceSignInError(DeviceSignInMessage.couldNotStart)) }
        do {
            return .success(try await begin())
        } catch {
            return .failure(DeviceSignInError(DeviceSignInMessage.couldNotStart))
        }
    }

    /// The ceremony's status after a handoff whose answer is missing or says
    /// nothing final: polled every interval up to the limit, or read once.
    /// Nil when it never answered. Reading stops once `isCurrent` is false.
    private func deviceCeremonyStatus(
        using api: VeetbotAPIClient,
        id: UUID,
        polling: Bool,
        while isCurrent: () -> Bool
    ) async -> BrowserAuthenticationStatus? {
        let deadline = Date().addingTimeInterval(deviceSignInTiming.pollLimit)
        var last: BrowserAuthenticationStatus?
        while isCurrent() {
            if let view = try? await api.getBrowserAuthentication(id) {
                last = view.status
                if view.status.isTerminal { return view.status }
            }
            guard polling, Date() < deadline, !Task.isCancelled, isCurrent() else { return last }
            try? await Task.sleep(nanoseconds: UInt64(deviceSignInTiming.pollInterval * 1_000_000_000))
        }
        return last
    }

    private static func deviceSignInMessage(for code: String) -> String {
        switch code {
        case "session_empty": return DeviceSignInMessage.sessionEmpty
        case "session_signed_out": return DeviceSignInMessage.sessionSignedOut
        case "session_unconfirmed": return DeviceSignInMessage.sessionUnconfirmed
        case "tool.browser.provider_unavailable": return DeviceSignInMessage.couldNotCheck
        default: return DeviceSignInMessage.couldNotFinish
        }
    }

    static let invalidWebsiteURLMessage =
        "Enter a valid HTTPS website URL without a username or password."

    /// The login URL and primary origin a typed website names: HTTPS is
    /// added when omitted; credentials and ports other than 443 are refused.
    static func websiteLoginTarget(_ websiteURL: String) -> (loginURL: String, origin: String)? {
        let input = websiteURL.trimmingCharacters(in: .whitespacesAndNewlines)
        let hasScheme = input.range(of: "^[A-Za-z][A-Za-z0-9+.-]*://", options: .regularExpression) != nil
        let candidate = hasScheme ? input : "https://" + input
        guard
            var components = URLComponents(string: candidate),
            components.scheme?.lowercased() == "https",
            let host = components.host, !host.isEmpty,
            components.user == nil, components.password == nil,
            components.port == nil || components.port == 443
        else { return nil }
        components.scheme = "https"
        components.host = host.lowercased()
        components.port = nil
        guard let loginURL = components.url?.absoluteString else { return nil }
        components.path = ""
        components.query = nil
        components.fragment = nil
        guard let origin = components.url?.absoluteString else { return nil }
        return (loginURL, origin)
    }

    /// ADR-0251: Connect and continue. A website that needs sign-in signs in
    /// first; the connection that follows carries the offer.
    public func acceptWebsiteOffer(_ website: WebsiteOffer.Website) async {
        guard let offer = websiteOffer, let sessionID = selectedSessionID,
            offer.websites.contains(website)
        else { return }
        pendingWebsiteOffer = (offer.offerID, website.profileID, sessionID)
        guard website.needsSignIn else {
            await connectWebsiteToConversation(website.profileID, sessionID: sessionID)
            return
        }
        if !browserProfiles.contains(where: { $0.id == website.profileID }), let api {
            try? await reloadBrowserProfiles(using: api)
        }
        guard let profile = browserProfiles.first(where: { $0.id == website.profileID }),
            await beginSignIn(profile: profile, from: .chat)
        else {
            pendingWebsiteOffer = nil
            return
        }
    }

    /// ADR-0251 decision 4: the card shows once the source run has ended, or
    /// while it waits for the owner's answer to a question (owner decision 3).
    public var showsWebsiteOffer: Bool {
        guard websiteOffer != nil else { return false }
        return !runState.isRunActive
            || (runState.runStatus == .waitingForUser && runState.clarifyingQuestion != nil)
    }

    /// Not now: this device stops showing the offer; the server's offer simply expires.
    public func dismissWebsiteOffer() {
        if let offer = websiteOffer { dismissedWebsiteOfferIDs.insert(offer.offerID) }
        websiteOffer = nil
    }

    /// ADR-0251 decision 6: Use in this chat connects only the open chat.
    public func connectWebsiteToSelectedChat(_ profileID: UUID) async {
        guard browserProfiles.contains(where: { $0.id == profileID && $0.status == .ready })
        else { return }
        // A plain connection never accepts an offer an abandoned sign-in left.
        pendingWebsiteOffer = nil
        await connectWebsiteToConversation(profileID, sessionID: selectedSessionID)
    }

    private static func websiteProfileID(_ session: SessionView) -> UUID? {
        guard case .string(let raw)? = session.metadata["browser_profile_id"] else { return nil }
        return UUID(uuidString: raw)
    }

    /// Reads the open chat's offer. The card is optional, so a failed read
    /// (an older server without the route, say) shows none.
    public func refreshWebsiteOffer() async {
        websiteOfferReadSequence += 1
        let read = websiteOfferReadSequence
        guard let api, let sessionID = selectedSessionID else {
            websiteOffer = nil
            return
        }
        // A read from a replaced selection, begun before an answer, or
        // overtaken by a newer read is stale; a late failure must not clear its card.
        let generation = websiteOfferGeneration
        let selection = selectionRequestID
        let offer = try? await api.websiteOffer(sessionID: sessionID)
        guard !Task.isCancelled, selectedSessionID == sessionID,
            selectionRequestID == selection, generation == websiteOfferGeneration,
            read == websiteOfferReadSequence
        else { return }
        websiteOffer = offer.flatMap { dismissedWebsiteOfferIDs.contains($0.offerID) ? nil : $0 }
    }

    /// The device default for new chats (ADR-0251 decision 6). It no longer
    /// connects the open chat; Use in this chat does that.
    public func selectBrowserProfile(_ profileID: UUID?) async {
        guard profileID == nil
            || browserProfiles.contains(where: { $0.id == profileID && $0.status == .ready })
        else { return }
        selectedBrowserProfileID = profileID
        await configurationStore.saveBrowserProfileID(profileID)
    }

    private func connectWebsiteToConversation(_ profileID: UUID, sessionID: UUID?) async {
        defer { if websiteConnectionSessionID == sessionID { websiteConnectionSessionID = nil } }
        guard let api, let sessionID else { return }
        // ADR-0251: the connection that accepts an offer continues its request.
        let offerID = pendingWebsiteOffer.flatMap {
            $0.profileID == profileID && $0.sessionID == sessionID ? $0.offerID : nil
        }
        pendingWebsiteOffer = nil
        do {
            let resumed = try await api.connectWebsite(
                sessionID: sessionID, profileID: profileID, offerID: offerID
            )
            guard selectedSessionID == sessionID else { return }
            connectedWebsiteProfileID = profileID
            // Any connection closes the chat's open offer on the server.
            websiteOffer = nil
            var runID = resumed
            if runID == nil {
                // A replay can omit the run already resumed by the first PUT.
                let refreshed = try? await api.getSession(sessionID)
                guard selectedSessionID == sessionID else { return }
                runID = refreshed?.activeRunID
            }
            if let runID {
                runState.begin(runID: runID, status: .queued)
                watch(runID: runID)
            }
        } catch {
            present(error)
        }
    }

    public func removeBrowserProfile(_ profileID: UUID) async {
        await beginBrowserProfileRemoval(profileID, generation: connectionGeneration)?.value
    }

    func acknowledgeRemovalRefusal() {
        removalRefused = false
    }

    /// Register the confirmed removal on the main actor before the button
    /// returns. A later settings save must see it in the cleanup list.
    @discardableResult
    func beginBrowserProfileRemoval(_ profileID: UUID, generation: UUID) -> Task<Void, Never>? {
        guard !isChangingConnection, generation == connectionGeneration, let api else {
            removalRefused = true
            errorMessage = "The connection is changing. Check the saved connection and try removing the login again."
            return nil
        }
        let id = UUID()
        let cleanup = Task {
            defer { deviceSignInCleanupTasks.removeValue(forKey: id) }
            await removeBrowserProfile(profileID, using: api, generation: generation)
        }
        deviceSignInCleanupTasks[id] = cleanup
        return cleanup
    }

    private func removeBrowserProfile(_ profileID: UUID, using api: VeetbotAPIClient, generation: UUID) async {
        guard generation == connectionGeneration else { return }
        isManagingWebsiteAccess = true
        defer { isManagingWebsiteAccess = false }
        do {
            if let authentication = browserAuthentication,
                authentication.profileID == profileID,
                !authentication.status.isTerminal
            {
                ceremoniesBeingCancelledByRemoval.insert(authentication.id)
                defer { ceremoniesBeingCancelledByRemoval.remove(authentication.id) }
                _ = try await api.cancelBrowserAuthentication(authentication.id)
                if browserAuthentication?.id == authentication.id {
                    clearWebsiteAuthenticationState()
                }
            }
            guard generation == connectionGeneration else { return }
            _ = try await api.revokeBrowserProfile(profileID)
            guard generation == connectionGeneration else { return }
            await kindleLogins.profileRevoked(profileID)
            guard generation == connectionGeneration else { return }
            try await api.deleteBrowserProfile(profileID)
            guard generation == connectionGeneration else { return }
            // Deletion is confirmed. Drop the row and supersede any older
            // list before yielding. A refresh must never hold up token deletion.
            browserProfiles.removeAll { $0.id == profileID }
            if api.transport === self.api?.transport {
                startBrowserProfileReload(using: api)
            }
            if selectedBrowserProfileID == profileID {
                selectedBrowserProfileID = nil
                await configurationStore.saveBrowserProfileID(nil)
            }
            if browserAuthentication?.profileID == profileID {
                clearWebsiteAuthenticationState()
            }
            errorMessage = nil
        } catch {
            removalRefused = true
            present(error)
        }
    }

    /// Ends the current remote ceremony. A new website's unused login goes with it;
    /// a saved login stays (ADR-0288).
    private func discardCurrentWebsiteAccess(successMessage: String?) async {
        guard let api, let authentication = browserAuthentication else {
            if let successMessage { errorMessage = successMessage }
            return
        }
        isManagingWebsiteAccess = true
        defer { isManagingWebsiteAccess = false }
        let profileID = authentication.profileID
        if remoteSignInKeepsProfileID == profileID {
            await endRemoteSignIn(authentication, using: api, message: successMessage)
            return
        }
        let cleanupError = await discardUnusedBrowserProfile(
            using: api,
            profileID: profileID,
            authenticationID: authentication.status.isTerminal ? nil : authentication.id
        )
        clearWebsiteAuthenticationState()
        browserProfiles.removeAll { $0.id == profileID }
        if selectedBrowserProfileID == profileID {
            selectedBrowserProfileID = nil
            await configurationStore.saveBrowserProfileID(nil)
        }
        do {
            try await reloadBrowserProfiles(using: api)
        } catch {
            if cleanupError == nil {
                present(error)
                return
            }
        }
        if let cleanupError {
            errorMessage =
                "The login setup could not be fully removed: \(displayMessage(for: cleanupError)). Refresh Website Access and use the trash button to try again."
        } else {
            errorMessage = successMessage
        }
    }

    /// Backs out of a saved login's remote ceremony: the ceremony ends and the
    /// login stays, because it is not this ceremony's to remove.
    private func endRemoteSignIn(
        _ authentication: BrowserAuthenticationView, using api: VeetbotAPIClient, message: String?
    ) async {
        var failed: Error?
        if !authentication.status.isTerminal {
            do {
                _ = try await api.cancelBrowserAuthentication(authentication.id)
            } catch {
                failed = error
            }
        }
        clearWebsiteAuthenticationState()
        try? await reloadBrowserProfiles(using: api)
        if let failed {
            present(failed)
        } else {
            errorMessage = message
        }
    }

    /// Surrenders an in-flight website-login ceremony before the connection it
    /// was begun under is replaced or deleted. The launch capability stays live
    /// until the ceremony is cancelled or expires, so the cancellation is sent
    /// through the transport and credential that began it, before either
    /// changes. It is best effort: the old credential may already be rejected,
    /// and a failure here must not block the connection change. The client
    /// forgets the ceremony either way, so nothing can offer the capability.
    private func abandonWebsiteAuthenticationCeremony(using api: VeetbotAPIClient?) async {
        let ceremony = browserAuthentication
        let createdByDeviceSignIn = deviceSignInCreatedProfile?.profileID
        clearWebsiteAuthenticationState()
        deviceSignInRequest = nil
        deviceSignInCreatedProfile = nil
        // An attempt still being handled sends nothing more; its profile is
        // removed here, under the credential that created it.
        closedDuringDeviceSignInID = nil
        guard let api else { return }
        // A confirmed removal may already have sent this cancellation.
        // It retains the transport and reports any failure in Settings.
        if let ceremony, !ceremony.status.isTerminal,
            !ceremoniesBeingCancelledByRemoval.contains(ceremony.id)
        {
            _ = try? await api.cancelBrowserAuthentication(ceremony.id)
        }
        if let createdByDeviceSignIn {
            _ = await discardUnusedBrowserProfile(
                using: api, profileID: createdByDeviceSignIn, authenticationID: nil
            )
        }
    }

    /// Forgets the in-flight ceremony and its one-time launch capability.
    private func clearWebsiteAuthenticationState() {
        browserAuthentication = nil
        websiteAuthenticationLaunchURL = nil
        remoteSignInKeepsProfileID = nil
    }

    private func discardUnusedBrowserProfile(
        using api: VeetbotAPIClient,
        profileID: UUID,
        authenticationID: UUID?
    ) async -> Error? {
        let generation = connectionGeneration
        var firstError: Error?
        if let authenticationID {
            do {
                _ = try await api.cancelBrowserAuthentication(authenticationID)
            } catch {
                firstError = error
            }
        }
        guard generation == connectionGeneration else { return CancellationError() }
        do {
            _ = try await api.revokeBrowserProfile(profileID)
        } catch {
            if firstError == nil { firstError = error }
        }
        guard generation == connectionGeneration else { return CancellationError() }
        do {
            try await api.deleteBrowserProfile(profileID)
            return nil
        } catch {
            if firstError == nil { firstError = error }
        }
        return firstError
    }

    private func startBrowserProfileReload(using api: VeetbotAPIClient) {
        let generation = connectionGeneration
        let reloadID = UUID()
        let task = Task {
            guard generation == connectionGeneration, browserProfileReload?.id == reloadID else { return }
            try await loadBrowserProfiles(using: api, generation: generation, reloadID: reloadID)
        }
        browserProfileReload = (reloadID, task)
    }

    private func reloadBrowserProfiles(using api: VeetbotAPIClient) async throws {
        guard api.transport === self.api?.transport else { throw CancellationError() }
        let generation = connectionGeneration
        startBrowserProfileReload(using: api)
        // Sign-in callers must decide readiness from the newest published
        // list. Join a superseding load even when the earlier request failed.
        while let current = browserProfileReload {
            let result = await current.task.result
            guard generation == connectionGeneration else { throw CancellationError() }
            if browserProfileReload?.id == current.id {
                try Task.checkCancellation()
                return try result.get()
            }
        }
    }

    private func loadBrowserProfiles(using api: VeetbotAPIClient, generation: UUID, reloadID: UUID) async throws {
        var profiles: [BrowserProfileView] = []
        var cursor: String?
        var seen: Set<String> = []
        repeat {
            let page = try await api.listBrowserProfiles(cursor: cursor)
            // Only this connection's most recent refresh can apply the page.
            guard generation == connectionGeneration, browserProfileReload?.id == reloadID else { return }
            profiles.append(contentsOf: page.items)
            cursor = try nextPageCursor(page.nextCursor, seen: &seen)
        } while cursor != nil
        // Only the latest reload may detach a store. Cleanup can suspend
        // while a newer reload publishes a more recent profile list.
        guard generation == connectionGeneration, browserProfileReload?.id == reloadID else { return }
        await kindleLogins.reconcile(profiles)
        guard generation == connectionGeneration, browserProfileReload?.id == reloadID else { return }
        browserProfiles = profiles
        if let selectedBrowserProfileID,
            !profiles.contains(where: {
                $0.id == selectedBrowserProfileID && $0.status == .ready
            })
        {
            self.selectedBrowserProfileID = nil
            await configurationStore.saveBrowserProfileID(nil)
        }
    }

    private func bootstrap() async {
        defer { isBootstrapping = false }
        do {
            history = try await historyStore.list()
        } catch {
            present(error)
        }
        let generation = connectionGeneration
        do {
            if let configuration = await configurationStore.load(),
                let token = try await tokenStore.readToken(for: configuration)?
                    .trimmingCharacters(in: .whitespacesAndNewlines),
                !token.isEmpty,
                !isChangingConnection, generation == connectionGeneration
            {
                isChangingConnection = true
                defer { isChangingConnection = false }
                selectedBrowserProfileID = await configurationStore.loadBrowserProfileID()
                try await install(configuration, bearerToken: token)
                if selectedBrowserProfileID != nil, let api {
                    do {
                        try await reloadBrowserProfiles(using: api)
                    } catch {
                        selectedBrowserProfileID = nil
                        browserProfiles = []
                        clearWebsiteAuthenticationState()
                        await configurationStore.saveBrowserProfileID(nil)
                        await clearInstalledConnection()
                        throw error
                    }
                }
            }
        } catch {
            present(error)
        }
    }

    private func install(_ configuration: ConnectionConfiguration, bearerToken: String) async throws {
        dismissCallResult()
        isReconfiguring = true
        defer { isReconfiguring = false }
        connectionGeneration = UUID()
        websiteStarts.removeAll()
        unreadScheduledRunIDs = []
        sessionsAwaitingApproval = []
        let installedGeneration = connectionGeneration
        let retainedSessionID = selectedSessionID
        selectionRequestID = nil
        watchTasks.cancel()
        await api?.transport.retire()
        observedTerminalNotificationRunID = nil
        loadedNotificationSessionID = nil
        activeTaskGrants = []
        taskScopePolicy = nil
        taskScopeError = nil
        isSavingTaskScopes = false
        await artifactCache.removeAll()
        pendingSubmission = nil
        pendingFollowUpSubmission = nil
        // Another server may take follow-ups; a refusal turns this off again.
        acceptsFollowUps = true
        clearAttachments()
        let transport = HTTPTransport(
            configuration: configuration,
            bearerToken: bearerToken,
            session: urlSession
        )
        guard installedGeneration == connectionGeneration else { throw CancellationError() }
        await kindleLogins.bind(server: configuration.baseURL, token: bearerToken)
        guard installedGeneration == connectionGeneration else { throw CancellationError() }
        #if os(macOS)
        folderAccount = WritableFolder.accountKey(server: configuration.baseURL, token: bearerToken)
        sharedFolders = folderAccount.map { WritableFolder.all(for: $0) } ?? []
        #endif
        api = VeetbotAPIClient(transport: transport)
        eventStream = ReconnectingEventStream(reader: SSEReader(transport: transport))
        baseURL = configuration.baseURL
        do {
            try await reconcileHistory()
        } catch {
            await clearInstalledConnection()
            throw error
        }
        isConfigured = true
        if let pendingNotificationPayload {
            self.pendingNotificationPayload = nil
            await openNotification(pendingNotificationPayload)
        } else if connectionGeneration == installedGeneration,
            selectionRequestID == nil,
            let retainedSessionID, selectedSessionID == retainedSessionID,
            let entry = history.first(where: { $0.sessionID == retainedSessionID }) {
            await selectSession(entry)
        }
    }

    private func clearInstalledConnection() async {
        // Retiring the transport stops later requests, not a stream already open.
        watchTasks.cancel()
        await api?.transport.retire()
        unreadScheduledRunIDs = []
        sessionsAwaitingApproval = []
        dismissCallResult()
        resetFolderState()
        activeTaskGrants = []
        taskScopePolicy = nil
        taskScopeError = nil
        isSavingTaskScopes = false
        api = nil
        eventStream = nil
        baseURL = nil
        isConfigured = false
    }

    /// One run's events from the start, ending at its terminal event, for a
    /// replay that is not this conversation's: the Mac Email panel shows the
    /// calls that produced a draft (ADR-0237). Without a connection it is empty.
    public func runFrames(_ runID: UUID) -> AsyncThrowingStream<SSEFrame, Error> {
        guard let eventStream else { return AsyncThrowingStream { $0.finish() } }
        return eventStream.frames(runID: runID)
    }

    /// Streams live state or reconstructs terminal history offscreen before publishing it once.
    private func watch(runID: UUID, touchHistoryOnCompletion: Bool = true, historical: Bool = false) {
        guard let eventStream else { return }
        watchTasks.cancel()
        let replay = historical ? RunStateReducer() : nil
        replay?.replace(with: runState)
        let selectionID = selectionRequestID
        watchTasks.task = Task { [weak self] in
            var frames = 0
            var fetchedApprovalIDs = Set<UUID>()
            // ADR-0251: only a run whose admission matched a saved website
            // carries this frame, so ordinary chats never ask for an offer.
            var offerAnnounced = false
            defer {
                if let self {
                    ConversationDiagnostics.logger.notice(
                        "replay run=\(runID.uuidString, privacy: .public) frames=\(frames) cancelled=\(Task.isCancelled) rows=\(self.runState.activityTimeline.count) selected=\(self.selectedSessionID?.uuidString ?? "none", privacy: .public)"
                    )
                }
            }
            do {
                for try await frame in eventStream.frames(runID: runID) {
                    guard let self, !Task.isCancelled, self.selectionRequestID == selectionID else { return }
                    frames += 1
                    if frame.event == "session.browser.offered" { offerAnnounced = true }
                    if let replay {
                        replay.reduce(frame)
                        // Bind approval details while their original call is
                        // current, but keep every historical state off-screen.
                        if let api = self.api {
                            for approvalID in replay.needsApprovalIDs {
                                guard fetchedApprovalIDs.insert(approvalID).inserted else { continue }
                                let approval = try await api.getApproval(approvalID)
                                guard !Task.isCancelled, self.selectionRequestID == selectionID else { return }
                                replay.mergeApproval(approval)
                            }
                        }
                        continue
                    }
                    self.runState.reduce(frame)
                    if frame.event == "user.message.created",
                        frame.data["pending_input_ids"] != nil {
                        // The next run took what it carried; the rest of what the
                        // ended run left was dropped.
                        self.returnToComposer(self.runState.dropOrphanedFollowUps())
                    }
                    // A question keeps this stream open until the owner answers.
                    // Load the offer now so accepting it can be that answer.
                    if offerAnnounced, frame.event == "run.waiting_for_user",
                        self.runState.clarifyingQuestion != nil {
                        // Read beside the stream: a retried read must not hold later frames.
                        Task { await self.refreshWebsiteOffer() }
                    }
                    if ["run.completed", "run.failed", "run.cancelled"].contains(frame.event),
                        self.runState.activeRunID == runID {
                        self.observedTerminalNotificationRunID = runID
                    }
                    if ["run.completed", "run.failed", "run.cancelled", "run.resumed", "approval.resolved", "run.waiting_for_user", "run.waiting_for_approval"].contains(frame.event) {
                        Task { await self.synchronizeNotifications() }
                    }
                    await self.applyTaskGrantFrame(frame)
                    if frame.event == "approval.requested"
                        || frame.event == "run.waiting_for_approval"
                        || frame.event == "approval.resolved"
                    {
                        await self.loadApprovalsRequiredByReducer()
                        await self.refreshPendingApprovals()
                    }
                }
                guard let self, !Task.isCancelled, self.selectionRequestID == selectionID else { return }
                if let replay {
                    self.runState.replace(with: replay)
                    if self.selectedSessionUsesWebsiteProfile { await self.loadTaskGrant() }
                    await self.synchronizeNotifications()
                }
                if touchHistoryOnCompletion {
                    await self.refreshHistoryAfterRun(runID)
                    self.scheduleTitleRefresh()
                }
                if offerAnnounced { await self.refreshWebsiteOffer() }
                if replay == nil { await self.settleUnreadFollowUps(after: runID) }
            } catch is CancellationError {
                return
            } catch {
                guard let self, !Task.isCancelled, self.selectionRequestID == selectionID else { return }
                self.present(error)
            }
        }
    }

    private func loadApprovalsRequiredByReducer() async {
        guard let api else { return }
        for approvalID in runState.needsApprovalIDs where !loadedApprovalIDs.contains(approvalID) {
            do {
                let approval = try await api.getApproval(approvalID)
                loadedApprovalIDs.insert(approvalID)
                runState.mergeApproval(approval)
            } catch {
                present(error)
            }
        }
    }

    /// The server titles a conversation a few seconds after its reply ends
    /// (ADR-0155); one more read of the list shows that title without waiting
    /// for the next 30-second poll.
    private func scheduleTitleRefresh() {
        let generation = connectionGeneration
        let delay = titleRefreshDelay
        titleRefreshTask?.cancel()
        titleRefreshTask = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(max(0, delay) * 1_000_000_000))
            guard let self, !Task.isCancelled, self.isConfigured,
                self.connectionGeneration == generation
            else { return }
            await self.synchronizeHistory()
        }
    }

    private func refreshHistoryAfterRun(_ runID: UUID) async {
        do {
            try await updateSelectedHistory(lastRunID: runID)
        } catch {
            present(error)
        }
    }

    /// Remove an internal session from local Chat history without deleting its server record.
    private func hideOperationalSession(_ sessionID: UUID) async throws {
        try await historyStore.delete(sessionID: sessionID)
        history = try await historyStore.list()
        if selectedSessionID == sessionID { resetSelectedSession() }
    }

    /// Persist ordinary history entries and remove operational sessions from the local index.
    private func store(
        session: SessionView,
        lastRunID: UUID?,
        suggestedTitle: String? = nil,
        touchedNow: Bool = false
    ) async throws {
        guard !session.isOperational else {
            try await hideOperationalSession(session.id)
            return
        }
        let existing = history.first { $0.sessionID == session.id }
        let entry = Self.mergedHistoryEntry(
            session: session,
            existing: existing,
            lastRunID: lastRunID,
            suggestedTitle: suggestedTitle,
            touchedAt: touchedNow ? Date() : nil
        )
        try await historyStore.upsert(entry)
        history = try await historyStore.list()
    }

    static func mergedHistoryEntry(
        session: SessionView,
        existing: SessionHistoryEntry?,
        lastRunID: UUID?,
        suggestedTitle: String?,
        touchedAt: Date?
    ) -> SessionHistoryEntry {
        let title =
            session.title
            ?? existing?.title
            ?? suggestedTitle.map(Self.title(from:))
            ?? "New conversation"
        return SessionHistoryEntry(
            sessionID: session.id,
            title: title,
            agentID: session.agentID,
            createdAt: session.createdAt,
            updatedAt: touchedAt ?? existing?.updatedAt ?? session.updatedAt,
            lastRunID: lastRunID ?? session.lastRunID ?? existing?.lastRunID,
            // The server index is the authority: its value wins, nil included.
            folderID: session.folderID,
            scheduleID: session.scheduleID
        )
    }

    private func touchSelectedHistory(lastRunID: UUID) async throws {
        try await updateSelectedHistory(lastRunID: lastRunID)
    }

    private func updateSelectedHistory(lastRunID: UUID) async throws {
        guard let selectedSessionID,
            var entry = history.first(where: { $0.sessionID == selectedSessionID })
        else { return }
        entry.updatedAt = Date()
        entry.lastRunID = lastRunID
        try await historyStore.upsert(entry)
        history = try await historyStore.list()
    }

    private static func title(from text: String) -> String {
        let collapsed = text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        return String(collapsed.prefix(64))
    }

    private func apiError(from error: Error) -> APIError? {
        switch error {
        case HTTPTransportError.api(let value),
            HTTPTransportError.reauthenticationRequired(let value),
            HTTPTransportError.authorizationDenied(let value):
            return value
        default:
            return nil
        }
    }

    private func present(_ error: Error) {
        guard !(error is CancellationError) else { return }
        if case HTTPTransportError.reauthenticationRequired = error {
            requiresReauthentication = true
        }
        errorMessage = (error as? LocalizedError)?.errorDescription ?? error.localizedDescription
    }

    private func displayMessage(for error: Error) -> String {
        (error as? LocalizedError)?.errorDescription ?? error.localizedDescription
    }
}

/// A device sign-in failure message, carried through begin recovery.
private struct DeviceSignInError: Error {
    let message: String

    init(_ message: String) { self.message = message }
}

/// Main-actor callers own all task reads and writes; `deinit` may only cancel off-actor.
private final class WatchTaskBox: @unchecked Sendable {
    var task: Task<Void, Never>?

    func cancel() {
        task?.cancel()
        task = nil
    }

    deinit { task?.cancel() }
}

/// Notice-level lines that persist in the unified log, so a conversation that
/// opens blank can be diagnosed afterwards with
/// `log show --last 1h --predicate 'subsystem == "com.veetbot.apple" AND category == "conversation"'`.
/// They carry identifiers and counts only, never conversation content.
enum ConversationDiagnostics {
    static let logger = Logger(subsystem: "com.veetbot.apple", category: "conversation")
}
