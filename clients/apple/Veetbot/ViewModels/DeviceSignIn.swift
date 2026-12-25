import Combine
import CryptoKit
import Foundation
import WebKit

/// One device sign-in window (ADR-0128, 0128-design §5.2). A new website has
/// no profile yet: the profile is created only when the owner taps I'm signed
/// in, from the origins the window ended on.
public struct DeviceSignInRequest: Identifiable, Equatable, Sendable {
    public let id: UUID
    /// What the window loads first. The begin never sends it.
    public let startURL: URL
    public let allowedOrigins: [String]
    /// Set when signing in again to an existing profile.
    public let profileID: UUID?
    /// For a new profile only: the bare or `www` counterpart its first load may
    /// adopt (D11). Existing profiles never change origins.
    public let adoptableOrigin: String?

    public init(
        id: UUID = UUID(),
        startURL: URL,
        allowedOrigins: [String],
        profileID: UUID?,
        adoptableOrigin: String?
    ) {
        self.id = id
        self.startURL = startURL
        self.allowedOrigins = allowedOrigins
        self.profileID = profileID
        self.adoptableOrigin = adoptableOrigin
    }
}

/// Where a device sign-in started, so only that surface presents its window:
/// the Website Access sheet, or the chat's own sign-in card (ADR-0280).
public enum DeviceSignInSurface: Equatable, Sendable {
    case websiteAccess
    case chat
}

/// Why a device sign-in did not finish, in the owner's words.
public struct DeviceSignInFailure: Equatable, Sendable {
    public let message: String
    public let canRetry: Bool
    /// The remote browser is offered as the alternative (ADR-0288).
    public let offersRemoteBrowser: Bool

    public init(message: String, canRetry: Bool, offersRemoteBrowser: Bool = false) {
        self.message = message
        self.canRetry = canRetry
        self.offersRemoteBrowser = offersRemoteBrowser
    }
}

public enum DeviceSignInResult: Equatable, Sendable {
    case signedIn(profileID: UUID)
    case failed(DeviceSignInFailure)
}

/// How long a device sign-in waits on an unknown handoff outcome: the status
/// is read every 2 seconds for up to 45 (0128-design §2.3).
public struct DeviceSignInTiming: Sendable {
    public var pollInterval: TimeInterval
    public var pollLimit: TimeInterval

    public init(pollInterval: TimeInterval = 2, pollLimit: TimeInterval = 45) {
        self.pollInterval = pollInterval
        self.pollLimit = pollLimit
    }

    public static let standard = DeviceSignInTiming()
}

/// The fixed texts a device sign-in shows (0128-design §2.1, §2.3, §2.5).
public enum DeviceSignInMessage {
    public static let couldNotStart = "Couldn't start the sign-in on this device."
    public static let couldNotStartRemote = "Couldn't start the remote browser. Try again."
    public static let websiteInUse =
        "Veetbot is using this website in a chat right now. Try again when it finishes."
    public static let tooMuchData = "This website stores more data than Veetbot can save."
    public static let sessionEmpty =
        "This website hasn't saved a sign-in yet. Finish signing in, then tap I'm signed in again."
    public static let sessionSignedOut =
        "Veetbot's browser opened this page signed out. Sign in again, open a page only signed-in members see, then tap I'm signed in."
    public static let sessionUnconfirmed =
        "Open a page only signed-in members see, such as your account or learning page, then tap I'm signed in again."
    public static let couldNotCheck = "Couldn't check the sign-in. Try again."
    public static let couldNotConfirm = "Couldn't confirm the sign-in; try again."
    public static let profileUnavailable =
        "This website login was removed. Close this window and add the website again."
    public static let couldNotFinish = "Couldn't finish the sign-in. Try again."
}

/// A device can remember a saved Kindle login only by explicit choice. WebKit
/// owns the website data. Defaults hold only the binding and a random store ID.
@MainActor
final class KindleDeviceLogins: ObservableObject {
    private struct Entry: Codable {
        let account: String
        let origins: Set<String>
        let storeID: UUID
    }

    private struct Snapshot: Codable {
        let entries: [UUID: Entry]
        let pendingStoreIDs: Set<UUID>
    }

    private let defaults: UserDefaults
    private static let key = "veetbot.kindle.deviceLogins"
    private var account: String?
    @Published private var entries: [UUID: Entry]
    // A sheet can outlive the profile snapshot that opened it. Keep the
    // latest complete list and fence confirmed revocations even before a reload.
    @Published private var profileOrigins: [UUID: Set<String>]?
    @Published private var revoked: Set<UUID> = []
    @Published private var pendingStoreIDs: Set<UUID>
    private var hasCleanupRecord = false
    private var recovery: Task<Void, Never>?

    var cleanupStatus: String? {
        if !pendingStoreIDs.isEmpty {
            return "Kindle data removal is pending. Close sign-in windows and relaunch this version before downgrading."
        }
        guard hasCleanupRecord, entries.isEmpty else { return nil }
        return "Removal of remembered Kindle data on this device is complete."
    }

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        let data = defaults.data(forKey: Self.key)
        let decoder = JSONDecoder()
        if let data, let snapshot = try? decoder.decode(Snapshot.self, from: data) {
            entries = snapshot.entries
            pendingStoreIDs = snapshot.pendingStoreIDs
            hasCleanupRecord = entries.isEmpty || !pendingStoreIDs.isEmpty
            if !pendingStoreIDs.isEmpty {
                recovery = Task { await clear(snapshot.pendingStoreIDs) }
            }
        } else {
            // Earlier versions stored only the active bindings.
            entries = data.flatMap { try? decoder.decode([UUID: Entry].self, from: $0) } ?? [:]
            pendingStoreIDs = []
        }
    }

    func bind(server: URL, token: String) async {
        let binding = Data((server.absoluteString + "\u{0}" + token).utf8)
        let next = Data(SHA256.hash(data: binding)).base64EncodedString()
        if account != next {
            profileOrigins = nil
            revoked = []
        }
        account = next
        await remove(entries.filter { $0.value.account != account }.map(\.key))
        await recovery?.value
    }

    func disconnect() async {
        await beginDisconnect().value
    }

    /// Detach synchronously so forgetting a connection can drop its Keychain
    /// token without waiting for WebKit or leaving a login bound on restart.
    func beginDisconnect() -> Task<Void, Never> {
        account = nil
        let ids = detach(Array(entries.keys))
        return Task { await clear(ids) }
    }

    func reconcile(_ profiles: [BrowserProfileView]) async {
        revoked.formUnion(profiles.filter { $0.status == .revoked }.map(\.id))
        var current: [UUID: Set<String>] = [:]
        for profile in profiles where !revoked.contains(profile.id) {
            current[profile.id] = Set(profile.allowedOrigins)
        }
        profileOrigins = current
        await remove(entries.filter { current[$0.key] != $0.value.origins }.map(\.key))
    }

    func profileRevoked(_ profile: UUID) async {
        revoked.insert(profile)
        await remove([profile])
    }

    func canRemember(_ request: DeviceSignInRequest) -> Bool {
        let origins = Set(request.allowedOrigins)
        guard account != nil, let profile = request.profileID, !revoked.contains(profile) else { return false }
        if let profileOrigins, profileOrigins[profile] != origins { return false }
        return origins.contains("https://read.amazon.com")
            && origins.isSubset(of: ["https://read.amazon.com", "https://www.amazon.com"])
            && WebsiteSessionScope(allowedOrigins: request.allowedOrigins).allows(request.startURL)
    }

    func identifier(for request: DeviceSignInRequest) -> UUID? {
        guard canRemember(request), let profile = request.profileID, let entry = entries[profile],
            entry.account == account, entry.origins == Set(request.allowedOrigins)
        else { return nil }
        return entry.storeID
    }

    func remember(_ request: DeviceSignInRequest) {
        guard canRemember(request), let profile = request.profileID, let account,
            entries[profile] == nil
        else { return }
        entries[profile] = Entry(account: account, origins: Set(request.allowedOrigins), storeID: UUID())
        persist()
    }

    func remembers(_ profile: UUID) -> Bool {
        guard let account else { return false }
        return entries[profile]?.account == account
    }

    func forget(_ profile: UUID) async {
        await remove([profile])
    }

    private func persist() {
        let snapshot = Snapshot(entries: entries, pendingStoreIDs: pendingStoreIDs)
        defaults.set(try? JSONEncoder().encode(snapshot), forKey: Self.key)
    }

    private func remove(_ profiles: [UUID]) async {
        await clear(detach(profiles))
    }

    private func detach(_ profiles: [UUID]) -> Set<UUID> {
        let ids = Set(profiles.compactMap { entries.removeValue(forKey: $0)?.storeID })
        guard !ids.isEmpty else { return [] }
        // Detach and record the cleanup in one write, before yielding to WebKit.
        hasCleanupRecord = true
        pendingStoreIDs.formUnion(ids)
        persist()
        return ids
    }

    private func clear(_ ids: Set<UUID>) async {
        for id in ids {
            await WKWebsiteDataStore(forIdentifier: id).removeData(
                ofTypes: WKWebsiteDataStore.allWebsiteDataTypes(), modifiedSince: .distantPast
            )
            do {
                try await WKWebsiteDataStore.remove(forIdentifier: id)
            } catch {
                // A closing view can still write after removeData. Keep the
                // store detached and retry erasure on the next launch.
                continue
            }
            pendingStoreIDs.remove(id)
            persist()
        }
    }
}
