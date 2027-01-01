import Foundation
import Testing

@testable import VeetbotCore

/// While a deploy restarts the API, the proxy answers a reconnecting run
/// stream with its own 502, 503 or 504 page. That is an interruption to wait
/// out, as the keyed requests do, not the API refusing the run.
@Suite struct StreamRestartReconnectTests {
    private static let runID = UUID(uuidString: "6a1c3f0e-2b4d-4c8e-9f10-0000000000b1")!
    private static let route = "GET /v1/runs/\(runID.uuidString)/events"
    private static let proxyPage = "<html><body><h1>502 Bad Gateway</h1></body></html>"
    private static let terminal = "id: 7\nevent: run.completed\ndata: {\"sequence\":7}\n\n"

    private final class Waits: @unchecked Sendable {
        private let lock = NSLock()
        private var values: [UInt64] = []
        var all: [UInt64] { lock.withLock { values } }
        func record(_ nanoseconds: UInt64) { lock.withLock { values.append(nanoseconds) } }
    }

    private final class Counter: @unchecked Sendable {
        private let lock = NSLock()
        private var value = 0
        func next() -> Int { lock.withLock { value += 1; return value } }
    }

    @Test
    func aProxyRestartPageIsWaitedOutAndTheRunIsFollowedToItsEnd() async throws {
        let attempts = Counter()
        let server = RecoveryServer { _ in
            attempts.next() <= 2 ? (502, Self.proxyPage) : (200, Self.terminal)
        }
        let stream = ReconnectingEventStream(reader: SSEReader(transport: try server.transport()))

        var events: [String] = []
        for try await frame in stream.frames(runID: Self.runID) { events.append(frame.event) }

        #expect(events == ["run.completed"])
        #expect(server.requestCount(Self.route) == 3)
    }

    @Test
    func restartPagesOutlastingTheWindowEndTheStreamWithTheReconnectError() async throws {
        let server = RecoveryServer { _ in (503, Self.proxyPage) }
        let waits = Waits()
        let stream = ReconnectingEventStream(
            reader: SSEReader(transport: try server.transport()),
            restartWindow: 1,
            sleep: { waits.record($0) }
        )

        do {
            for try await _ in stream.frames(runID: Self.runID) {}
            Issue.record("A server that never returns must end the stream with an error")
        } catch ReconnectingEventStreamError.reconnectLimitExceeded(let lastError) {
            #expect(lastError == "The server is restarting or cannot be reached.")
        } catch {
            Issue.record("unexpected error: \(error)")
        }
        // 0.25 s and 0.5 s fit in the one-second window; the next second does not.
        #expect(waits.all == [250_000_000, 500_000_000])
        #expect(server.requestCount(Self.route) == 3)
    }

    @Test
    func theAPIsOwnErrorStillEndsTheStreamAtOnce() async throws {
        let server = RecoveryServer { _ in
            (503, RecoveryServer.envelope(code: "internal_error", message: "The run store is unavailable."))
        }
        let stream = ReconnectingEventStream(reader: SSEReader(transport: try server.transport()))

        do {
            for try await _ in stream.frames(runID: Self.runID) {}
            Issue.record("The API's own refusal must end the stream")
        } catch HTTPTransportError.api(let apiError) {
            #expect(apiError.message == "The run store is unavailable.")
            #expect(apiError.statusCode == 503)
        } catch {
            Issue.record("unexpected error: \(error)")
        }
        #expect(server.requestCount(Self.route) == 1)
    }
}
