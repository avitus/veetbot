#if os(macOS)
import Foundation
import Testing
@testable import VeetbotCore

@Suite struct WritableFolderTests {
    @Test func settingsOfferFolderAccessOnThisMac() {
        #expect(ConnectionSettingsSection.visibleCases.map(\.title).contains("Folder access"))
    }
    @Test func writesAndReplacesWithoutFollowingLinksOrEscaping() throws {
        let root = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
        let folder = root.appending(path: "chosen")
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let file = folder.appending(path: "report.txt")
        try WritableFolder.install(Data("first".utf8), named: file.lastPathComponent, in: folder)
        #expect(try String(contentsOf: file, encoding: .utf8) == "first")
        let outside = root.appending(path: "outside")
        try FileManager.default.linkItem(at: file, to: outside)
        try WritableFolder.install(Data("new".utf8), named: file.lastPathComponent, in: folder)
        #expect(try String(contentsOf: file, encoding: .utf8) == "new")
        try FileManager.default.createSymbolicLink(at: folder.appending(path: "link"), withDestinationURL: outside)
        for name in ["link", "../outside", "/outside", ".hidden", "sub/file", ""] {
            #expect(throws: (any Error).self) {
                try WritableFolder.install(Data(), named: name, in: folder)
            }
        }
        #expect(try String(contentsOf: outside, encoding: .utf8) == "first")
    }

    @Test func aReplayedInvocationPreservesLaterOwnerEdits() throws {
        let root = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
        let directory = root.appending(path: "chosen")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let suite = UUID().uuidString
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let grant = try WritableFolder.select(directory, account: "owner", defaults: defaults)
        let receipts = root.appending(path: "state/receipts.json")
        let call = DeviceInvocationView(id: UUID(), toolName: grant.capability, arguments: [
            "filename": .string("report.bin"), "encoding": .string("base64"), "content": .string("AP8=")
        ], createdAt: Date(), expiresAt: Date().addingTimeInterval(60))
        #expect(try grant.apply(call, receipts: receipts) == .sent)
        let file = directory.appending(path: "report.bin")
        #expect(try Data(contentsOf: file) == Data([0, 255]))
        try Data("edited".utf8).write(to: file)
        #expect(try grant.apply(call, receipts: receipts) == .sent)
        #expect(try Data(contentsOf: file) == Data("edited".utf8))
        #expect(try grant.apply(call, receipts: receipts, now: call.expiresAt) == .expired)
        let replacement = try WritableFolder.select(directory, account: "owner", defaults: defaults)
        #expect(try replacement.apply(call, receipts: receipts) == .failed)
    }

    @Test func replacementAndRemovalInvalidateThePreviousGrant() throws {
        let name = UUID().uuidString
        let defaults = try #require(UserDefaults(suiteName: name))
        defer { defaults.removePersistentDomain(forName: name) }
        let directory = FileManager.default.temporaryDirectory
        let first = try WritableFolder.select(directory, account: "owner", defaults: defaults)
        #expect(WritableFolder.load(for: "other", defaults: defaults) == nil)
        let second = try WritableFolder.select(directory, account: "owner", defaults: defaults)
        #expect(first.capability != second.capability)
        #expect(WritableFolder.load(for: "owner", defaults: defaults)?.capability == second.capability)
        WritableFolder.remove(defaults: defaults)
        #expect(WritableFolder.load(for: "owner", defaults: defaults) == nil)
    }

    @Test func folderLevelsConstrainCallsAndRotateIndependently() throws {
        let root = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
        let fm = FileManager.default
        let a = root.appending(path: "a")
        let b = root.appending(path: "b")
        for url in [a, b] { try fm.createDirectory(at: url, withIntermediateDirectories: true) }
        defer { try? fm.removeItem(at: root) }
        let suite = UUID().uuidString
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let old = try WritableFolder.select(a, account: "owner", defaults: defaults)
        // The previous release stored a single grant without an access field.
        defaults.set(try JSONEncoder().encode(old), forKey: "veetbot.mac.writableFolder")
        #expect(WritableFolder.load(for: "owner", defaults: defaults)?.capabilities == [old.capability])
        let read = try WritableFolder.add(b, access: .read, account: "owner", defaults: defaults)
        #expect(WritableFolder.all(for: "owner", defaults: defaults).count == 2)
        #expect(WritableFolder.all(for: "other", defaults: defaults).isEmpty)
        let receipts = root.appending(path: "journal")
        let expiry = Date().addingTimeInterval(120)
        func call(_ tool: String, _ args: [String: String]) -> DeviceInvocationView {
            DeviceInvocationView(id: UUID(), toolName: tool, arguments: args.mapValues { .string($0) },
                                 createdAt: Date(), expiresAt: expiry)
        }
        let file = b.appending(path: "note")
        try Data("Hello".utf8).write(to: file)
        let open = call(read.capability, ["filename": "note"])
        #expect(try read.perform(open, receipts: receipts).output == "Hello")
        #expect(try read.perform(call(read.capability, [:]), receipts: receipts).output?.contains("note") == true)
        let forged = read.capability.replacingOccurrences(of: ".read_", with: ".save_")
        #expect(try read.perform(call(forged, ["filename": "note", "content": "No"]), receipts: receipts).status == .failed)
        try read.change(to: .write, defaults: defaults)
        let write = try #require(WritableFolder.all(for: "owner", defaults: defaults).last)
        #expect(try write.perform(open, receipts: receipts).status == .failed)
        #expect(write.capabilities.count == 2)
        #expect(try write.perform(call(write.capabilities[1], ["filename": "note", "content": "New"]), receipts: receipts).status == .sent)
        let forgedAdmin = write.capability.replacingOccurrences(of: ".read_", with: ".admin_")
        let denied = call(forgedAdmin, ["operation": "delete", "filename": "note"])
        #expect(try write.perform(denied, receipts: receipts).status == .failed)
        try write.change(to: .admin, defaults: defaults)
        let admin = try #require(WritableFolder.all(for: "owner", defaults: defaults).last)
        let manage = try #require(admin.capabilities.last)
        #expect(try admin.perform(call(manage, ["operation": "mkdir", "filename": "sub"]), receipts: receipts).status == .sent)
        #expect(try admin.perform(call(manage, ["operation": "move", "filename": "note", "destination": "sub/new"]), receipts: receipts).status == .sent)
        #expect(try admin.perform(call(admin.capability, ["filename": "sub/new"]), receipts: receipts).output == "New")
        let nonempty = call(manage, ["operation": "delete", "filename": "sub"])
        #expect((try? admin.perform(nonempty, receipts: receipts).status) != .sent)
        let nested = call(admin.capabilities[1], ["filename": "sub/other", "content": "Keep"])
        #expect(try admin.perform(nested, receipts: receipts).status == .sent)
        let collision = call(manage, ["operation": "move", "filename": "sub/new", "destination": "sub/other"])
        #expect((try? admin.perform(collision, receipts: receipts).status) != .sent)
        #expect(try String(contentsOf: b.appending(path: "sub/other"), encoding: .utf8) == "Keep")
        let delete = call(manage, ["operation": "delete", "filename": "sub/new"])
        #expect(try admin.perform(delete, receipts: receipts).status == .sent)
        let moved = b.appending(path: "sub/new")
        #expect(!fm.fileExists(atPath: moved.path))
        try Data("Later".utf8).write(to: moved)
        #expect(try admin.perform(delete, receipts: receipts).status == .sent)
        #expect(fm.fileExists(atPath: moved.path))
        try fm.createSymbolicLink(at: b.appending(path: "link"), withDestinationURL: a)
        try Data("Secret".utf8).write(to: a.appending(path: "secret"))
        try fm.linkItem(at: a.appending(path: "secret"), to: b.appending(path: "hard"))
        for name in ["../a/secret", "link/secret", "hard", "sub/../../a/secret", "/etc/passwd", ".hidden"] {
            #expect((try? admin.perform(call(admin.capability, ["filename": name]), receipts: receipts).output) == nil)
        }
        #expect((try? admin.perform(call(manage, ["operation": "delete", "filename": "link/secret"]), receipts: receipts).status) != .sent)
        let linkWrite = call(admin.capabilities[1], ["filename": "link/secret", "content": "No"])
        #expect((try? admin.perform(linkWrite, receipts: receipts).status) != .sent)
        #expect(try String(contentsOf: a.appending(path: "secret"), encoding: .utf8) == "Secret")
        try admin.change(to: .read, defaults: defaults)
        let downgraded = try #require(WritableFolder.all(for: "owner", defaults: defaults).last)
        #expect(try downgraded.perform(delete, receipts: receipts).status == .failed)
        try WritableFolder.remove(downgraded, defaults: defaults)
        #expect(WritableFolder.all(for: "owner", defaults: defaults).map(\.capability) == [old.capability])
    }
}
#endif
