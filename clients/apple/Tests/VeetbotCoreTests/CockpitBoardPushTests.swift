#if os(macOS)
import AppKit
import Foundation
import Testing
import WebKit

@testable import VeetbotCore

/// SwiftUI asks the board's web view to show the current board on every parent
/// render. The host page keeps the last board it was given, so an unchanged one
/// is not serialized into the page again; a changed one still is.
@MainActor
@Suite(.serialized) struct CockpitBoardPushTests {
    @Test(.enabled(if: CockpitHostedBoardTests.runtimeBuilt, "the runtime is built by npm --prefix cockpit run build"))
    func anUnchangedBoardIsSentToTheHostOnce() async throws {
        let runtime = try CockpitHostedBoardTests.loadRuntime()
        let probe = CockpitHostedBoardTests.probeBundle()
        var files = runtime.files
        files[CockpitHostedBoardTests.digest(probe)] = (probe, "text/javascript; charset=utf-8")
        let served = files
        let snapshot = CockpitSnapshot(
            cursor: 1, runtime: runtime.runtime,
            widgets: [
                CockpitWidget(
                    slug: "probe",
                    revisionID: UUID(uuidString: "00000000-0000-0000-0000-000000000001")!,
                    bundleSHA256: CockpitHostedBoardTests.digest(probe),
                    manifest: ["title": .string("Probe"), "sizes": .array([.string("md")]), "feeds": .array([])],
                    changedAt: Date(timeIntervalSince1970: 1_793_000_001)
                ),
            ]
        )
        let controller = CockpitWebController { digest in
            guard let file = served[digest] else { throw URLError(.fileDoesNotExist) }
            return CockpitAssetData(content: file.0, contentType: file.1)
        }
        var messages: [CockpitHostMessage] = []
        controller.onMessage = { messages.append($0) }
        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 600, height: 400), styleMask: [.titled],
            backing: .buffered, defer: false
        )
        window.isReleasedWhenClosed = false
        window.contentView = controller.webView
        defer { controller.tearDown(); window.close() }

        func show(selected: String?) {
            controller.show(
                runtime: runtime.runtime, allowed: CockpitBoard.allowedAssets(snapshot),
                message: CockpitBoard.hostSnapshot(
                    snapshot, deviceClass: .wide, theme: "light", platform: "mac",
                    offsetMilliseconds: 0, excluded: [], selected: selected
                )
            )
        }
        func applied() async throws -> Int {
            let value = try await controller.webView.callAsyncJavaScript(
                "return window.cockpitApplied", arguments: [:], contentWorld: .page
            )
            return (value as? NSNumber)?.intValue ?? 0
        }
        func loaded() -> Bool {
            messages.contains { if case .loaded("probe", _) = $0 { true } else { false } }
        }

        show(selected: nil)
        for _ in 0..<300 where !loaded() { try await Task.sleep(nanoseconds: 50_000_000) }
        #expect(loaded())
        // Count what native code hands the host from here on.
        _ = try await controller.webView.callAsyncJavaScript(
            """
            window.cockpitApplied = 0;
            const apply = window.cockpitHost.apply;
            window.cockpitHost.apply = function (message) { window.cockpitApplied += 1; return apply(message); };
            """,
            arguments: [:], contentWorld: .page
        )

        show(selected: nil)
        show(selected: nil)
        show(selected: nil)
        try await Task.sleep(nanoseconds: 300_000_000)
        #expect(try await applied() == 0)

        show(selected: "probe")
        for _ in 0..<100 where try await applied() == 0 { try await Task.sleep(nanoseconds: 50_000_000) }
        try await Task.sleep(nanoseconds: 300_000_000)
        #expect(try await applied() == 1)
    }
}
#endif
