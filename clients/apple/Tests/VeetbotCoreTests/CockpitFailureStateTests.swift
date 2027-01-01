import Foundation
import Testing

@testable import VeetbotCore

/// The board after a write the server refused, and a board the owner may not
/// read (docs/plan/cockpit.md, `CockpitViewModel`: layouts are saved by
/// compare-and-set, and a server without the routes or without the scope shows
/// the unavailable state instead of streaming).
@MainActor
@Suite(.serialized) struct CockpitFailureStateTests {
    private typealias FakeClient = CockpitViewModelTests.FakeClient

    private static let now = Date(timeIntervalSince1970: 1_793_000_000)

    private static func placedBoard() -> CockpitSnapshot {
        let weather = CockpitWidget(
            slug: "weather", revisionID: UUID(uuidString: "00000000-0000-0000-0000-000000000001")!,
            bundleSHA256: String(repeating: "d", count: 64),
            manifest: ["title": .string("Weather"), "sizes": .array([.string("md")])], changedAt: now
        )
        return CockpitSnapshot(
            cursor: 41, runtime: nil, widgets: [weather],
            layouts: [.wide: CockpitLayout(revision: 3, placements: [CockpitPlacement(slug: "weather", size: "md")])]
        )
    }

    private func visibleBoard(_ client: FakeClient, toasts: ToastCenter) async -> CockpitViewModel {
        client.queueSnapshot(.success(Self.placedBoard()))
        client.queueStream([])
        let board = CockpitViewModel(
            makeClient: { client }, now: { Self.now }, sleep: { _ in await Task.yield() }
        )
        board.toasts = toasts
        board.setVisible(true)
        await eventually { board.snapshot != nil }
        return board
    }

    private func eventually(_ condition: @MainActor () -> Bool) async {
        for _ in 0..<2000 where !condition() { try? await Task.sleep(nanoseconds: 1_000_000) }
        #expect(condition())
    }

    private func heldToasts() -> ToastCenter {
        ToastCenter(sleep: { _ in try await Task.sleep(nanoseconds: .max) })
    }

    /// A refused removal changed nothing, so it must not look as if it worked:
    /// no confirmation, the details stay open, the board keeps the widget and
    /// the revision the next save compares against is still the server's.
    @Test
    func aRefusedRemovalKeepsTheWidgetItsDetailsAndTheLayoutRevision() async {
        let client = FakeClient()
        let toasts = heldToasts()
        let board = await visibleBoard(client, toasts: toasts)
        await board.openDetail("weather")
        client.failLayout = true

        await board.removeFromScreen("weather", deviceClass: .wide)

        #expect(toasts.current == nil)
        #expect(board.selectedSlug == "weather")
        #expect(board.errorMessage == "The layout changed on another device.")
        #expect(!board.isSaving)
        #expect(board.snapshot?.layouts[.wide]?.revision == 3)
        #expect(board.snapshot?.layouts[.wide]?.placements.map(\.slug) == ["weather"])

        // The next attempt still compares against the server's revision.
        client.failLayout = false
        await board.removeFromScreen("weather", deviceClass: .wide)
        #expect(client.calls.filter { $0.hasPrefix("layout") } == ["layout wide [] after 3", "layout wide [] after 3"])
        #expect(toasts.current?.text == "Removed Weather from this screen")
        #expect(board.errorMessage == nil)
        board.setVisible(false)
    }

    /// An Undo the server refuses restores nothing and must not claim it did.
    @Test
    func anUndoTheServerRefusesDoesNotClaimTheWidgetIsBack() async {
        let client = FakeClient()
        let toasts = heldToasts()
        let board = await visibleBoard(client, toasts: toasts)
        await board.removeFromScreen("weather", deviceClass: .wide)
        #expect(toasts.current?.undo != nil)
        client.failLayout = true

        await toasts.performUndo()

        #expect(toasts.current == nil, "A refused undo shows no \"is back\" confirmation")
        #expect(board.errorMessage == "The layout changed on another device.")
        #expect(board.snapshot?.layouts[.wide]?.placements.isEmpty == true)
        #expect(board.snapshot?.layouts[.wide]?.revision == 4)
        board.setVisible(false)
    }

    @Test
    func aRefusedArrangementReturnsNothingAndSaysWhy() async {
        let client = FakeClient()
        let board = await visibleBoard(client, toasts: heldToasts())
        client.failLayout = true

        let saved = await board.saveLayout(.wide, placements: [])

        #expect(saved == nil)
        #expect(board.errorMessage == "The layout changed on another device.")
        #expect(board.snapshot?.layouts[.wide]?.revision == 3)
        // Leaving the detail panel is what clears the board's last message.
        board.closeDetail()
        #expect(board.errorMessage == nil)
        board.setVisible(false)
    }

    /// A token without the Cockpit scope is answered 403: the mode shows its
    /// unavailable state and holds no stream, exactly as for a missing route.
    @Test
    func aBoardTheOwnerMayNotReadIsUnavailableAndNothingStreams() async {
        let client = FakeClient()
        client.queueSnapshot(.failure(HTTPTransportError.authorizationDenied(
            APIError(code: .authorizationError, message: "Missing scope", requestID: "r", statusCode: 403)
        )))
        let sleeps = CockpitViewModelTests.Sleeps()
        let board = CockpitViewModel(
            makeClient: { client }, now: { Self.now },
            sleep: { seconds in sleeps.record(seconds); await Task.yield() }
        )

        board.setVisible(true)
        await eventually { board.availability == .unavailable }

        #expect(board.connection == .idle)
        #expect(board.snapshot == nil)
        #expect(client.openedAfter.isEmpty)
        #expect(sleeps.delays.isEmpty, "A refusal is not retried")
        board.setVisible(false)
    }

    @Test
    func withoutAConnectionThereIsNoBoardAndNoWriteIsAttempted() async {
        let board = CockpitViewModel(makeClient: { nil }, now: { Self.now }, sleep: { _ in await Task.yield() })

        board.setVisible(true)
        await eventually { board.availability == .unavailable }

        let saved = await board.saveLayout(.wide, placements: [])
        #expect(saved == nil)
        #expect(board.snapshot == nil)
        do {
            _ = try await board.asset(String(repeating: "a", count: 64))
            Issue.record("an asset cannot be fetched without a connection")
        } catch let error as URLError {
            #expect(error.code == .userAuthenticationRequired)
        } catch {
            Issue.record("unexpected error: \(error)")
        }
        board.setVisible(false)
    }

    /// A first load that fails for a reason other than a refusal keeps trying
    /// with backoff and shows the board once the server answers.
    @Test
    func aFirstLoadThatFailsKeepsTryingAndShowsTheBoardWhenTheServerAnswers() async {
        let client = FakeClient()
        client.queueSnapshot(.failure(URLError(.notConnectedToInternet)))
        client.queueSnapshot(.failure(URLError(.timedOut)))
        client.queueSnapshot(.success(Self.placedBoard()))
        client.queueStream([])
        let sleeps = CockpitViewModelTests.Sleeps()
        let board = CockpitViewModel(
            makeClient: { client }, now: { Self.now },
            sleep: { seconds in sleeps.record(seconds); await Task.yield() }
        )

        board.setVisible(true)
        await eventually { board.connection == .live }

        #expect(board.availability == .available)
        #expect(board.snapshot?.cursor == 41)
        #expect(sleeps.delays == [1, 2])
        #expect(client.openedAfter == [41])
        board.setVisible(false)
    }
}
