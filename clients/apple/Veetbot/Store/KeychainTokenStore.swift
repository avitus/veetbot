import Foundation
import Security

#if os(macOS)
import LocalAuthentication
#endif

public protocol TokenStore: Sendable {
    func readToken() async throws -> String?
    func saveToken(_ token: String) async throws
    func deleteToken() async throws
    func readToken(for configuration: ConnectionConfiguration) async throws -> String?
    func saveToken(_ token: String, for configuration: ConnectionConfiguration) async throws
}

extension TokenStore {
    public func readToken(for configuration: ConnectionConfiguration) async throws -> String? {
        try await readToken()
    }

    public func saveToken(_ token: String, for configuration: ConnectionConfiguration) async throws {
        try await saveToken(token)
    }
}

public enum KeychainTokenStoreError: Error, LocalizedError {
    case unexpectedData
    case operationFailed(OSStatus)

    public var errorDescription: String? {
        switch self {
        case .unexpectedData:
            return "The saved Veetbot token is not valid UTF-8."
        case .operationFailed(let status):
            if status == errSecMissingEntitlement {
                return
                    "Veetbot cannot access Keychain because this build is not signed for an Apple development team. Select the Veetbot target in Xcode, open Signing & Capabilities, and choose your team."
            }
            if status == errSecInteractionNotAllowed {
                return
                    "Keychain is locked or unavailable for interaction. Unlock the device or login Keychain and try again."
            }
            if status == errSecNotAvailable {
                return
                    "Keychain is not available. Unlock the device or login Keychain and try again."
            }
            let message = SecCopyErrorMessageString(status, nil) as String? ?? "OSStatus \(status)"
            return "Keychain operation failed: \(message)"
        }
    }
}

/// Keeps the already-unlocked bearer token in process memory for this app session.
/// The durable store remains the only persistence mechanism.
public actor SessionTokenStore: TokenStore {
    private let durable: any TokenStore
    private var cachedToken: String?
    private var hasLoaded = false

    public init(durable: any TokenStore) {
        self.durable = durable
    }

    public func readToken() async throws -> String? {
        if hasLoaded { return cachedToken }
        let token = try await durable.readToken()
        let trimmed = token?.trimmingCharacters(in: .whitespacesAndNewlines)
        cachedToken = trimmed?.isEmpty == false ? trimmed : nil
        hasLoaded = true
        return cachedToken
    }

    public func saveToken(_ token: String) async throws {
        let trimmed = token.trimmingCharacters(in: .whitespacesAndNewlines)
        try await durable.saveToken(trimmed)
        cachedToken = trimmed.isEmpty ? nil : trimmed
        hasLoaded = true
    }

    public func deleteToken() async throws {
        try await durable.deleteToken()
        cachedToken = nil
        hasLoaded = true
    }
}

public actor KeychainTokenStore: TokenStore {
    private let service: String
    private let account: String

    public init(
        service: String = "com.veetbot.client.bearer-token",
        account: String = "static-bearer-token"
    ) {
        self.service = service
        self.account = account
    }

    public func readToken() throws -> String? {
        try readToken(binding: nil)
    }

    public func readToken(for configuration: ConnectionConfiguration) async throws -> String? {
        try readToken(binding: Self.binding(for: configuration))
    }

    private func readToken(binding: Data?) throws -> String? {
        var query = baseQuery
        query[kSecReturnAttributes as String] = true
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        if status == errSecSuccess {
            guard let item = result as? [String: Any],
                let data = item[kSecValueData as String] as? Data,
                let token = String(data: data, encoding: .utf8)
            else { throw KeychainTokenStoreError.unexpectedData }
            // The URL and token come from the same item read. A client that read
            // preferences before a server change cannot pick up its new token.
            if let binding, let stored = item[kSecAttrGeneric as String] {
                guard let storedBinding = stored as? Data else {
                    throw KeychainTokenStoreError.unexpectedData
                }
                // Older items have no binding.
                guard storedBinding.isEmpty || storedBinding == binding else { return nil }
            }
            return token
        }
        if status != errSecItemNotFound {
            throw KeychainTokenStoreError.operationFailed(status)
        }
        #if os(macOS)
        if let legacyToken = try readLegacyTokenWithoutPrompt() {
            // Do not overwrite a newer credential if another caller migrated
            // or saved to the Data Protection Keychain during the legacy read.
            let addStatus = addToken(attributes: tokenAttributes(legacyToken, binding: binding))
            if addStatus == errSecDuplicateItem { return try readToken(binding: binding) }
            guard addStatus == errSecSuccess else {
                throw KeychainTokenStoreError.operationFailed(addStatus)
            }
            deleteLegacyTokenWithoutPrompt()
            return legacyToken
        }
        #endif
        return nil
    }

    private func copyToken(matching base: [String: Any]) throws -> (OSStatus, String?) {
        var query = base
        query[kSecReturnData as String] = true
        query[kSecMatchLimit as String] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        if status == errSecItemNotFound { return (status, nil) }
        guard status == errSecSuccess else {
            return (status, nil)
        }
        guard
            let data = result as? Data,
            let token = String(data: data, encoding: .utf8)
        else {
            throw KeychainTokenStoreError.unexpectedData
        }
        return (status, token)
    }

    public func saveToken(_ token: String) throws {
        try saveToken(token, binding: nil)
    }

    public func saveToken(_ token: String, for configuration: ConnectionConfiguration) async throws {
        try saveToken(token, binding: Self.binding(for: configuration))
    }

    private static func binding(for configuration: ConnectionConfiguration) -> Data {
        Data(configuration.baseURL.absoluteString.utf8)
    }

    private func tokenAttributes(_ token: String, binding: Data?) -> [String: Any] {
        var attributes: [String: Any] = [kSecValueData as String: Data(token.utf8)]
        if let binding { attributes[kSecAttrGeneric as String] = binding }
        return attributes
    }

    private func saveToken(_ token: String, binding: Data?) throws {
        let trimmed = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            try deleteToken()
            return
        }
        let attributes = tokenAttributes(trimmed, binding: binding)
        let update = SecItemUpdate(baseQuery as CFDictionary, attributes as CFDictionary)
        if update == errSecSuccess { return }
        guard update == errSecItemNotFound else {
            throw KeychainTokenStoreError.operationFailed(update)
        }
        let status = addToken(attributes: attributes)
        guard status == errSecSuccess else {
            throw KeychainTokenStoreError.operationFailed(status)
        }
    }

    private func addToken(attributes: [String: Any]) -> OSStatus {
        var insert = baseQuery.merging(attributes) { _, value in value }
        insert[kSecAttrAccessible as String] = kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly
        return SecItemAdd(insert as CFDictionary, nil)
    }

    public func deleteToken() throws {
        #if os(macOS)
        let legacyStatus = SecItemDelete(legacyBaseQuery as CFDictionary)
        guard legacyStatus == errSecSuccess || legacyStatus == errSecItemNotFound else {
            throw KeychainTokenStoreError.operationFailed(legacyStatus)
        }
        #endif
        let status = SecItemDelete(baseQuery as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw KeychainTokenStoreError.operationFailed(status)
        }
    }

    private var baseQuery: [String: Any] {
        Self.makeBaseQuery(service: service, account: account)
    }

    static func makeBaseQuery(service: String, account: String) -> [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecAttrSynchronizable as String: false,
            kSecUseDataProtectionKeychain as String: true,
        ]
    }

    #if os(macOS)
    private var legacyBaseQuery: [String: Any] {
        [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecAttrSynchronizable as String: false,
        ]
    }

    private func readLegacyTokenWithoutPrompt() throws -> String? {
        let query = legacyQueryWithoutInteraction()
        let (status, token) = try copyToken(matching: query)
        if status == errSecSuccess { return token }
        if status == errSecItemNotFound
            || status == errSecInteractionNotAllowed
            || status == errSecAuthFailed
        {
            return nil
        }
        throw KeychainTokenStoreError.operationFailed(status)
    }

    private func deleteLegacyTokenWithoutPrompt() {
        let query = legacyQueryWithoutInteraction()
        _ = SecItemDelete(query as CFDictionary)
    }

    private func legacyQueryWithoutInteraction() -> [String: Any] {
        let context = LAContext()
        context.interactionNotAllowed = true
        var query = legacyBaseQuery
        query[kSecUseAuthenticationContext as String] = context
        return query
    }
    #endif
}

public actor InMemoryTokenStore: TokenStore {
    private var token: String?

    public init(token: String? = nil) {
        let trimmed = token?.trimmingCharacters(in: .whitespacesAndNewlines)
        self.token = trimmed?.isEmpty == false ? trimmed : nil
    }
    public func readToken() -> String? { token }
    public func saveToken(_ token: String) {
        let trimmed = token.trimmingCharacters(in: .whitespacesAndNewlines)
        self.token = trimmed.isEmpty ? nil : trimmed
    }
    public func deleteToken() { token = nil }
}
