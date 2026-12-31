import SwiftUI

enum ConnectionSettingsSection: String, CaseIterable, Identifiable {
    case connection
    case models
    case websiteAccess
    case mcpServers
    case integrationKeys
    case notifications
    case appearance
    case smsIntegration
    case folderAccess
    case dataAndPrivacy

    var id: String { rawValue }

    var title: String { Self.titles[self] ?? rawValue }
    var systemImage: String { Self.systemImages[self] ?? "gearshape" }

    // Dictionaries rather than switches: the layout tests slice this file
    // at each group's `case` in the page switch below.
    private static let titles: [ConnectionSettingsSection: String] = [
        .connection: "Connection", .models: "Models", .websiteAccess: "Website access",
        .integrationKeys: "Integration keys", .mcpServers: "MCP servers", .notifications: "Notifications", .appearance: "Appearance",
        .folderAccess: "Folder access", .smsIntegration: "SMS integration", .dataAndPrivacy: "Data & privacy",
    ]

    private static let systemImages: [ConnectionSettingsSection: String] = [
        .connection: "key", .models: "wand.and.stars", .websiteAccess: "globe",
        .integrationKeys: "key.fill", .mcpServers: "puzzlepiece.extension", .notifications: "bell", .appearance: "paintpalette",
        .folderAccess: "folder", .smsIntegration: "message", .dataAndPrivacy: "lock.shield",
    ]

    /// The sections this platform offers. Sending a text rides the phone's own
    /// compose sheet, so the SMS integration exists only where that sheet does.
    static var visibleCases: [ConnectionSettingsSection] {
        #if os(iOS)
        return allCases.filter { $0 != .folderAccess }
        #else
        return allCases.filter { $0 != .smsIntegration }
        #endif
    }
}

struct ClientBuildIdentity: Equatable {
    let version: String
    let build: String

    init(infoDictionary: [String: Any]?) {
        version = infoDictionary?["CFBundleShortVersionString"] as? String ?? "Development"
        build = infoDictionary?["CFBundleVersion"] as? String ?? "local"
    }

    static var current: ClientBuildIdentity {
        ClientBuildIdentity(infoDictionary: Bundle.main.infoDictionary)
    }

    var displayName: String { "Version \(version) (\(build))" }
}

public struct ConnectionSettingsView: View {
    @ObservedObject var model: ChatViewModel
    let embedded: Bool
    /// Opened from a chat's Website Access button: a row can connect that chat.
    let forChat: Bool
    private let closeAction: (() -> Void)?
    @Environment(\.dismiss) private var dismiss
    @Environment(\.openURL) private var openURL
    @Environment(\.scenePhase) private var scenePhase
    @EnvironmentObject private var appearance: AppearancePreferences
    #if os(iOS)
    @EnvironmentObject private var smsIntegration: SmsIntegrationPreferences
    #endif
    @State private var baseURL = ""
    @State private var token = ""
    @State private var isSaving = false
    @StateObject private var mcpSettings: MCPServerSettingsViewModel
    @State private var addingWebsite = false
    @State private var pendingSignIn: BrowserAuthenticationMode?
    @State private var websiteDetails: UUID?
    @State private var removingWebsite: (id: UUID, generation: UUID)?
    @State private var confirmingForget = false
    @State private var websiteURL = ""
    @State private var websiteURLError: String?
    @State private var taskScopeURL = ""
    @State private var confirmingTaskScope = false
    @State private var selectedSection: ConnectionSettingsSection = .connection
    @State private var showsToken = false
    @State private var confirmingClearCache = false
    @StateObject private var notificationSettings: NotificationSettingsViewModel
    private let onConnecting: (() -> Void)?

    public init(
        model: ChatViewModel,
        embedded: Bool,
        forChat: Bool = false,
        onClose: (() -> Void)? = nil,
        onConnecting: (() -> Void)? = nil
    ) {
        self.model = model
        self.embedded = embedded
        self.forChat = forChat
        closeAction = onClose
        self.onConnecting = onConnecting
        _mcpSettings = StateObject(wrappedValue: MCPServerSettingsViewModel(
            // Rows and their actions only ever use the installed connection's client.
            makeAPIClient: { [weak model] in model?.settledAPIClient }
        ))
        _notificationSettings = StateObject(wrappedValue: NotificationSettingsViewModel(
            makeAPIClient: { [weak model] in model?.currentAPIClient },
            installationID: { try? await KeychainInstallationIdentityStore().readOrCreateInstallationID() }
        ))
    }

    public var body: some View {
        content
        .safeAreaInset(edge: .top) {
            if model.removalRefused {
                HStack {
                    Text("Login removal wasn’t confirmed. Check Website Access on the original connection and retry if needed.")
                        .veetType(.meta).fixedSize(horizontal: false, vertical: true)
                    Spacer()
                    Button("Dismiss") { model.acknowledgeRemovalRefusal() }
                        .buttonStyle(QuietCapsuleButtonStyle())
                }
                .padding(12)
                .background(AppTheme.amberText.opacity(0.08))
                .accessibilityIdentifier("website-access.removal-refused")
            }
        }
        .background(AppTheme.paper)
        .tint(AppTheme.tealFill)
        .toastHost()
        #if os(macOS)
        .frame(
            minWidth: SettingsWindowConfiguration.minimumSize.width,
            minHeight: SettingsWindowConfiguration.minimumSize.height
        )
        #endif
        .onAppear {
            if baseURL.isEmpty { baseURL = model.baseURL?.absoluteString ?? "" }
            if model.isConfigured {
                Task {
                    await model.refreshBrowserProfiles()
                    await model.refreshOpenRemoteAuthentication()
                    await model.refreshTaskPermissions()
                    await model.refreshTaskScopes()
                }
            }
        }
        // A remote sign-in finished in the web browser is read back when the
        // app returns, without polling (ADR-0128 D16).
        .onChange(of: scenePhase) { _, phase in
            if phase == .active {
                Task {
                    await model.refreshOpenRemoteAuthentication()
                    await model.refreshTaskScopes()
                    await model.refreshTaskPermissions()
                }
            }
        }
        // Runs again once a reconfiguration finishes installing its client.
        .task(id: SettledConnection(generation: model.connectionGeneration, settled: !model.isReconfiguring)) {
            mcpSettings.connectionChanged(to: model.connectionGeneration)
            if model.isConfigured && !embedded && !model.isReconfiguring { await mcpSettings.load() }
        }
        .deviceSignInPresentation(model: model)
    }

    /// First run is Connect's first step alone. Once connected, each group
    /// is a page of its own: picked from a sidebar on the Mac and iPad, and
    /// pushed from a list of groups on the iPhone.
    @ViewBuilder
    private var content: some View {
        if embedded {
            VStack(spacing: 0) {
                header
                ScrollView {
                    VStack(alignment: .leading, spacing: 18) { sectionView(.connection) }
                        .frame(maxWidth: 560, alignment: .leading)
                        .padding(24)
                        .frame(maxWidth: .infinity, alignment: .topLeading)
                }
            }
        } else if usesGroupSidebar {
            HStack(spacing: 0) {
                groupSidebar
                Rectangle().fill(AppTheme.hairline).frame(width: 1).accessibilityHidden(true)
                VStack(spacing: 0) {
                    groupPage(selectedSection)
                        .id(selectedSection)
                    HairlineDivider()
                    actionBar
                }
            }
        } else {
            NavigationStack {
                groupList
                    .navigationDestination(for: ConnectionSettingsSection.self) { section in
                        groupPage(section)
                            .background(AppTheme.paper)
                            #if os(iOS)
                            .navigationBarTitleDisplayMode(.inline)
                            .toolbar {
                                ToolbarItem(placement: .topBarTrailing) { Button("Close") { close() } }
                            }
                            #endif
                    }
            }
        }
    }

    /// The Mac and the iPad pick a group from a sidebar; the iPhone pushes it.
    private var usesGroupSidebar: Bool {
        #if os(macOS)
        return true
        #else
        return UIDevice.current.userInterfaceIdiom == .pad
        #endif
    }

    private var websiteAccessNeedsAttention: Int {
        model.browserProfiles.filter { SettingsReadiness($0.status) == .attention }.count
    }

    private func attentionCount(for section: ConnectionSettingsSection) -> Int {
        if section == .websiteAccess { return websiteAccessNeedsAttention }
        if section == .mcpServers { return mcpSettings.servers.filter { SettingsReadiness($0.status) == .attention }.count }
        if section == .connection && model.requiresReauthentication { return 1 }
        return 0
    }

    private var groupSidebar: some View {
        ViewThatFits(in: .vertical) {
            sidebarGroups.fixedSize(horizontal: false, vertical: true)
            ScrollView { sidebarGroups }
        }
        .frame(width: VeetType.Platform.current == .mac ? 260 : 300)
        .frame(maxHeight: .infinity, alignment: .top)
        .background(AppTheme.paperDeep)
    }

    private var sidebarGroups: some View {
        VStack(alignment: .leading, spacing: 2) {
            VStack(alignment: .leading, spacing: 2) {
                Text("Settings").veetType(.title)
                Text("This \(deviceName) and your Veetbot server.")
                    .veetType(.meta)
                    .foregroundColor(AppTheme.inkSoft)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .padding(.horizontal, 8)
            .padding(.bottom, 12)
            Text("Groups")
                .veetType(.meta, weight: .semibold)
                .foregroundColor(AppTheme.inkSoft)
                .padding(.horizontal, 8)
                .padding(.bottom, 4)
                .accessibilityAddTraits(.isHeader)
            ForEach(ConnectionSettingsSection.visibleCases) { section in
                Button { selectedSection = section } label: {
                    HStack(spacing: 10) {
                        Image(systemName: section.systemImage)
                            .frame(width: 18)
                            .foregroundColor(AppTheme.inkSoft)
                            .accessibilityHidden(true)
                        Text(section.title).foregroundColor(AppTheme.ink)
                        Spacer(minLength: 6)
                        let count = attentionCount(for: section)
                        SettingsCountBadge(count: count)
                            .accessibilityLabel("Needs attention, \(count)")
                    }
                    .veetType(.ui)
                    .padding(.horizontal, 8)
                    .frame(minHeight: A2Metrics.rowHeight)
                    .background(
                        RoundedRectangle(cornerRadius: 7, style: .continuous)
                            .fill(selectedSection == section ? AppTheme.selected : Color.clear)
                    )
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityAddTraits(selectedSection == section ? .isSelected : [])
                .accessibilityIdentifier("settings.group.\(section.rawValue)")
            }
        }
        .padding(VeetSpace.s3)
        .frame(maxWidth: .infinity, alignment: .topLeading)
    }

    private var groupList: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                header
                VStack(spacing: 0) {
                    ForEach(Array(ConnectionSettingsSection.visibleCases.enumerated()), id: \.element) { index, section in
                        if index > 0 { HairlineDivider() }
                        NavigationLink(value: section) {
                            HStack(spacing: 12) {
                                Image(systemName: section.systemImage)
                                    .frame(width: 22)
                                    .foregroundColor(AppTheme.inkSoft)
                                    .accessibilityHidden(true)
                                Text(section.title).foregroundColor(AppTheme.ink)
                                Spacer(minLength: 8)
                                let count = attentionCount(for: section)
                                if count > 0 {
                                    SettingsCountBadge(count: count)
                                        .accessibilityLabel("Needs attention, \(count)")
                                } else {
                                    Text(groupSummary(section))
                                        .veetType(.meta)
                                        .foregroundColor(AppTheme.inkSoft)
                                        .lineLimit(1)
                                }
                                Image(systemName: "chevron.right")
                                    .veetType(.meta, weight: .semibold)
                                    .foregroundColor(AppTheme.inkFaint)
                                    .accessibilityHidden(true)
                            }
                            .veetType(.ui)
                            .padding(.horizontal, VeetSpace.s3)
                            .frame(minHeight: A2Metrics.rowHeight + VeetSpace.s3)
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .accessibilityIdentifier("settings.group.\(section.rawValue)")
                    }
                }
                .a2Card()
                .padding(.horizontal, 16)
                Text("Models, website access and MCP servers are saved on the server and shared across your devices.")
                    .veetType(.meta)
                    .foregroundColor(AppTheme.inkSoft)
                    .padding(.horizontal, 20)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .padding(.bottom, 24)
        }
        .background(AppTheme.paper)
    }

    /// The short value the iPhone list shows beside a group.
    private func groupSummary(_ section: ConnectionSettingsSection) -> String {
        if section == .connection { return model.baseURL?.host ?? "" }
        if section == .websiteAccess {
            let count = model.browserProfiles.count
            return count == 0 ? "" : "\(count) \(count == 1 ? "site" : "sites")"
        }
        if section == .appearance { return appearance.theme.label }
        #if os(iOS)
        if section == .smsIntegration { return smsIntegration.integrationEnabled ? "On" : "Off" }
        #endif
        if section == .dataAndPrivacy { return ClientBuildIdentity.current.version }
        return ""
    }

    private func groupPage(_ section: ConnectionSettingsSection) -> some View {
        ScrollView {
            VStack(alignment: .leading, spacing: VeetSpace.s5) { sectionView(section) }
                .frame(maxWidth: 850, alignment: .leading)
                .padding(usesGroupSidebar ? VeetSpace.s5 : VeetSpace.s4)
                .frame(maxWidth: .infinity, alignment: .topLeading)
        }
        .background(AppTheme.paper)
        .accessibilityIdentifier("settings.detail")
    }

    private var taskApprovalWebsites: some View {
        DisclosureGroup("Task approval websites") {
            VStack(alignment: .leading, spacing: 10) {
                Text("Saved on the server and shared across your devices. These websites can offer Allow All Actions for this Task: up to 30 minutes and 200 actions. Sensitive actions still need separate approval.")
                    .veetType(.meta)
                    .foregroundColor(AppTheme.inkSoft)
                if let policy = model.taskScopePolicy {
                    if policy.scopes.isEmpty { Text("No websites added.").foregroundColor(AppTheme.inkSoft) }
                    ForEach(policy.scopes) { scope in
                        HStack {
                            Text(scope.id).veetMono().foregroundColor(AppTheme.ink).textSelection(.enabled)
                            Spacer()
                            Button("Remove", role: .destructive) {
                                Task { _ = await model.removeTaskScope(scope) }
                            }
                            .buttonStyle(QuietCapsuleButtonStyle(tint: AppTheme.red))
                            .disabled(model.isSavingTaskScopes)
                            .accessibilityIdentifier("task-scopes.remove.\(scope.id)")
                        }
                    }
                    Text("Removing a website ends its active task permissions.")
                        .veetType(.meta).foregroundColor(AppTheme.inkSoft)
                    TextField("Website address", text: $taskScopeURL, prompt: .a2Prompt("https://www.duolingo.com/lesson"))
                        .textFieldStyle(.plain)
                        .a2Field(radius: 12)
                        .accessibilityIdentifier("task-scopes.url")
                        #if os(iOS)
                        .textInputAutocapitalization(.never)
                        .keyboardType(.URL)
                        #endif
                    Button("Add website") { confirmingTaskScope = true }
                        .buttonStyle(SecondaryCapsuleButtonStyle())
                        .disabled(model.isSavingTaskScopes || policy.scopes.count >= 16 || TaskGrantEcho.website(taskScopeURL) == nil)
                        .accessibilityIdentifier("task-scopes.add")
                        .confirmationDialog("Allow task approval for this website?", isPresented: $confirmingTaskScope, titleVisibility: .visible) {
                            Button("Add website") {
                                if let scope = TaskGrantEcho.website(taskScopeURL) {
                                    Task { if await model.addTaskScope(scope) { taskScopeURL = "" } }
                                }
                            }
                        } message: {
                            Text("\(taskScopeURL) and paths below it can offer task permission. Each task still requires your approval.")
                        }
                }
                if let error = model.taskScopeError {
                    Text(error).foregroundColor(AppTheme.red).veetType(.meta)
                        .accessibilityIdentifier("task-scopes.error")
                }
                Button("Refresh websites") { Task { await model.refreshTaskScopes() } }
                    .buttonStyle(QuietCapsuleButtonStyle())
                    .disabled(model.isSavingTaskScopes)
                    .accessibilityIdentifier("task-scopes.refresh")
            }.padding(.top, 8)
        }
    }

    /// No second sign-in starts while a remote one is open (either mode).
    private var websiteAccessBlocked: Bool {
        model.isManagingWebsiteAccess
            || websiteURL.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            || WebsiteSignInGate.blocksNewSignIn(model.browserAuthentication)
    }

    /// The device this app runs on, as the Connect page names it.
    private var deviceName: String {
        #if os(macOS)
        return "Mac"
        #else
        return UIDevice.current.userInterfaceIdiom == .pad ? "iPad" : "iPhone"
        #endif
    }

    /// First run opens with the brand mark and the Connect page's title; the
    /// configured surface keeps a short "Settings" header.
    private var header: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 10) {
                VeetbotBrandMark(size: 22)
                Text("VEETBOT")
                    .veetType(.meta, weight: .semibold)
                    .tracking(0.8)
                    .foregroundColor(AppTheme.inkSoft)
                Spacer(minLength: 12)
                if !embedded {
                    Button("Close") { close() }
                        .buttonStyle(QuietCapsuleButtonStyle(tint: AppTheme.tealText))
                }
            }
            if embedded {
                Text("Connect this \(deviceName) to your Veetbot.")
                    .veetType(.display)
                    .fixedSize(horizontal: false, vertical: true)
                Text(
                    "Your assistant runs on a server you control. Enter its address and the access token it gave you. The token is kept in this \(deviceName)'s Keychain and sent only to that server, to sign you in."
                )
                .veetType(.ui)
                .foregroundColor(AppTheme.inkSoft)
                .fixedSize(horizontal: false, vertical: true)
            } else {
                Text("Settings")
                    .veetType(.display)
                Text("This \(deviceName) and your Veetbot server.")
                    .veetType(.meta)
                    .foregroundColor(AppTheme.inkSoft)
            }
        }
        .frame(maxWidth: embedded ? 560 : 680, alignment: .leading)
        .padding(.horizontal, 24)
        .padding(.vertical, 16)
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    @ViewBuilder
    private func sectionView(_ section: ConnectionSettingsSection) -> some View {
        switch section {
        case .connection:
            SettingsCard(
                title: "Connection",
                summary: "The server Veetbot uses and the credential for this device."
            ) {
                VStack(alignment: .leading, spacing: 16) {
                    if model.isConfigured {
                        SettingsGroupTitle(
                            title: model.requiresReauthentication ? "Needs attention" : "Connected",
                            icon: model.requiresReauthentication ? "exclamationmark.triangle" : "checkmark.circle",
                            tint: model.requiresReauthentication ? AppTheme.amberText : AppTheme.tealText
                        )
                        connectionStatusRows
                        SettingsGroupTitle(title: "Connection details", icon: "globe")
                    }
                    A2Group {
                        VStack(alignment: .leading, spacing: VeetSpace.s4) {
                            SettingsField(
                                title: "Server address",
                                help:
                                    "HTTPS is required. Queries, fragments, and embedded credentials are not allowed."
                            ) {
                                TextField("Server address", text: $baseURL, prompt: .a2Prompt("https://agent.example.com"))
                                    .textFieldStyle(.plain)
                                    .veetMono()
                                    .a2Field(radius: 12)
                                    #if os(iOS)
                                    .textContentType(.URL)
                                    .textInputAutocapitalization(.never)
                                    .keyboardType(.URL)
                                    #endif
                            }

                            SettingsField(
                                title: "Bearer token",
                                help: model.isConfigured
                                    ? "Leave blank to keep the saved token for this address. A new address needs its own token."
                                    : "Stored only in Keychain on this device."
                            ) {
                                HStack(spacing: 6) {
                                    Group {
                                        if showsToken {
                                            TextField("Static bearer token", text: $token, prompt: .a2Prompt("Static bearer token"))
                                                .veetMono()
                                                .autocorrectionDisabled()
                                                #if os(iOS)
                                                .textInputAutocapitalization(.never)
                                                #endif
                                        } else {
                                            SecureField("Static bearer token", text: $token, prompt: .a2Prompt("Static bearer token"))
                                        }
                                    }
                                    .textContentType(.password)
                                    .textFieldStyle(.plain)
                                    Button { showsToken.toggle() } label: {
                                        Image(systemName: showsToken ? "eye.slash" : "eye")
                                    }
                                    .buttonStyle(QuietIconButtonStyle())
                                    .accessibilityLabel(showsToken ? "Hide token" : "Show token")
                                    .accessibilityIdentifier("settings.token.visibility")
                                }
                                .a2Field(radius: 12)
                            }

                            if model.requiresReauthentication {
                                Label(
                                    "The server rejected the saved credential. Enter a valid token.",
                                    systemImage: "exclamationmark.triangle.fill"
                                )
                                .veetType(.ui, weight: .medium)
                                .foregroundColor(AppTheme.red)
                                .padding(12)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .background(AppTheme.red.opacity(0.08))
                                .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
                            }

                            HStack {
                                Spacer()
                                connectionAction
                            }
                        }
                        .padding(VeetSpace.s4)
                    }
                }
            }

        case .models:
            ModelSettingsCard(isConfigured: model.isConfigured)

        case .websiteAccess:
            KindleCleanupStatus(logins: model.kindleLogins)
            if model.isConfigured {
                SettingsPageHeader(
                    title: "Website access",
                    summary: "\(model.browserProfiles.count) saved · Veetbot reuses your sessions without storing passwords.",
                    actionTitle: "Add website",
                    actionIdentifier: "website-access.add",
                    disabled: model.isManagingWebsiteAccess
                        || WebsiteSignInGate.blocksNewSignIn(model.browserAuthentication)
                ) { addingWebsite = true }
                .sheet(isPresented: $addingWebsite, onDismiss: continueWebsiteSignIn) {
                    SettingsSheet(title: "Add website") {
                        SettingsField(
                            title: "Website URL",
                            help:
                                "Enter the home or login page. HTTPS is added if omitted. Sign in here in a private window or use Veetbot’s isolated browser."
                        ) {
                            TextField("Website URL", text: $websiteURL, prompt: .a2Prompt("example.com or https://example.com/login"))
                                .textFieldStyle(.plain)
                                .a2Field(radius: 12)
                                .accessibilityIdentifier("website-access.url")
                                #if os(iOS)
                                .textContentType(.URL)
                                .textInputAutocapitalization(.never)
                                .keyboardType(.URL)
                                #endif
                                .onChange(of: websiteURL) { websiteURLError = nil }
                        }
                        if let websiteURLError {
                            Text(websiteURLError)
                                .veetType(.meta)
                                .foregroundColor(AppTheme.red)
                                .fixedSize(horizontal: false, vertical: true)
                                .accessibilityIdentifier("website-access.url-error")
                        }
                        Text(
                            "Veetbot reuses your saved browser session. Sign in again when the website requires it. Veetbot does not save your password for automatic login."
                        )
                        .veetType(.meta)
                        .foregroundColor(AppTheme.inkSoft)
                        .fixedSize(horizontal: false, vertical: true)
                        Button {
                            chooseSignIn(.device)
                        } label: {
                            Label("Sign in on this device", systemImage: "person.badge.key.fill")
                        }
                        .primaryCapsule()
                        .disabled(websiteAccessBlocked)
                        .accessibilityIdentifier("website-access.sign-in-on-device")
                        Button {
                            chooseSignIn(.remote)
                        } label: {
                            Label("Use Veetbot's remote browser", systemImage: "globe")
                        }
                        .buttonStyle(SecondaryCapsuleButtonStyle())
                        .disabled(websiteAccessBlocked)
                        .accessibilityIdentifier("website-access.remote-browser")
                    }
                }
                .onChange(of: model.connectionGeneration) {
                    pendingSignIn = nil
                    addingWebsite = false
                }
                websiteHandoff
                ForEach(SettingsReadiness.allCases, id: \.self) { state in
                    let count = model.browserProfiles.filter { SettingsReadiness($0.status) == state }.count
                    if count > 0 {
                        VStack(alignment: .leading, spacing: VeetSpace.s2) {
                            SettingsGroupTitle(title: state.title, icon: state.icon, count: count, tint: state.tint)
                            VStack(spacing: 0) {
                                ForEach(model.browserProfiles) { profile in
                                    if SettingsReadiness(profile.status) == state {
                                        websiteProfileRow(profile)
                                    }
                                }
                            }
                            .a2Card(border: state == SettingsReadiness.attention ? AppTheme.amberLine : AppTheme.hairline)
                        }
                    }
                }
                if model.browserProfiles.isEmpty {
                    Text("No website logins have been added yet.").veetType(.ui).foregroundStyle(AppTheme.inkSoft)
                }
                SettingsGroup(title: "Task approvals", icon: "checkmark.shield") {
                    taskApprovalWebsites.settingsInset()
                    if !model.activeTaskGrants.isEmpty {
                        HStack(spacing: 10) {
                            Image(systemName: "checkmark.shield.fill")
                                .foregroundColor(AppTheme.tealText)
                            Text("Task permissions")
                                .veetType(.ui, weight: .semibold)
                                .foregroundColor(AppTheme.ink)
                            Spacer(minLength: 8)
                            Menu {
                                ForEach(model.activeTaskGrants) { grant in
                                    Button(role: .destructive) {
                                        Task { await model.stopTaskGrant(grant.id) }
                                    } label: {
                                        Text("Stop: \(grant.bannerText(now: Date()))")
                                    }
                                }
                            } label: {
                                Text("\(model.activeTaskGrants.count) active")
                            }
                            .fixedSize()
                        }
                        .padding(12)
                        .background(
                            RoundedRectangle(cornerRadius: 12, style: .continuous).fill(AppTheme.paperDeep)
                        )
                        .accessibilityIdentifier("website-access.task-permissions")
                    }
                }
                .confirmationDialog("Remove saved login?", isPresented: Binding(
                    get: { removingWebsite != nil }, set: { if !$0 { removingWebsite = nil } }
                )) {
                    if let profile = removingWebsite {
                        Button("Remove", role: .destructive) {
                            model.beginBrowserProfileRemoval(profile.id, generation: profile.generation)
                        }
                        .disabled(model.isChangingConnection)
                    }
                } message: {
                    Text("Veetbot will lose access to the saved session for this website.")
                }
            } else {
                Text("Connect this app to Veetbot before adding a website login.")
            }

        case .smsIntegration:
            smsIntegrationSection

        case .folderAccess:
            #if os(macOS)
            SettingsCard(title: "Folder access",
                         summary: "Read lets Veetbot list folders and send file contents to your chat. Write adds creating and replacing files. Admin adds folder creation, moves and permanent deletion of files or empty folders with approval.") {
                SettingsGroup(title: "Shared folders", icon: "folder", count: model.sharedFolders.count) {
                    ForEach(model.sharedFolders, id: \.capability) { grant in
                        SettingsRow(icon: "folder", title: grant.path, detail: "Folder ID \(grant.capability.suffix(8))") {
                            Menu(grant.access?.rawValue ?? "Write only") {
                                ForEach(FolderAccess.allCases, id: \.self) { level in
                                    Button(level.rawValue) {
                                        model.updateFolders { _ in try grant.change(to: level) }
                                    }
                                    .disabled(grant.access == level)
                                }
                                Divider()
                                Button("Remove access", role: .destructive) {
                                    model.updateFolders { _ in try WritableFolder.remove(grant) }
                                }
                            }
                            .fixedSize()
                        }
                        HairlineDivider()
                    }
                    SettingsRow(icon: "folder.badge.plus", title: "Share a folder",
                                detail: "Each selection includes all subfolders. A parent folder can still grant access after you remove a subfolder. Limit of eight folders.") {
                        Button("Choose folder…") {
                            let panel = NSOpenPanel()
                            panel.canChooseDirectories = true
                            panel.canChooseFiles = false
                            panel.allowsMultipleSelection = false
                            panel.prompt = "Allow read access"
                            panel.message = "Veetbot can read files in this folder and its subfolders. You can change access in Settings."
                            guard let window = NSApp.keyWindow else { return }
                            let connection = model.connectionGeneration
                            panel.beginSheetModal(for: window) { response in
                                guard response == .OK, let url = panel.url,
                                      model.connectionGeneration == connection else { return }
                                model.updateFolders { account in
                                    try WritableFolder.add(url, access: .read, account: account)
                                }
                            }
                        }
                        .primaryCapsule()
                        .disabled(!model.isConfigured || model.sharedFolders.count >= WritableFolder.limit)
                    }
                }
                if Set(model.folderCapabilities) != model.registeredFolderCapabilities {
                    SettingsGroup(title: "Needs attention", icon: "exclamationmark.triangle", tint: AppTheme.amberText) {
                        SettingsRow(icon: "clock", title: "Waiting for this Mac to register folder access with Veetbot.") {
                            Button("Retry device registration") { model.requestDeviceCapabilityRegistration() }
                                .buttonStyle(SecondaryCapsuleButtonStyle())
                        }
                    }
                }
                SettingsGroup(title: "Using shared folders", icon: "desktopcomputer") {
                    SettingsRow(icon: "laptopcomputer", title: "Keep Veetbot open",
                                detail: model.isConfigured ? "Keep this Mac connected to work with shared folders." : "Connect this Mac to Veetbot to choose a folder.") {}
                    HairlineDivider()
                    SettingsRow(icon: "bell", title: "Allow notifications",
                                detail: "Notifications alert this Mac to folder requests.") {}
                }
            }
            #else
            EmptyView()
            #endif

        case .mcpServers:
            if model.isConfigured {
                MCPServerSettingsSection()
                    .environmentObject(mcpSettings)
            } else {
                Text("Connect this app to Veetbot before adding MCP servers.")
            }

        case .integrationKeys:
            if model.isConfigured {
                IntegrationKeysSettingsSection(api: model.currentAPIClient)
            } else {
                Text("Connect this app to Veetbot before managing integration keys.")
            }

        case .notifications:
            SettingsCard(
                title: "Notifications",
                summary: "Get notified when an approval, question or report is waiting."
            ) {
                if model.isConfigured {
                    NotificationDevicesSection(model: notificationSettings, chat: model)
                } else {
                    Text("Connect this app to Veetbot before managing notifications.")
                        .veetType(.ui)
                        .foregroundColor(AppTheme.inkSoft)
                }
            }

        case .appearance:
            SettingsCard(
                title: "Appearance",
                summary: "Saved on this device and applied at once."
            ) {
                SettingsGroup(title: "Theme", icon: "paintpalette") {
                    VStack(spacing: VeetSpace.s3) {
                        HStack(spacing: VeetSpace.s3) {
                            ForEach(AppThemePreference.allCases) { theme in
                                Button { appearance.theme = theme } label: {
                                    ThemeSample(theme: theme, selected: appearance.theme == theme)
                                }
                                .buttonStyle(.plain)
                                .accessibilityHidden(true)
                            }
                        }
                        Picker("Theme", selection: $appearance.theme) {
                            ForEach(AppThemePreference.allCases) { theme in
                                Text(theme.label).tag(theme)
                            }
                        }
                        .labelsHidden()
                        .pickerStyle(.segmented)
                        .accessibilityIdentifier("settings.appearance.theme")
                        Text("System follows this device's light or dark setting.")
                            .veetType(.meta).foregroundStyle(AppTheme.inkSoft)
                    }
                    .settingsInset()
                }
                SettingsGroup(title: "Conversation text", icon: "textformat") {
                    SettingsRow(icon: "textformat.size", title: "Text size") {
                        Picker("Text size", selection: $appearance.textSize) {
                            ForEach(AppTextSize.allCases) { size in Text(size.label).tag(size) }
                        }
                        .labelsHidden().pickerStyle(.menu)
                    }
                    HairlineDivider()
                    SettingsRow(icon: "textformat", title: "Typeface") {
                        Picker("Typeface", selection: $appearance.fontStyle) {
                            ForEach(AppFontStyle.allCases) { style in Text(style.label).tag(style) }
                        }
                        .labelsHidden().pickerStyle(.menu)
                    }
                }
                SettingsGroup(title: "Preview", icon: "message") {
                    VStack(alignment: .leading, spacing: VeetSpace.s2) {
                        Text("The quick brown fox meets a helpful bot.").transcriptBody()
                        Text("Panels keep the system face. Code stays monospaced.")
                            .veetType(.meta).foregroundStyle(AppTheme.inkSoft)
                        Text(VeetType.Platform.current == .mac
                            ? "Text size also scales both panels on this Mac."
                            : "System follows the device accessibility setting.")
                            .veetType(.meta).foregroundStyle(AppTheme.inkSoft)
                    }
                    .settingsInset()
                }
            }

        case .dataAndPrivacy:
            SettingsCard(
                title: "Data & privacy",
                summary: "A quick view of what this client keeps on the device."
            ) {
                SettingsGroup(title: "Stored on this device", icon: "internaldrive") {
                    SettingsRow(icon: "key", title: "Credential", detail: "Keychain protects the bearer token on this device.") {}
                    HairlineDivider()
                    SettingsRow(icon: "textformat.size", title: "Preferences",
                                detail: "Text size, typeface and the server address stay on this device.") {}
                    HairlineDivider()
                    SettingsRow(icon: "clock.arrow.circlepath", title: "Local history",
                                detail: "Cached chats sync with the server when Veetbot connects.") {}
                }
                if model.isConfigured {
                    SettingsGroup(title: "Manage data", icon: "checkmark.shield") {
                        clearCacheControl.settingsInset()
                        HairlineDivider()
                        Button { confirmingForget = true } label: {
                            Label("Forget saved connection", systemImage: "trash")
                        }
                        .buttonStyle(QuietCapsuleButtonStyle())
                        .settingsInset()
                        .disabled(isSaving || model.isChangingConnection)
                        .confirmationDialog("Forget saved connection?", isPresented: $confirmingForget) {
                            Button("Forget connection", role: .destructive) { forgetConnection() }
                        } message: {
                            Text("Remove the saved token from this device. The server address stays, and you’ll need a token to connect again.")
                        }
                    }
                }
                HStack {
                    Text("Client build")
                    Text(ClientBuildIdentity.current.displayName)
                }
                .veetType(.meta).foregroundStyle(AppTheme.inkSoft)
            }
        }
    }

    /// The owner's switch for the device SMS integration. Off by default, and
    /// off means the device never declares the capability, so the tool never
    /// registers (docs/plan/device-channel-and-sms.md).
    @ViewBuilder
    private var smsIntegrationSection: some View {
        #if os(iOS)
        SettingsCard(
            title: "SMS integration",
            summary: "Let Veetbot prepare texts you send from this \(deviceName)."
        ) {
            SettingsGroup(title: "Messages", icon: "message") {
                SettingsRow(icon: deviceName.lowercased(), title: "Send texts from this \(deviceName)",
                            detail: smsIntegration.integrationEnabled ? "On · Open a prepared draft in Messages." : "Off · Veetbot can’t prepare texts on this device.") {
                    Toggle(
                        "Send texts from this \(deviceName)",
                        isOn: $smsIntegration.integrationEnabled
                    )
                    .labelsHidden()
                    .accessibilityIdentifier("sms-integration.enabled")
                    .onChange(of: smsIntegration.integrationEnabled) {
                        model.requestDeviceCapabilityRegistration()
                    }
                }
            }
            SettingsGroup(title: "Your approval", icon: "checkmark.shield") {
                SettingsRow(icon: "person.crop.circle", title: "Review the recipient and message",
                            detail: "Check or edit the draft in Messages before sending it.") {}
                HairlineDivider()
                SettingsRow(icon: "paperplane", title: "You send every message",
                            detail: "Nothing is sent until you tap Send on your \(deviceName).") {}
            }
        }
        #else
        EmptyView()
        #endif
    }

    /// Where this device talks to, and when the token last worked.
    private var connectionStatusRows: some View {
        A2Group {
            SettingsRow(icon: "network", title: "Server", detail: model.baseURL?.absoluteString, tint: AppTheme.tealText) {
                if model.requiresReauthentication {
                    Label("The server rejected the token", systemImage: "exclamationmark.triangle")
                        .veetType(.meta).foregroundColor(AppTheme.red)
                } else if let phrase = ConnectionVerification.phrase(for: model.lastVerifiedAt, now: Date()) {
                    Label(phrase, systemImage: "checkmark.circle")
                        .veetType(.meta).foregroundColor(AppTheme.tealText)
                }
            }
            .textSelection(.enabled)
            HairlineDivider()
            SettingsRow(icon: "key", title: "Bearer token", detail: "Saved in Keychain on this device.") {}
        }
        .accessibilityIdentifier("settings.connection.status")
    }

    /// Clearing asks first, in place: Clear in red, Keep beside it.
    @ViewBuilder
    private var clearCacheControl: some View {
        if confirmingClearCache {
            VStack(alignment: .leading, spacing: 8) {
                Text("Clear the local cache? Chats stay on the server and reload.")
                    .veetType(.ui)
                    .foregroundColor(AppTheme.inkSoft)
                    .fixedSize(horizontal: false, vertical: true)
                HStack(spacing: 8) {
                    Button("Clear") {
                        confirmingClearCache = false
                        Task { await model.clearLocalCache() }
                    }
                    .buttonStyle(QuietCapsuleButtonStyle(tint: AppTheme.red))
                    .accessibilityIdentifier("settings.clear-cache.confirm")
                    Button("Keep") { confirmingClearCache = false }
                        .buttonStyle(QuietCapsuleButtonStyle())
                }
            }
        } else {
            Button {
                confirmingClearCache = true
            } label: {
                Label("Clear local cache", systemImage: "arrow.counterclockwise")
            }
            .buttonStyle(QuietCapsuleButtonStyle())
            .accessibilityIdentifier("settings.clear-cache")
        }
    }

    /// The sheet closes only for an address a sign-in can open.
    private func chooseSignIn(_ mode: BrowserAuthenticationMode) {
        guard ChatViewModel.websiteLoginTarget(websiteURL) != nil else {
            websiteURLError = ChatViewModel.invalidWebsiteURLMessage
            return
        }
        websiteURLError = nil
        pendingSignIn = mode
        addingWebsite = false
    }

    private func continueWebsiteSignIn() {
        defer { pendingSignIn = nil }
        guard !websiteAccessBlocked, let pendingSignIn else { return }
        switch pendingSignIn {
        case .device: model.beginDeviceSignIn(websiteURL: websiteURL)
        case .remote: addWebsiteAccess()
        }
    }

    @ViewBuilder private var websiteHandoff: some View {
        if let authenticationLaunchURL = model.websiteAuthenticationLaunchURL {
            VStack(alignment: .leading, spacing: 10) {
                Label("Secure login ready", systemImage: "lock.shield.fill")
                    .veetType(.ui, weight: .semibold)
                    .foregroundColor(AppTheme.tealText)
                Text(
                    "Continue in your web browser, then use the remote-browser image to sign in. Keep that page open—reloading or copying its one-time link requires starting over."
                )
                .veetType(.meta)
                .foregroundColor(AppTheme.inkSoft)
                .fixedSize(horizontal: false, vertical: true)
                Button {
                    openWebsiteAuthentication(authenticationLaunchURL)
                } label: {
                    Label("Continue in web browser", systemImage: "safari")
                }
                .primaryCapsule()
            }
            .padding(14)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(
                RoundedRectangle(cornerRadius: 12, style: .continuous).fill(AppTheme.paperDeep)
            )
        }

        if let authentication = model.browserAuthentication {
            HairlineDivider()
            let controls = Group {
                Label(
                    authentication.status.displayName,
                    systemImage: authentication.status.systemImage
                )
                .veetType(.meta, weight: .semibold)
                .foregroundColor(AppTheme.inkSoft)
                if !authentication.status.isTerminal {
                    Button("Check login status") {
                        Task { await model.refreshBrowserAuthentication() }
                    }
                    .buttonStyle(SecondaryCapsuleButtonStyle())
                    .disabled(model.isManagingWebsiteAccess)
                }
                if authentication.status != .ready {
                    Button("Start over") {
                        Task { await model.cancelWebsiteAccessSetup() }
                    }
                    .buttonStyle(QuietCapsuleButtonStyle())
                    .disabled(model.isManagingWebsiteAccess)
                }
            }
            ViewThatFits(in: .horizontal) {
                HStack(spacing: VeetSpace.s3) { controls }.fixedSize()
                VStack(alignment: .leading, spacing: VeetSpace.s2) { controls }
            }
            if WebsiteSignInGate.blocksNewSignIn(authentication) {
                Text(WebsiteSignInGate.blockedMessage)
                    .veetType(.meta)
                    .foregroundColor(AppTheme.inkSoft)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("website-access.one-at-a-time")
            }
            if !authentication.status.isTerminal {
                Text(
                    "Finish signing in on the secure browser page, return here, and check the status. Start over if the page was closed, reloaded, or expired."
                )
                .veetType(.meta)
                .foregroundColor(AppTheme.inkSoft)
                .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private func websiteProfileRow(_ profile: BrowserProfileView) -> some View {
        let attention = SettingsReadiness(profile.status) == .attention
        let expanded = websiteDetails == profile.id
        let origins = profile.allowedOrigins.joined(separator: ", ")
        return VStack(alignment: .leading, spacing: VeetSpace.s2) {
            HStack(spacing: VeetSpace.s2) {
                Button {
                    websiteDetails = expanded ? nil : profile.id
                } label: {
                    HStack(spacing: VeetSpace.s3) {
                        SettingsMark(icon: "globe")
                        VStack(alignment: .leading, spacing: VeetSpace.s1) {
                            Text(origins).veetType(.dense, weight: .medium)
                                .fixedSize(horizontal: false, vertical: true)
                            if let mode = profile.lastSignInMode {
                                Label(mode == .device ? "This device" : "Remote browser",
                                      systemImage: mode == .device ? "desktopcomputer" : "globe")
                                    .veetType(.meta).foregroundStyle(AppTheme.inkSoft)
                            }
                            if attention {
                                Text(profile.status.settingsReason)
                                    .veetType(.meta).foregroundStyle(AppTheme.amberText)
                                    .fixedSize(horizontal: false, vertical: true)
                            }
                        }
                        Spacer(minLength: 0)
                        Image(systemName: expanded ? "chevron.down" : "chevron.right")
                            .veetIcon(.small).foregroundStyle(AppTheme.inkFaint)
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityIdentifier("website-access.details.\(profile.id.uuidString)")
                if usesGroupSidebar && profile.status == .ready { websiteDefault(profile) }
            }
            if !usesGroupSidebar && profile.status == .ready { websiteDefault(profile) }
            // ADR-0251 decision 6: connecting this chat is its own action;
            // the device default for new chats stays a separate control.
            if forChat, model.selectedSessionID != nil, profile.status == .ready {
                if model.connectedWebsiteProfileID == profile.id {
                    Label("Connected to this chat", systemImage: "link")
                        .veetType(.meta, weight: .semibold)
                        .foregroundColor(AppTheme.tealText)
                } else {
                    Button("Use in this chat") {
                        Task { await model.connectWebsiteToSelectedChat(profile.id) }
                    }
                    .buttonStyle(SecondaryCapsuleButtonStyle())
                    .disabled(model.isManagingWebsiteAccess)
                    .accessibilityIdentifier("website-access.use-in-chat.\(profile.id.uuidString)")
                }
            }
            if attention || expanded {
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: VeetSpace.s2) { websiteActions(profile) }.fixedSize()
                    VStack(alignment: .leading, spacing: VeetSpace.s2) { websiteActions(profile) }
                }
            }
        }
        .settingsInset()
        .background(attention ? AppTheme.amberWash : Color.clear)
        .overlay(alignment: .bottom) { HairlineDivider().accessibilityHidden(true) }
    }

    @ViewBuilder private func websiteDefault(_ profile: BrowserProfileView) -> some View {
        if profile.status == .ready {
            if model.selectedBrowserProfileID == profile.id {
                Label("Default for new chats", systemImage: "checkmark.circle.fill")
                    .veetType(.meta, weight: .semibold)
                    .foregroundColor(AppTheme.tealText)
            } else {
                Button("Use for new chats") {
                    Task { await model.selectBrowserProfile(profile.id) }
                }
                .buttonStyle(QuietCapsuleButtonStyle(tint: AppTheme.tealText))
                .disabled(model.isManagingWebsiteAccess)
            }
        }
    }

    @ViewBuilder private func websiteActions(_ profile: BrowserProfileView) -> some View {
        if WebsiteAccessActions.offersSignInAgain(profile.status) {
            Button("Sign in again") {
                Task { await model.beginSignIn(profile: profile) }
            }
            .buttonStyle(SecondaryCapsuleButtonStyle())
            .disabled(model.isManagingWebsiteAccess)
            .accessibilityIdentifier("website-access.sign-in-again.\(profile.id.uuidString)")
        }
        if WebsiteAccessActions.offersDeviceSignIn(profile) {
            Button("Use this device") {
                model.beginDeviceSignIn(profile: profile)
            }
            .buttonStyle(QuietCapsuleButtonStyle())
            .disabled(model.isManagingWebsiteAccess)
            .accessibilityIdentifier("website-access.sign-in-device.\(profile.id.uuidString)")
        }
        if websiteDetails == profile.id || profile.status == .revoked {
            ForgetKindleLoginButton(logins: model.kindleLogins, profileID: profile.id)
                .disabled(model.isManagingWebsiteAccess)
            Button("Remove") { removingWebsite = (profile.id, model.connectionGeneration) }
                .buttonStyle(QuietCapsuleButtonStyle())
                .disabled(model.isManagingWebsiteAccess || model.isChangingConnection)
        }
    }

    private var connectionAction: some View {
        Button {
            saveConnection()
        } label: {
            Label(
                isSaving ? "Saving…" : (model.isConfigured ? "Update Connection" : "Connect"),
                systemImage: isSaving ? "hourglass" : "checkmark.circle.fill"
            )
        }
        .primaryCapsule()
        .keyboardShortcut(.defaultAction)
        .disabled(
            isSaving
                || baseURL.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        )
    }

    private var actionBar: some View {
        HStack {
            Spacer()
            Button("Close") { close() }
                .buttonStyle(QuietCapsuleButtonStyle())
                .keyboardShortcut(.cancelAction)
        }
        .padding(.horizontal, 24)
        .padding(.vertical, 12)
        .background(AppTheme.paper)
    }

    private func close() {
        if let closeAction {
            closeAction()
        } else {
            dismiss()
        }
    }

    private func forgetConnection() {
        isSaving = true
        Task {
            let forgotten = await model.forgetCredentials()
            isSaving = false
            token = ""
            // A token still on the device keeps Settings open beside its error.
            if forgotten, !embedded && !model.removalRefused { close() }
        }
    }

    private func saveConnection() {
        isSaving = true
        if embedded { onConnecting?() }
        Task {
            let configured = await model.configure(baseURLString: baseURL, token: token)
            isSaving = false
            if configured {
                token = ""
                if !embedded && !model.removalRefused { close() }
            }
        }
    }

    private func addWebsiteAccess() {
        Task {
            await model.createWebsiteAccess(
                websiteURL: websiteURL
            )
        }
    }

    private func openWebsiteAuthentication(_ launchURL: URL) {
        openURL(launchURL) { accepted in
            if accepted {
                model.websiteAuthenticationLaunchOpened()
                websiteURL = ""
            } else {
                Task { await model.websiteAuthenticationLaunchFailed() }
            }
        }
    }
}

extension View {
    /// Frames settings presented as a sheet from Chat's Website Access button:
    /// on the Mac, resizable and opening at the settings window's size.
    @ViewBuilder
    func websiteAccessSheetFrame() -> some View {
        #if os(macOS)
        sheetFrame(
            minWidth: SettingsWindowConfiguration.minimumSize.width,
            idealWidth: SettingsWindowConfiguration.initialSize.width,
            minHeight: SettingsWindowConfiguration.minimumSize.height,
            idealHeight: SettingsWindowConfiguration.initialSize.height
        )
        #else
        self
        #endif
    }
}

extension BrowserProfileStatus {
    var settingsReason: String {
        switch self {
        case .authenticationRequired: return "Sign in to restore access to this website."
        case .needsUser: return "The website needs you to finish signing in or verify your identity."
        case .revoked: return "Access was revoked. Remove this login and add the website again."
        case .provisioning, .ready: return displayName
        }
    }

    var displayName: String {
        switch self {
        case .provisioning: return "Provisioning"
        case .authenticationRequired: return "Login required"
        case .ready: return "Ready"
        case .needsUser: return "Needs your attention"
        case .revoked: return "Revoked"
        }
    }
}

private extension BrowserAuthenticationStatus {
    var displayName: String {
        switch self {
        case .authenticationRequired: return "Waiting for login"
        case .needsUser: return "The login needs your attention"
        case .ready: return "Login saved"
        case .expired: return "Login window expired"
        case .cancelled: return "Login cancelled"
        }
    }

    var systemImage: String {
        switch self {
        case .ready: return "checkmark.shield.fill"
        case .expired, .cancelled: return "xmark.circle"
        case .authenticationRequired, .needsUser: return "person.crop.circle.badge.clock"
        }
    }
}

/// Independent of the hosted profile list and the current connection.
private struct KindleCleanupStatus: View {
    @ObservedObject var logins: KindleDeviceLogins

    var body: some View {
        if let status = logins.cleanupStatus {
            Text(status)
                .veetType(.meta)
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("website-access.kindle-cleanup")
        }
    }
}

/// Clear the local copy without first opening Amazon or deleting the hosted login.
private struct ForgetKindleLoginButton: View {
    @ObservedObject var logins: KindleDeviceLogins
    let profileID: UUID

    var body: some View {
        if logins.remembers(profileID) {
            Button("Forget on this device") {
                Task { await logins.forget(profileID) }
            }
            .buttonStyle(QuietCapsuleButtonStyle())
            .accessibilityIdentifier("website-access.forget-kindle.\(profileID.uuidString)")
        }
    }
}

/// The owner's chat and memory models (`/v1/settings/models`). The card owns
/// its view model: a published change re-renders only the card, never the
/// Settings form around it. Each picker change saves the whole state at once;
/// the pickers lock while a save is in flight, and a failed save falls back to
/// the server's last values.
private struct ModelSettingsCard: View {
    let isConfigured: Bool
    @StateObject private var modelSettings = ModelSettingsViewModel()

    var body: some View {
        SettingsCard(
            title: "Models",
            summary: "Choose how Veetbot responds in chat and forms memories."
        ) {
            if isConfigured {
                VStack(alignment: .leading, spacing: 16) {
                    if modelSettings.chat != nil, modelSettings.memory != nil,
                        !modelSettings.unavailable
                    {
                        modelGroup(
                            title: "Chat",
                            footnote:
                                "A model change applies to new chats. Reasoning applies from your next message."
                        ) {
                            modelRow("Model") {
                                Picker("Chat model", selection: chatModelSelection) {
                                    ForEach(modelSettings.chatModelChoices) { choice in
                                        Text(choice.displayName).tag(choice.modelPolicy)
                                    }
                                }
                                .labelsHidden()
                                .pickerStyle(.menu)
                                .disabled(!modelSettings.isEditable)
                                .accessibilityIdentifier("settings.models.chat.model")
                            }
                            HairlineDivider()
                            modelRow("Reasoning") {
                                Picker("Chat reasoning", selection: chatEffortSelection) {
                                    ForEach(modelSettings.chatEffortPickerValues, id: \.self) { effort in
                                        Text(ReasoningEffort.displayName(for: effort)).tag(effort)
                                    }
                                }
                                .labelsHidden()
                                .pickerStyle(.menu)
                                .disabled(
                                    !modelSettings.isEditable
                                        || modelSettings.chatEffortChoices.isEmpty
                                )
                                .accessibilityIdentifier("settings.models.chat.effort")
                            }
                        }

                        HairlineDivider()

                        modelGroup(
                            title: "Memory",
                            footnote:
                                "Only combinations that passed Veetbot's memory evaluation are offered."
                        ) {
                            modelRow("Model") {
                                Picker("Memory model", selection: memoryModelSelection) {
                                    ForEach(modelSettings.memoryModelChoices) { choice in
                                        Text(choice.displayName).tag(choice.modelPolicy)
                                    }
                                }
                                .labelsHidden()
                                .pickerStyle(.menu)
                                .disabled(!modelSettings.isEditable)
                                .accessibilityIdentifier("settings.models.memory.model")
                            }
                            HairlineDivider()
                            modelRow("Reasoning") {
                                Picker("Memory reasoning", selection: memoryEffortSelection) {
                                    ForEach(modelSettings.memoryEffortPickerValues, id: \.self) { effort in
                                        Text(ReasoningEffort.displayName(for: effort)).tag(effort)
                                    }
                                }
                                .labelsHidden()
                                .pickerStyle(.menu)
                                .disabled(
                                    !modelSettings.isEditable
                                        || modelSettings.memoryEffortChoices.count < 2
                                )
                                .accessibilityIdentifier("settings.models.memory.effort")
                            }
                        }
                    } else if modelSettings.isLoading {
                        ProgressView()
                            .controlSize(.small)
                    }

                    if let status = modelSettings.statusMessage {
                        Text(status)
                            .veetType(.meta)
                            .foregroundColor(AppTheme.inkSoft)
                            .fixedSize(horizontal: false, vertical: true)
                            .accessibilityIdentifier("settings.models.status")
                    }
                }
            } else {
                Text("Connect this app to Veetbot before choosing models.")
                    .veetType(.ui)
                    .foregroundColor(AppTheme.inkSoft)
            }
        }
        .onAppear {
            if isConfigured {
                Task { await modelSettings.load() }
            }
        }
    }

    private var chatModelSelection: Binding<String> {
        Binding(
            get: { modelSettings.chat?.modelPolicy ?? "" },
            set: { policy in Task { await modelSettings.selectChatModel(policy) } }
        )
    }

    private var chatEffortSelection: Binding<ReasoningEffort?> {
        Binding(
            get: { modelSettings.chat?.reasoningEffort },
            set: { effort in Task { await modelSettings.selectChatEffort(effort) } }
        )
    }

    private var memoryModelSelection: Binding<String> {
        Binding(
            get: { modelSettings.memory?.modelPolicy ?? "" },
            set: { policy in Task { await modelSettings.selectMemoryModel(policy) } }
        )
    }

    private var memoryEffortSelection: Binding<ReasoningEffort?> {
        Binding(
            get: { modelSettings.memory?.reasoningEffort },
            set: { effort in Task { await modelSettings.selectMemoryEffort(effort) } }
        )
    }

    private func modelGroup<Content: View>(
        title: String,
        footnote: String,
        @ViewBuilder content: @escaping () -> Content
    ) -> some View {
        VStack(alignment: .leading, spacing: VeetSpace.s2) {
            SettingsGroup(title: title, icon: title == "Chat" ? "message" : "clock.arrow.circlepath") {
                content()
            }
            Text(footnote)
                .veetType(.meta)
                .foregroundColor(AppTheme.inkSoft)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    private func modelRow<Content: View>(
        _ label: String,
        @ViewBuilder content: () -> Content
    ) -> some View {
        let control = content()
        return SettingsRow(icon: label == "Model" ? "cpu" : "wand.and.stars", title: label) {
            control
        }
    }
}

private struct SettingsCard<Content: View>: View {
    let title: String
    let summary: String
    @ViewBuilder let content: () -> Content

    var body: some View {
        VStack(alignment: .leading, spacing: VeetSpace.s5) {
            SettingsPageHeader(title: title, summary: summary)
            content()
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

private struct ThemeSample: View {
    let theme: AppThemePreference
    let selected: Bool

    var body: some View {
        HStack(spacing: 0) {
            if theme != .dark { sample.environment(\.colorScheme, .light) }
            if theme != .light { sample.environment(\.colorScheme, .dark) }
        }
        .frame(height: 72)
        .clipShape(RoundedRectangle(cornerRadius: 8))
        .overlay(RoundedRectangle(cornerRadius: 8).stroke(selected ? AppTheme.teal : AppTheme.hairline, lineWidth: selected ? 2 : 1))
    }

    private var sample: some View {
        HStack(spacing: 0) {
            AppTheme.tealWash.frame(width: 12)
            VStack(alignment: .trailing, spacing: VeetSpace.s1) {
                Capsule().fill(AppTheme.tealText).frame(height: 3)
                Capsule().fill(AppTheme.hairlineStrong).frame(height: 3)
                Capsule().fill(AppTheme.tealFill).frame(width: 12, height: 6)
            }
            .padding(VeetSpace.s2)
        }
        .background(AppTheme.surface)
        .clipShape(RoundedRectangle(cornerRadius: 4))
        .padding(VeetSpace.s2)
        .background(AppTheme.paperDeep)
    }
}

/// Only one website sign-in runs at a time, so a login that has not finished
/// keeps Add website closed, and the page says why beside its controls.
enum WebsiteSignInGate {
    static let blockedMessage =
        "Only one website sign-in can run at a time. Finish this one, or choose Start over, to add another website."

    static func blocksNewSignIn(_ authentication: BrowserAuthenticationView?) -> Bool {
        authentication.map { $0.status != .ready } ?? false
    }
}

/// A connection generation and whether its client is installed yet.
struct SettledConnection: Hashable {
    let generation: UUID
    let settled: Bool
}
