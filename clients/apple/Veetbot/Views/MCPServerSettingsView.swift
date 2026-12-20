import AuthenticationServices
import SwiftUI

#if os(iOS)
import UIKit
#elseif os(macOS)
import AppKit
#endif

/// A single model supplies both the navigation badge and the server rows.
struct MCPServerSettingsSection: View {
    @EnvironmentObject private var settings: MCPServerSettingsViewModel
    @State private var expanded: String?
    @State private var adding = false
    @State private var wide = false
    @Environment(\.scenePhase) private var scenePhase
    @State private var name = ""
    @State private var url = ""
    @State private var access: MCPServerAccess = .changes
    @State private var configuration = ""
    @State private var showsConfiguration = false
    @State private var confirmingRemoval: String?
    @State private var confirmingRenewal: String?

    var body: some View {
        content
            .onGeometryChange(for: Bool.self) { $0.size.width >= 600 } action: { wide = $0 }
            .task {
                if !settings.isLoading && !settings.isBusy { await settings.load() }
            }
            // A sign-in finished in the browser, or a server added on another
            // device, is read back when the app returns.
            .onChange(of: scenePhase) { _, phase in
                if phase == .active, !settings.isBusy {
                    Task { await settings.load() }
                }
            }
    }

    private var content: some View {
        VStack(alignment: .leading, spacing: VeetSpace.s4) {
            SettingsPageHeader(
                title: "MCP servers",
                summary: summary,
                actionTitle: settings.hasLoaded && !settings.notEnabled ? "Add server" : nil,
                disabled: settings.isBusy
            ) { adding = true }
            if settings.notEnabled {
                Label(MCPServerSettingsViewModel.notEnabledMessage, systemImage: "info.circle")
                    .veetType(.ui)
                    .foregroundColor(AppTheme.inkSoft)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("mcp-servers.not-enabled")
            } else {
                serverList
                if let error = settings.errorMessage {
                    Text(error)
                        .veetType(.meta)
                        .foregroundColor(AppTheme.red)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("mcp-servers.error")
                }
                if settings.hasLoaded {
                    Text("New chats can use ready servers. Read-only calls run without asking. Direct messages can send a private message on explicit request. Other changes require approval.")
                        .veetType(.meta).foregroundStyle(AppTheme.inkSoft)
                }
            }
        }
        .sheet(isPresented: $adding) {
            SettingsSheet(title: "Add server") { addForm }
                .disabled(settings.isAdding)
                .interactiveDismissDisabled(settings.isAdding)
        }
    }

    private var summary: String {
        guard settings.hasLoaded, !settings.notEnabled else {
            return "Connect Veetbot to tools shared across your devices."
        }
        let count = settings.servers.count
        let builtIn = settings.servers.filter { $0.managedBy == .operatorManaged }.count
        return "\(count) \(count == 1 ? "server" : "servers") · \(builtIn) built in · \(settings.ownerServerCount) added by you"
    }

    // MARK: The list

    @ViewBuilder
    private var serverList: some View {
        if settings.servers.isEmpty {
            if settings.hasLoaded || settings.isLoading || settings.errorMessage == nil {
                Text(settings.hasLoaded ? "No MCP servers yet." : "Loading servers…")
                    .veetType(.ui)
                    .foregroundColor(AppTheme.inkSoft)
            } else {
                Button("Try again") { Task { await settings.load() } }
                    .buttonStyle(QuietCapsuleButtonStyle())
                    .accessibilityIdentifier("mcp-servers.reload")
            }
        } else {
            let attention = settings.servers.filter { SettingsReadiness($0.status) == SettingsReadiness.attention }
            let ready = settings.servers.filter { $0.status == .ready }
            serverGroup(attention, state: .attention)
            serverGroup(ready, state: .ready)
        }
    }

    @ViewBuilder private func serverGroup(_ rows: [MCPServerView], state: SettingsReadiness) -> some View {
        if !rows.isEmpty {
            VStack(alignment: .leading, spacing: VeetSpace.s2) {
                HStack {
                    SettingsGroupTitle(title: state.title, icon: state.icon, count: rows.count, tint: state.tint)
                    if wide && state == .ready {
                        Spacer()
                        Text("Source").frame(width: 112, alignment: .leading)
                        Text("Access").frame(width: 168, alignment: .leading)
                        Color.clear.frame(width: 24, height: 1)
                    }
                }
                .veetType(.meta)
                .foregroundStyle(AppTheme.inkSoft)
                VStack(spacing: 0) {
                    ForEach(Array(rows.enumerated()), id: \.element.id) { index, server in
                        if index > 0 { HairlineDivider() }
                        serverRow(server)
                    }
                }
                .a2Card(border: state == .attention ? AppTheme.amberLine : AppTheme.hairline)
            }
        }
    }

    private func serverRow(_ server: MCPServerView) -> some View {
        let attention = server.status != .ready
        let open = expanded == server.id
        return VStack(alignment: .leading, spacing: VeetSpace.s2) {
            Button {
                expanded = open ? nil : server.id
                confirmingRemoval = nil
                confirmingRenewal = nil
            } label: {
                HStack(spacing: VeetSpace.s2) {
                    SettingsMark(icon: server.settingsIcon)
                    VStack(alignment: .leading, spacing: VeetSpace.s1) {
                        ViewThatFits(in: .horizontal) {
                            HStack(spacing: VeetSpace.s2) { serverName(server) }.fixedSize()
                            VStack(alignment: .leading, spacing: VeetSpace.s1) { serverName(server) }
                        }
                        if attention || !wide {
                            HStack {
                                source(server)
                                Text(server.access.label)
                            }
                            .veetType(.meta).foregroundStyle(AppTheme.inkSoft)
                        }
                        if attention {
                            Text(server.settingsReason).veetType(.meta).foregroundStyle(AppTheme.amberText)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }
                    Spacer(minLength: 0)
                    if wide && !attention {
                        source(server).frame(width: 112, alignment: .leading)
                        Text(server.access.label).frame(width: 168, alignment: .leading)
                    }
                    Image(systemName: open ? "chevron.down" : "chevron.right")
                        .veetIcon(.small).foregroundStyle(AppTheme.inkFaint)
                }
                .veetType(.dense)
                .frame(minHeight: A2Metrics.rowHeight)
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)
            .accessibilityIdentifier("mcp-servers.details.\(server.id)")
            .accessibilityValue(open ? "Expanded" : "Collapsed")
            if open {
                Text(server.status.label)
                    .veetType(.meta, weight: .semibold)
                    .foregroundColor(attention ? AppTheme.amberText : AppTheme.tealText)
                    .accessibilityIdentifier("mcp-servers.status.\(server.id)")
                Text(detail(for: server))
                    .veetType(.meta).textSelection(.enabled)
                    .foregroundStyle(AppTheme.inkSoft)
                    .accessibilityIdentifier("mcp-servers.detail.\(server.id)")
            }
            if open || (attention && server.usesSignIn) {
                if server.isOwnerManaged {
                    ViewThatFits(in: .horizontal) {
                        HStack(spacing: 8) { rowActions(server) }
                        VStack(alignment: .leading, spacing: 6) { rowActions(server) }
                    }
                } else if server.renewsSignIn {
                    // A built-in server keeps its own grant: the owner renews it here
                    // and nothing else about the row can change (ADR-0384). The first
                    // press only asks, because the browser decides which account every
                    // chat and scheduled task then reads as.
                    if confirmingRenewal == server.id {
                        Text(MCPServerSettingsViewModel.renewalNotice)
                            .veetType(.meta)
                            .foregroundColor(AppTheme.inkSoft)
                            .fixedSize(horizontal: false, vertical: true)
                            .accessibilityIdentifier("mcp-servers.renew.notice.\(server.id)")
                        HStack(spacing: 8) {
                            Button("Continue") {
                                confirmingRenewal = nil
                                Task { await settings.signIn(server, dataUseConfirmed: true) }
                            }
                            .buttonStyle(SecondaryCapsuleButtonStyle())
                            .disabled(settings.isBusy)
                            .accessibilityIdentifier("mcp-servers.renew.confirm.\(server.id)")
                            Button("Cancel") { confirmingRenewal = nil }
                                .buttonStyle(QuietCapsuleButtonStyle())
                                .accessibilityIdentifier("mcp-servers.renew.cancel.\(server.id)")
                        }
                    } else {
                        Button(server.status == .ready ? "Sign in again" : "Sign in") {
                            confirmingRenewal = server.id
                        }
                        .buttonStyle(SecondaryCapsuleButtonStyle())
                        .disabled(settings.isBusy)
                        .accessibilityIdentifier("mcp-servers.sign-in.\(server.id)")
                    }
                }
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, VeetSpace.s2)
        .background(attention ? AppTheme.amberWash : Color.clear)
    }

    @ViewBuilder private func serverName(_ server: MCPServerView) -> some View {
        if let label = server.settingsTitle { Text(label).veetType(.dense, weight: .semibold) }
        Text(server.id).veetMono()
            .accessibilityIdentifier("mcp-servers.name.\(server.id)")
    }

    @ViewBuilder private func source(_ server: MCPServerView) -> some View {
        switch server.managedBy {
        case .operatorManaged:
            Text("Built in").accessibilityIdentifier("mcp-servers.built-in.\(server.id)")
        case .owner: Text("Added by you")
        case .unknown: Text("Unknown source")
        }
    }

    /// The host, the access level, and when a sign-in last succeeded.
    private func detail(for server: MCPServerView) -> String {
        var parts: [String] = []
        if let host = server.host { parts.append(host) }
        parts.append(server.access.label)
        if server.usesSignIn {
            if let signedInAt = server.signedInAt, server.status == .ready {
                parts.append("Signed in \(signedInAt.formatted(.relative(presentation: .named)))")
            } else if let signInHost = server.signInHost {
                parts.append("Signs in at \(signInHost)")
            }
        }
        return parts.joined(separator: " · ")
    }

    @ViewBuilder
    private func rowActions(_ server: MCPServerView) -> some View {
        let busy = settings.isBusy
        if server.usesSignIn {
            if server.status == .ready {
                Button("Sign out") { Task { await settings.signOut(server) } }
                    .buttonStyle(QuietCapsuleButtonStyle())
                    .disabled(busy)
                    .accessibilityIdentifier("mcp-servers.sign-out.\(server.id)")
            } else {
                Button("Sign in") { Task { await settings.signIn(server) } }
                    .buttonStyle(SecondaryCapsuleButtonStyle())
                    .disabled(busy)
                    .accessibilityIdentifier("mcp-servers.sign-in.\(server.id)")
            }
        }
        if expanded == server.id {
            ownerManagement(server)
        }
    }

    @ViewBuilder
    private func ownerManagement(_ server: MCPServerView) -> some View {
        let busy = settings.isBusy
        Menu {
            ForEach(MCPServerAccess.choices) { choice in
                Button {
                    Task { await settings.setAccess(choice, for: server) }
                } label: {
                    if choice == server.access {
                        Label(choice.label, systemImage: "checkmark")
                    } else {
                        Text(choice.label)
                    }
                }
            }
        } label: {
            Text("Access")
        }
        .fixedSize()
        .disabled(busy)
        .accessibilityIdentifier("mcp-servers.access.\(server.id)")
        if confirmingRemoval == server.id {
            Text("Remove \(server.id)?")
                .veetType(.meta)
                .foregroundColor(AppTheme.inkSoft)
            Button("Remove") {
                confirmingRemoval = nil
                Task { await settings.remove(server) }
            }
            .buttonStyle(QuietCapsuleButtonStyle(tint: AppTheme.red))
            .disabled(busy)
            .accessibilityIdentifier("mcp-servers.remove.confirm.\(server.id)")
            Button("Keep") { confirmingRemoval = nil }
                .buttonStyle(QuietCapsuleButtonStyle())
        } else {
            Button("Remove", role: .destructive) { confirmingRemoval = server.id }
                .buttonStyle(QuietCapsuleButtonStyle(tint: AppTheme.red))
                .disabled(busy)
                .accessibilityIdentifier("mcp-servers.remove.\(server.id)")
        }
    }

    // MARK: Adding

    private var normalizedName: String { MCPServerInput.normalizedName(name) }

    private var addForm: some View {
        VStack(alignment: .leading, spacing: 14) {
            SettingsField(
                title: "Name",
                help: normalizedName.isEmpty || normalizedName == name
                    ? "Lowercase letters, digits and underscores, starting with a letter."
                    : "Saved as \(normalizedName)."
            ) {
                TextField("Name", text: $name, prompt: .a2Prompt("magicpath"))
                    .textFieldStyle(.plain)
                    .veetMono()
                    .autocorrectionDisabled()
                    .a2Field(radius: 12)
                    .accessibilityIdentifier("mcp-servers.add.name")
                    #if os(iOS)
                    .textInputAutocapitalization(.never)
                    #endif
            }
            SettingsField(title: "URL", help: "The server's https address, such as https://api.magicpath.ai/mcp.") {
                TextField("URL", text: $url, prompt: .a2Prompt("https://example.com/mcp"))
                    .textFieldStyle(.plain)
                    .veetMono()
                    .autocorrectionDisabled()
                    .a2Field(radius: 12)
                    .accessibilityIdentifier("mcp-servers.add.url")
                    #if os(iOS)
                    .textContentType(.URL)
                    .textInputAutocapitalization(.never)
                    .keyboardType(.URL)
                    #endif
            }
            SettingsField(
                title: "Access",
                help: "Choose Direct messages for a trusted messaging service. An explicit request can send ordinary text or a link to one person."
            ) {
                Picker("Access", selection: $access) {
                    ForEach(MCPServerAccess.choices) { choice in
                        Text(choice.label).tag(choice)
                    }
                }
                .labelsHidden()
                .pickerStyle(.menu)
                .fixedSize()
                .accessibilityIdentifier("mcp-servers.add.access")
            }
            Button {
                Task {
                    if await settings.add(name: name, url: url, access: access) {
                        name = ""
                        url = ""
                        adding = false
                    }
                }
            } label: {
                Label(settings.isAdding ? "Adding…" : "Add server", systemImage: "plus")
            }
            .primaryCapsule()
            .disabled(
                settings.isBusy || !settings.canAddMore
                    || name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                    || url.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            )
            .accessibilityIdentifier("mcp-servers.add")

            DisclosureGroup("Paste a configuration", isExpanded: $showsConfiguration) {
                configurationForm.padding(.top, 8)
            }
            .accessibilityIdentifier("mcp-servers.paste")

            if !settings.canAddMore {
                Text(MCPServerSettingsViewModel.limitMessage)
                    .veetType(.meta)
                    .foregroundColor(AppTheme.inkSoft)
            }
            if let error = settings.addErrorMessage {
                Text(error)
                    .veetType(.meta)
                    .foregroundColor(AppTheme.red)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("mcp-servers.add.error")
            }
        }
    }

    private var configurationForm: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text(
                "Paste the JSON a service gives for its MCP server, such as {\"mcpServers\": {\"magicpath\": {\"url\": \"https://api.magicpath.ai/mcp\"}}}. Each server is added with the access chosen above."
            )
            .veetType(.meta)
            .foregroundColor(AppTheme.inkSoft)
            .fixedSize(horizontal: false, vertical: true)
            TextField(
                "Configuration", text: $configuration,
                prompt: .a2Prompt("{\"mcpServers\": { … }}"), axis: .vertical
            )
            .lineLimit(3...8)
            .textFieldStyle(.plain)
            .veetMono()
            .autocorrectionDisabled()
            .a2Field(radius: 12)
            .accessibilityIdentifier("mcp-servers.paste.text")
            #if os(iOS)
            .textInputAutocapitalization(.never)
            #endif
            if case .success(let drafts) = MCPServerConfiguration.parse(configuration) {
                Text("Found \(drafts.map(\.name).joined(separator: ", ")).")
                    .veetType(.meta)
                    .foregroundColor(AppTheme.inkSoft)
                    .accessibilityIdentifier("mcp-servers.paste.found")
            }
            Button("Add from configuration") {
                Task {
                    if await settings.addConfiguration(configuration, access: access) {
                        configuration = ""
                        adding = false
                    }
                }
            }
            .buttonStyle(SecondaryCapsuleButtonStyle())
            .disabled(
                settings.isBusy || !settings.canAddMore
                    || configuration.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            )
            .accessibilityIdentifier("mcp-servers.paste.add")
        }
    }

}

extension MCPServerView {
    var settingsTitle: String? {
        switch id {
        case "gmail_read": return "Gmail · Read"
        case "gmail_write": return "Gmail · Drafts"
        case "gmail_send": return "Gmail · Send"
        case "calendar_read": return "Google Calendar"
        case "bland_read": return "Bland · Call history"
        case "bland_call": return "Bland · Calls"
        case "svp_read": return "Scale VP"
        default: return nil
        }
    }

    var settingsIcon: String {
        if id.hasPrefix("gmail_") { return "envelope" }
        if id.hasPrefix("bland_") { return "phone" }
        if id == "calendar_read" { return "calendar" }
        if id == "svp_read" { return "chart.line.uptrend.xyaxis" }
        return "puzzlepiece.extension"
    }

    var settingsReason: String {
        switch status {
        case .ready: return ""
        case .signInRequired:
            if renewsSignIn { return "Sign in to renew access for chats and scheduled tasks." }
            return usesSignIn ? "Sign in to let Veetbot use this server." : "The server requires sign-in."
        case .unknown: return "The server reported an unrecognized status. Review its details."
        }
    }
}

// MARK: - The authentication session

/// Opens the authorization page in the system's web authentication session
/// and returns the `veetbot://mcp-sign-in` URL it ends at. The shared browser
/// session is kept, so a sign-in the browser already holds carries over.
@MainActor
final class WebAuthenticationSessionPresenter: NSObject, MCPSignInPresenting,
    ASWebAuthenticationPresentationContextProviding
{
    private var session: ASWebAuthenticationSession?
    /// The window the session presents over, found before it starts; the
    /// session asks for it only after `start()`.
    private var anchor: ASPresentationAnchor!

    func authenticate(url: URL, callbackScheme: String) async throws -> URL {
        session?.cancel()
        guard let anchor = Self.currentWindow() else { throw MCPSignInPresentationError.couldNotStart }
        self.anchor = anchor
        return try await withCheckedThrowingContinuation { continuation in
            let resume = ResumeOnce(continuation)
            let session = ASWebAuthenticationSession(
                url: url, callback: .customScheme(callbackScheme)
            ) { [weak self] callbackURL, error in
                Task { @MainActor in self?.session = nil }
                if let callbackURL {
                    resume.resume(returning: callbackURL)
                } else if let error = error as? ASWebAuthenticationSessionError,
                    error.code == .canceledLogin
                {
                    resume.resume(throwing: MCPSignInPresentationError.cancelled)
                } else {
                    resume.resume(throwing: error ?? MCPSignInPresentationError.couldNotStart)
                }
            }
            session.presentationContextProvider = self
            session.prefersEphemeralWebBrowserSession = false
            self.session = session
            if !session.start() {
                self.session = nil
                resume.resume(throwing: MCPSignInPresentationError.couldNotStart)
            }
        }
    }

    func presentationAnchor(for session: ASWebAuthenticationSession) -> ASPresentationAnchor {
        anchor
    }

    /// The key window: on the Mac the Settings window the owner tapped in.
    private static func currentWindow() -> ASPresentationAnchor? {
        #if os(macOS)
        return NSApplication.shared.keyWindow
            ?? NSApplication.shared.mainWindow
            ?? NSApplication.shared.windows.first { $0.isVisible }
        #else
        let scenes = UIApplication.shared.connectedScenes.compactMap { $0 as? UIWindowScene }
        let windows = scenes.flatMap(\.windows)
        if let window = windows.first(where: \.isKeyWindow) ?? windows.first { return window }
        return scenes.first.map { ASPresentationAnchor(windowScene: $0) }
        #endif
    }
}

/// The session may report both a failed start and a completion; the caller
/// hears only the first.
private final class ResumeOnce: @unchecked Sendable {
    private let lock = NSLock()
    private var continuation: CheckedContinuation<URL, Error>?

    init(_ continuation: CheckedContinuation<URL, Error>) { self.continuation = continuation }

    func resume(returning url: URL) { take()?.resume(returning: url) }
    func resume(throwing error: Error) { take()?.resume(throwing: error) }

    private func take() -> CheckedContinuation<URL, Error>? {
        lock.withLock {
            defer { continuation = nil }
            return continuation
        }
    }
}
