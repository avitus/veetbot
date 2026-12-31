#if os(macOS)
import CryptoKit
import Darwin
import Foundation

enum FolderAccess: String, Codable, CaseIterable {
    case read = "Read"
    case write = "Write"
    case admin = "Admin"
}

struct FolderResponse {
    let status: DeviceInvocationResult
    var output: String?
}

/// A grant belongs to one credential on one server. Registration never sends the local path.
struct WritableFolder: Codable {
    let capability: String
    let bookmark: Data
    let path: String
    let account: String
    // Missing on the original, top-level, write-only grant.
    let access: FolderAccess?
    private static let key = "veetbot.mac.writableFolder"
    static let limit = 8

    var capabilities: [String] {
        let suffix = capability.suffix(32)
        switch access {
        case nil, .read: return [capability]
        case .write: return [capability, "device.folder.save_" + suffix]
        case .admin: return [capability, "device.folder.save_" + suffix, "device.folder.admin_" + suffix]
        }
    }

    static func registrationRevision(defaults: UserDefaults) -> String? {
        defaults.string(forKey: key + ".revision")
    }

    static func accountKey(server: URL, token: String) -> String {
        SHA256.hash(data: Data((server.absoluteString + "\u{0}" + token).utf8))
            .map { String(format: "%02x", $0) }.joined()
    }

    static func all(for account: String, defaults: UserDefaults = .standard) -> [Self] {
        guard let bytes = defaults.data(forKey: key) else { return [] }
        let decoder = JSONDecoder()
        if let legacy = try? decoder.decode(Self.self, from: bytes) {
            return legacy.account == account ? [legacy] : []
        }
        return (try? decoder.decode([Self].self, from: bytes))?.filter { $0.account == account } ?? []
    }

    static func load(for account: String, defaults: UserDefaults = .standard) -> Self? {
        all(for: account, defaults: defaults).first
    }

    private static func save(_ grants: [Self], defaults: UserDefaults) throws {
        if grants.isEmpty { remove(defaults: defaults); return }
        defaults.set(try JSONEncoder().encode(grants), forKey: key)
        defaults.set(UUID().uuidString, forKey: key + ".revision")
    }

    static func select(_ directory: URL, account: String, defaults: UserDefaults = .standard) throws -> Self {
        try add(directory, access: nil, account: account, defaults: defaults)
    }

    @discardableResult
    static func add(_ directory: URL, access: FolderAccess?, account: String,
                    defaults: UserDefaults = .standard) throws -> Self {
        guard try directory.resourceValues(forKeys: [.isDirectoryKey]).isDirectory == true else {
            throw CocoaError(.fileWriteInvalidFileName)
        }
        let path = directory.standardizedFileURL.path
        var grants = all(for: account, defaults: defaults).filter { $0.path != path }
        guard grants.count < limit else { throw CocoaError(.fileWriteOutOfSpace) }
        let prefix = access == nil ? "device.folder.write_" : "device.folder.read_"
        let grant = Self(capability: prefix + UUID().uuidString.lowercased().replacingOccurrences(of: "-", with: ""),
                         bookmark: try directory.bookmarkData(options: .withSecurityScope,
                                                               includingResourceValuesForKeys: nil, relativeTo: nil),
                         path: path, account: account, access: access)
        grants.append(grant)
        try save(grants, defaults: defaults)
        return grant
    }

    func change(to level: FolderAccess, defaults: UserDefaults = .standard) throws {
        var grants = Self.all(for: account, defaults: defaults)
        guard let index = grants.firstIndex(where: { $0.capability == capability }) else { return }
        grants[index] = Self(capability: "device.folder.read_" + UUID().uuidString.lowercased().replacingOccurrences(of: "-", with: ""),
                             bookmark: bookmark, path: path, account: account, access: level)
        try Self.save(grants, defaults: defaults)
    }

    static func remove(_ grant: Self, defaults: UserDefaults = .standard) throws {
        try save(all(for: grant.account, defaults: defaults).filter { $0.capability != grant.capability },
                 defaults: defaults)
    }

    static func remove(defaults: UserDefaults = .standard) {
        if defaults.object(forKey: key) != nil {
            defaults.set(UUID().uuidString, forKey: key + ".revision")
        }
        defaults.removeObject(forKey: key)
    }

    func apply(_ call: DeviceInvocationView, receipts: URL, now: Date = Date()) throws -> DeviceInvocationResult {
        try perform(call, receipts: receipts, now: now).status
    }

    /// Called serially on the main actor after matching against the live account and grant.
    func perform(_ call: DeviceInvocationView, receipts: URL, now: Date = Date()) throws -> FolderResponse {
        guard call.expiresAt > now else { return FolderResponse(status: .expired) }
        guard capabilities.contains(call.toolName) else { return FolderResponse(status: .failed) }
        var stale = false
        let directory = try URL(resolvingBookmarkData: bookmark, options: [.withSecurityScope, .withoutUI],
                                relativeTo: nil, bookmarkDataIsStale: &stale)
        guard !stale, directory.startAccessingSecurityScopedResource() else { return FolderResponse(status: .failed) }
        defer { directory.stopAccessingSecurityScopedResource() }
        let root = try Self.openRoot(directory)
        defer { close(root) }
        if call.toolName.hasPrefix("device.folder.read_") {
            let output = try Self.readItem(call.arguments, root: root, label: directory.lastPathComponent)
            return FolderResponse(status: .sent, output: output)
        }
        // Claim each mutation durably before acting. A lost acknowledgement must never
        // replay a deletion or overwrite a later owner edit.
        struct Receipt: Codable {
            var result: DeviceInvocationResult
            let expiresAt: Date
        }
        var journal: [String: Receipt] = [:]
        if FileManager.default.fileExists(atPath: receipts.path) {
            journal = try JSONDecoder().decode([String: Receipt].self, from: Data(contentsOf: receipts))
                .filter { $0.value.expiresAt > now }
        }
        let key = call.id.uuidString
        if let previous = journal[key] { return FolderResponse(status: previous.result) }
        guard let filename = call.arguments["filename"]?.stringValue,
              access != nil || Self.validName(filename) else { return FolderResponse(status: .failed) }
        try FileManager.default.createDirectory(at: receipts.deletingLastPathComponent(), withIntermediateDirectories: true)
        journal[key] = Receipt(result: .failed, expiresAt: call.expiresAt)
        try JSONEncoder().encode(journal).write(to: receipts, options: .atomic)
        try Self.withParent(filename, root: root) { dir, name in
            if call.toolName.hasPrefix("device.folder.admin_") {
                try Self.manage(call.arguments, root: root, dir: dir, name: name)
            } else {
                guard let content = call.arguments["content"]?.stringValue, content.unicodeScalars.count <= 65536
                else { throw POSIXError(.EINVAL) }
                let bytes: Data
                switch call.arguments["encoding"] {
                case nil, .string("utf8"): bytes = Data(content.utf8)
                case .string("base64"):
                    guard let decoded = Data(base64Encoded: content) else { throw POSIXError(.EINVAL) }
                    bytes = decoded
                default: throw POSIXError(.EINVAL)
                }
                try Self.install(bytes, named: name, dir: dir)
            }
        }
        journal[key]?.result = .sent
        try JSONEncoder().encode(journal).write(to: receipts, options: .atomic)
        return FolderResponse(status: .sent)
    }

    private static func validName(_ name: String) -> Bool {
        !name.isEmpty && name.utf8.count <= 255 && name.utf8.first != 46 &&
        name.rangeOfCharacter(from: CharacterSet(charactersIn: "/\\:").union(.controlCharacters)) == nil
    }

    private static let directoryFlags = O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC

    private static func openRoot(_ directory: URL) throws -> Int32 {
        let fd = open(directory.path, directoryFlags)
        guard fd >= 0 else { throw POSIXError(.EACCES) }
        return fd
    }

    // Never turn a relative path into an absolute path. Open each component independently.
    private static func withParent<T>(_ path: String, root: Int32,
                                      body: (Int32, String) throws -> T) throws -> T {
        guard path.utf8.count <= 1024 else { throw POSIXError(.ENAMETOOLONG) }
        var parts = path.components(separatedBy: "/")
        guard parts.allSatisfy(validName), let name = parts.popLast() else { throw POSIXError(.EINVAL) }
        var dir = root
        defer { if dir != root { close(dir) } }
        for part in parts {
            let next = openat(dir, part, directoryFlags)
            guard next >= 0 else { throw POSIXError(.EACCES) }
            if dir != root { close(dir) }
            dir = next
        }
        return try body(dir, name)
    }

    private static func readItem(_ args: [String: JSONValue], root: Int32, label: String) throws -> String {
        let offset: Int
        switch args["offset"] {
        case nil: offset = 0
        case .number(let n):
            guard let value = Int(exactly: n), (0...Int(Int32.max)).contains(value) else { throw POSIXError(.EINVAL) }
            offset = value
        default: throw POSIXError(.EINVAL)
        }
        guard let path = args["filename"] else { return try list(root, label: label, offset: offset) }
        guard case .string(let filename) = path else { throw POSIXError(.EINVAL) }
        return try withParent(filename, root: root) { dir, name in
            var info = stat()
            guard fstatat(dir, name, &info, AT_SYMLINK_NOFOLLOW) == 0 else { throw POSIXError(.ENOENT) }
            if info.st_mode & S_IFMT == S_IFDIR {
                let child = openat(dir, name, directoryFlags)
                guard child >= 0 else { throw POSIXError(.EACCES) }
                defer { close(child) }
                return try list(child, label: name, offset: offset)
            }
            guard info.st_mode & S_IFMT == S_IFREG else { throw POSIXError(.EINVAL) }
            let fd = openat(dir, name, O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC)
            guard fd >= 0 else { throw POSIXError(.EACCES) }
            defer { close(fd) }
            guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG, info.st_nlink == 1,
                  offset <= info.st_size else { throw POSIXError(.EACCES) }
            let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: false)
            try handle.seek(toOffset: UInt64(offset))
            if args["encoding"] == .string("base64") {
                return (try handle.read(upToCount: 49152) ?? Data()).base64EncodedString()
            }
            let bytes = try handle.read(upToCount: 65537) ?? Data()
            guard bytes.count <= 65536, !bytes.contains(0), let text = String(data: bytes, encoding: .utf8)
            else { throw POSIXError(.EILSEQ) }
            return text
        }
    }

    private static func list(_ dir: Int32, label: String, offset: Int) throws -> String {
        let copy = dup(dir)
        guard copy >= 0 else { throw POSIXError(.EIO) }
        guard let stream = fdopendir(copy) else { close(copy); throw POSIXError(.EIO) }
        defer { closedir(stream) }
        struct Entry: Encodable { let name: String; let directory: Bool; let bytes: Int64 }
        struct Page: Encodable { let folder: String; let entries: [Entry]; let nextOffset: Int? }
        var entries: [Entry] = []
        var skipped = 0
        var next: Int?
        while true {
            errno = 0
            guard let item = readdir(stream) else {
                if errno != 0 { throw POSIXError(.EIO) }
                break
            }
            let name = withUnsafeBytes(of: item.pointee.d_name) {
                String(decoding: $0.prefix(Int(item.pointee.d_namlen)), as: UTF8.self)
            }
            var info = stat()
            guard validName(name), fstatat(dir, name, &info, AT_SYMLINK_NOFOLLOW) == 0 else { continue }
            let directory = info.st_mode & S_IFMT == S_IFDIR
            guard directory || (info.st_mode & S_IFMT == S_IFREG && info.st_nlink == 1) else { continue }
            if skipped < offset { skipped += 1; continue }
            if entries.count == 100 { next = offset + entries.count; break }
            entries.append(Entry(name: name, directory: directory, bytes: info.st_size))
        }
        let data = try JSONEncoder().encode(Page(folder: label, entries: entries, nextOffset: next))
        return String(decoding: data, as: UTF8.self)
    }

    private static func manage(_ args: [String: JSONValue], root: Int32, dir: Int32, name: String) throws {
        if args["operation"] == .string("mkdir") {
            guard mkdirat(dir, name, 0o700) == 0 else { throw POSIXError(.EACCES) }
            return
        }
        var info = stat()
        guard fstatat(dir, name, &info, AT_SYMLINK_NOFOLLOW) == 0 else { throw POSIXError(.ENOENT) }
        let isDirectory = info.st_mode & S_IFMT == S_IFDIR
        guard isDirectory || info.st_mode & S_IFMT == S_IFREG else { throw POSIXError(.EINVAL) }
        switch args["operation"] {
        case .string("delete"):
            guard unlinkat(dir, name, isDirectory ? AT_REMOVEDIR : 0) == 0 else { throw POSIXError(.EACCES) }
        case .string("move"):
            guard let destination = args["destination"]?.stringValue else { throw POSIXError(.EINVAL) }
            try withParent(destination, root: root) { target, newName in
                guard renameatx_np(dir, name, target, newName, UInt32(RENAME_EXCL)) == 0 else {
                    throw POSIXError(.EACCES)
                }
            }
        default: throw POSIXError(.EINVAL)
        }
    }

    static func install(_ bytes: Data, named filename: String, in directory: URL) throws {
        guard validName(filename) else { throw CocoaError(.fileWriteInvalidFileName) }
        let dir = try openRoot(directory)
        defer { close(dir) }
        try install(bytes, named: filename, dir: dir)
    }

    private static func install(_ bytes: Data, named filename: String, dir: Int32) throws {
        var info = stat()
        if fstatat(dir, filename, &info, AT_SYMLINK_NOFOLLOW) == 0 {
            guard info.st_mode & S_IFMT == S_IFREG else { throw CocoaError(.fileWriteInvalidFileName) }
        } else if errno != ENOENT {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        let temporary = ".veetbot-" + UUID().uuidString
        let fd = openat(dir, temporary, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard fd >= 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
        defer { unlinkat(dir, temporary, 0) }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        try handle.write(contentsOf: bytes)
        try handle.synchronize()
        try handle.close()
        guard renameat(dir, temporary, dir, filename) == 0 else {
            throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
    }
}
#endif
