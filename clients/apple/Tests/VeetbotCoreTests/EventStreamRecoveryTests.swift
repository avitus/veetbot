import Foundation
import Testing

@testable import VeetbotCore

/// What the run stream does when a connection ends early, overflows, is
/// refused or keeps failing (docs/plan/http-api-and-streaming.md, "Replay and
/// reconnection"): resume after the last durable event, never deliver the
/// overflow control frame, stop at once on a refusal the owner must act on,
/// and give up after a bounded number of reconnects that made no progress.
@Suite(.serialized) struct EventStreamRecoveryTests {
    private static let runID = UUID(uuidString: "6a1c3f0e-2b4d-4c8e-9f10-0000000000b7")!
    private static let route = "GET veetbot.test /v1/runs/\(runID.uuidString)/events"

    /// The `Last-Event-ID` each connection asked to resume from, in order.
    private final class Connections: @unchecked Sendable {
        private let lock = NSLock()
        private var resumePoints: [String?] = []

        var lastEventIDs: [String?] { lock.withLock { resumePoints } }

        /// Records one connection and returns its one-based number.
        func open(_ request: URLRequest) -> Int {
            lock.withLock {
                resumePoints.append(request.value(forHTTPHeaderField: "Last-Event-ID"))
                return resumePoints.count
            }
        }
    }

    private static func frame(_ sequence: Int, _ event: String = "tool.call.completed") -> String {
        "id: \(sequence)\nevent: \(event)\ndata: {\"sequence\":\(sequence)}\n\n"
    }

    private func makeStream(
        maximumConsecutiveReconnects: Int = 8,
        maximumTotalReconnects: Int = 32,
        answer: @escaping @Sendable (Int) throws -> (Int, String)
    ) throws -> (ReconnectingEventStream, Connections) {
        let connections = Connections()
        let server = DeviceFlowServer { request in
            try answer(connections.open(request))
        }
        let transport = HTTPTransport(
            configuration: try ConnectionConfiguration(baseURLString: "https://veetbot.test"),
            bearerToken: "valid",
            session: URLSession(configuration: server.configuration(base: .ephemeral))
        )
        let stream = ReconnectingEventStream(
            reader: SSEReader(transport: transport),
            maximumConsecutiveReconnects: maximumConsecutiveReconnects,
            maximumTotalReconnects: maximumTotalReconnects
        )
        return (stream, connections)
    }

    private func collect(
        _ stream: ReconnectingEventStream, startingAfter: Int? = nil
    ) async throws -> [SSEFrame] {
        var frames: [SSEFrame] = []
        for try await frame in stream.frames(runID: Self.runID, startingAfter: startingAfter) {
            frames.append(frame)
        }
        return frames
    }

    @Test
    func aStreamClosedBeforeItsTerminalEventResumesAfterTheLastDurableEvent() async throws {
        let (stream, connections) = try makeStream { connection in
            connection == 1
                ? (200, Self.frame(6) + Self.frame(7))
                : (200, Self.frame(8, "run.completed"))
        }

        let frames = try await collect(stream, startingAfter: 5)

        #expect(frames.map(\.id) == [6, 7, 8])
        #expect(connections.lastEventIDs == ["5", "7"])
    }

    /// The overflow frame is the server's instruction to reconnect, not an
    /// event of the run: it is never delivered, and the resume point is the
    /// later of the client's own position and the server's watermark.
    @Test(arguments: [(9, "9"), (1, "2")])
    func anOverflowIsSwallowedAndResumesFromTheLaterPosition(
        watermark: Int, resumesAfter: String
    ) async throws {
        let (stream, connections) = try makeStream { connection in
            connection == 1
                ? (
                    200,
                    Self.frame(2)
                        + "event: stream.overflow\ndata: {\"last_sequence\":\(watermark)}\n\n"
                        + Self.frame(3)
                )
                : (200, Self.frame(10, "run.completed"))
        }

        let frames = try await collect(stream)

        #expect(frames.map(\.event) == ["tool.call.completed", "run.completed"])
        #expect(frames.map(\.id) == [2, 10])
        #expect(connections.lastEventIDs == [nil, resumesAfter])
    }

    /// A frame the client cannot parse costs one reconnect, not the run: the
    /// events before it were delivered and the stream resumes after them.
    @Test
    func aMalformedFrameReconnectsAfterTheEventsAlreadyDelivered() async throws {
        let (stream, connections) = try makeStream { connection in
            connection == 1
                ? (200, Self.frame(1) + "id: 2\nevent: tool.call.completed\ndata: not json\n\n")
                : (200, Self.frame(2) + Self.frame(3, "run.completed"))
        }

        let frames = try await collect(stream)

        #expect(frames.map(\.id) == [1, 2, 3])
        #expect(connections.lastEventIDs == [nil, "1"])
    }

    @Test
    func aDroppedConnectionReconnectsFromTheSamePosition() async throws {
        let (stream, connections) = try makeStream { connection in
            if connection == 1 { throw URLError(.networkConnectionLost) }
            return (200, Self.frame(4, "run.completed"))
        }

        let frames = try await collect(stream, startingAfter: 3)

        #expect(frames.map(\.id) == [4])
        #expect(connections.lastEventIDs == ["3", "3"])
    }

    /// Reconnecting cannot repair a refusal, so the stream ends on the first one
    /// with the server's own error.
    @Test(arguments: [401, 403, 404])
    func aRefusalEndsTheStreamWithoutReconnecting(status: Int) async throws {
        let (stream, connections) = try makeStream { _ in
            (
                status,
                #"{"error":{"code":"not_found","message":"refused by the server","details":{},"request_id":"stream-refused"}}"#
            )
        }

        do {
            _ = try await collect(stream)
            Issue.record("a refused stream must not finish normally")
        } catch let error as HTTPTransportError {
            switch (status, error) {
            case (401, .reauthenticationRequired(let api)),
                (403, .authorizationDenied(let api)),
                (404, .api(let api)):
                #expect(api.statusCode == status)
                #expect(api.message == "refused by the server")
                #expect(api.requestID == "stream-refused")
            default:
                Issue.record("status \(status) surfaced as \(error)")
            }
        }
        #expect(connections.lastEventIDs.count == 1)
    }

    /// A stream that keeps closing with nothing new is abandoned after the
    /// consecutive bound, and the error says what the last attempt saw.
    @Test
    func reconnectsThatMakeNoProgressStopAtTheConsecutiveLimit() async throws {
        let (stream, connections) = try makeStream(maximumConsecutiveReconnects: 1) { _ in
            (200, ": heartbeat\n\n")
        }

        do {
            _ = try await collect(stream)
            Issue.record("a stream that never ends must not finish normally")
        } catch ReconnectingEventStreamError.reconnectLimitExceeded(let lastError) {
            #expect(lastError == "The server closed the stream before a terminal event.")
        }
        // The first connection plus the one reconnect the bound allows.
        #expect(connections.lastEventIDs == [nil, nil])
    }

    /// Progress resets the consecutive count, so a long run over a flaky link
    /// is not abandoned while each connection delivers something new.
    @Test
    func reconnectsThatDeliverNewEventsDoNotCountTowardTheConsecutiveLimit() async throws {
        let (stream, connections) = try makeStream(maximumConsecutiveReconnects: 1) { connection in
            connection < 4
                ? (200, Self.frame(connection))
                : (200, Self.frame(4, "run.completed"))
        }

        let frames = try await collect(stream)

        #expect(frames.map(\.id) == [1, 2, 3, 4])
        #expect(connections.lastEventIDs == [nil, "1", "2", "3"])
    }

    /// The total bound still ends a stream that makes progress one event at a time.
    @Test
    func theTotalReconnectLimitBoundsEvenAStreamThatMakesProgress() async throws {
        let (stream, connections) = try makeStream(maximumTotalReconnects: 1) { connection in
            (200, Self.frame(connection))
        }

        var delivered: [Int] = []
        do {
            for try await frame in stream.frames(runID: Self.runID) {
                if let id = frame.id { delivered.append(id) }
            }
            Issue.record("a stream without a terminal event must not finish normally")
        } catch ReconnectingEventStreamError.reconnectLimitExceeded {
            // Expected: the second reconnect is one more than the total allows.
        }
        #expect(delivered == [1, 2])
        #expect(connections.lastEventIDs == [nil, "1"])
    }
}

/// Malformed stream input. Each of these errors ends one connection and is the
/// text the owner reads if reconnecting then runs out.
@Suite struct SSEMalformedInputTests {
    /// The stream error `body` ends with, by name; nil when it does not throw one.
    private func failure(_ body: () throws -> Void) -> String? {
        do {
            try body()
            return nil
        } catch let error as SSEReaderError {
            switch error {
            case .invalidHTTPResponse: return "invalidHTTPResponse"
            case .invalidID(let value): return "invalidID(\(value))"
            case .missingEvent: return "missingEvent"
            case .invalidData: return "invalidData"
            case .frameTooLarge: return "frameTooLarge"
            }
        } catch {
            return "other: \(error)"
        }
    }

    private func parse(_ lines: [String]) throws -> [SSEFrame] {
        var parser = SSEFrameParser()
        var frames: [SSEFrame] = []
        for line in lines {
            if let frame = try parser.consume(line: line) { frames.append(frame) }
        }
        if let frame = try parser.finishAtEOF() { frames.append(frame) }
        return frames
    }

    @Test(arguments: [
        ["id: 1", "data: {}", ""],
        ["id: 1", "event:", "data: {}", ""],
    ])
    func aFrameWithoutAnEventNameIsRefused(lines: [String]) {
        let outcome = failure {
            _ = try parse(lines)
        }
        #expect(outcome == "missingEvent")
    }

    @Test(arguments: [
        ["event: run.queued", "data: not json", ""],
        ["event: run.queued", "data: [1,2]", ""],
        ["event: run.queued", "data: \"text\"", ""],
        ["event: run.queued", ""],
    ])
    func dataThatIsNotAJSONObjectIsRefused(lines: [String]) {
        let outcome = failure {
            _ = try parse(lines)
        }
        #expect(outcome == "invalidData")
    }

    @Test
    func aNegativeIdentifierIsRefused() {
        let outcome = failure {
            _ = try parse(["id: -4", "event: run.queued", "data: {}", ""])
        }
        #expect(outcome == "invalidID(-4)")
    }

    @Test
    func dataSplitAcrossLinesIsJoinedBeforeDecoding() throws {
        let parsed = try parse([
            "event: tool.call.completed", "data: {\"call_id\":", "data: \"c-1\"}", "",
        ])

        #expect(parsed.count == 1)
        #expect(parsed.first?.data["call_id"] == .string("c-1"))
    }

    /// A server that closes right after the last field line still delivered that frame.
    @Test
    func aFinalFrameWithoutItsBlankLineIsDeliveredAtTheEndOfTheStream() throws {
        let parsed = try parse(["id: 9", "event: run.completed", "data: {}"])

        #expect(parsed.map(\.id) == [9])
        #expect(parsed.first?.isTerminal == true)
    }

    @Test
    func unknownFieldsAndARetryHintAreIgnored() throws {
        let parsed = try parse(["retry: 1000", "future: value", "event: run.queued", "data: {}", ""])

        #expect(parsed.map(\.event) == ["run.queued"])
        #expect(parsed.first?.id == nil)
    }

    @Test
    func aFrameOverTheLimitIsRefusedAndTheLimitIsPerFrame() throws {
        var parser = SSEFrameParser(maximumFrameBytes: 48)
        #expect(try parser.consume(line: "event: run.queued") == nil)
        let outcome = failure {
            _ = try parser.consume(line: "data: {\"padding\":\"\(String(repeating: "x", count: 64))\"}")
        }
        #expect(outcome == "frameTooLarge")

        var next = SSEFrameParser(maximumFrameBytes: 48)
        _ = try next.consume(line: "event: run.queued")
        _ = try next.consume(line: "data: {}")
        #expect(try next.consume(line: "")?.event == "run.queued")
        // The budget is per frame: a second frame of the same size still fits.
        _ = try next.consume(line: "event: run.queued")
        _ = try next.consume(line: "data: {}")
        #expect(try next.consume(line: "")?.event == "run.queued")
    }

    @Test
    func aLineOverTheLimitIsRefusedBeforeItEnds() {
        var decoder = SSEByteLineDecoder(maximumLineBytes: 8)
        let outcome = failure {
            for byte in Array("data: 123456789".utf8) {
                _ = try decoder.consume(byte: byte)
            }
        }
        #expect(outcome == "frameTooLarge")
    }

    @Test
    func aLineThatIsNotUTF8IsRefused() {
        var decoder = SSEByteLineDecoder()
        let outcome = failure {
            for byte in [0x64, 0xFF, 0xFE, 0x0A] as [UInt8] {
                _ = try decoder.consume(byte: byte)
            }
        }
        #expect(outcome == "invalidData")
    }
}

/// How the transport reports a failed request: what every screen shows when the
/// owner is offline or a proxy answers for the API.
@Suite(.serialized) struct TransportFailureClassificationTests {
    private final class Attempts: @unchecked Sendable {
        private let lock = NSLock()
        private var attempts = 0
        private var slept: [UInt64] = []

        var count: Int { lock.withLock { attempts } }
        var delays: [UInt64] { lock.withLock { slept } }

        func next() -> Int {
            lock.withLock {
                attempts += 1
                return attempts
            }
        }

        var sleep: @Sendable (UInt64) async throws -> Void {
            { [self] delay in lock.withLock { slept.append(delay) } }
        }
    }

    private struct Probe: Decodable { let ok: Bool }

    private func makeTransport(
        _ attempts: Attempts, answer: @escaping @Sendable (Int) throws -> (Int, String)
    ) throws -> HTTPTransport {
        let server = DeviceFlowServer { _ in try answer(attempts.next()) }
        return HTTPTransport(
            configuration: try ConnectionConfiguration(baseURLString: "https://veetbot.test"),
            bearerToken: "valid",
            session: URLSession(configuration: server.configuration(base: .ephemeral)),
            sleep: attempts.sleep
        )
    }

    private func probe(retryAttempts: Int = 1) -> TransportRequest {
        TransportRequest(method: .get, path: "/v1/probe", retryAttempts: retryAttempts)
    }

    @Test
    func anErrorPageWithoutTheEnvelopeIsReportedByItsStatus() async throws {
        let attempts = Attempts()
        let transport = try makeTransport(attempts) { _ in (502, "<html>Bad Gateway</html>") }

        do {
            _ = try await transport.send(probe(), as: Probe.self)
            Issue.record("a proxy error page is not a response")
        } catch HTTPTransportError.api(let error) {
            #expect(error.code == .unknown("http_502"))
            #expect(error.statusCode == 502)
            #expect(error.requestID == "unknown")
            #expect(!error.message.isEmpty)
            #expect(!error.message.contains("<html>"))
        }
        #expect(attempts.count == 1)
    }

    @Test
    func aLostConnectionIsRetriedWithinTheAttemptBoundAndThenReported() async throws {
        let attempts = Attempts()
        let transport = try makeTransport(attempts) { _ in throw URLError(.networkConnectionLost) }

        do {
            _ = try await transport.send(probe(retryAttempts: 3), as: Probe.self)
            Issue.record("a connection that never succeeds must fail")
        } catch HTTPTransportError.connection(let error) {
            #expect(error.code == .networkConnectionLost)
        }
        #expect(attempts.count == 3)
        #expect(attempts.delays == [250_000_000, 500_000_000])
    }

    @Test
    func aLostConnectionThatRecoversWithinTheBoundSucceeds() async throws {
        let attempts = Attempts()
        let transport = try makeTransport(attempts) { attempt in
            if attempt == 1 { throw URLError(.notConnectedToInternet) }
            return (200, #"{"ok":true}"#)
        }

        let response = try await transport.send(probe(retryAttempts: 2), as: Probe.self)

        #expect(response.ok)
        #expect(attempts.count == 2)
    }

    /// A failure another attempt cannot repair is reported at once, however
    /// many attempts the request allows.
    @Test
    func aFailureThatRetryingCannotRepairIsReportedAfterOneAttempt() async throws {
        let attempts = Attempts()
        let transport = try makeTransport(attempts) { _ in throw URLError(.secureConnectionFailed) }

        do {
            _ = try await transport.send(probe(retryAttempts: 3), as: Probe.self)
            Issue.record("a refused TLS connection must fail")
        } catch HTTPTransportError.connection(let error) {
            #expect(error.code == .secureConnectionFailed)
        }
        #expect(attempts.count == 1)
        #expect(attempts.delays.isEmpty)
    }

    @Test
    func aSuccessWhoseBodyDoesNotDecodeIsADecodingFailureNotAConnectionOne() async throws {
        let attempts = Attempts()
        let transport = try makeTransport(attempts) { _ in (200, #"{"unexpected":1}"#) }

        await #expect(throws: DecodingError.self) {
            _ = try await transport.send(self.probe(retryAttempts: 3), as: Probe.self)
        }
        #expect(attempts.count == 1)
    }

    private func response(retryAfter: String?) throws -> HTTPURLResponse {
        try #require(
            HTTPURLResponse(
                url: URL(string: "https://veetbot.test")!,
                statusCode: 503,
                httpVersion: "HTTP/1.1",
                headerFields: retryAfter.map { ["Retry-After": $0] }
            )
        )
    }

    @Test(arguments: [("7", 7.0), ("0.5", 0.5), ("60", 60.0), ("61", 60.0), ("86400", 60.0)])
    func aNumericRetryAfterIsHonoredUpToOneMinute(value: String, seconds: Double) throws {
        #expect(
            HTTPTransport.retryDelayNanoseconds(response: try response(retryAfter: value), attempt: 1)
                == UInt64(seconds * 1_000_000_000)
        )
    }

    @Test(arguments: [nil, "soon", "-5", ""] as [String?])
    func aMissingOrUnusableRetryAfterBacksOffFromAQuarterSecondToTwoSeconds(value: String?) throws {
        let response = try response(retryAfter: value)

        #expect(
            (1...6).map { HTTPTransport.retryDelayNanoseconds(response: response, attempt: $0) }
                == [250_000_000, 500_000_000, 1_000_000_000, 2_000_000_000, 2_000_000_000, 2_000_000_000]
        )
    }

    @Test
    func aRetryAfterDateIsBoundedAndAPastDateMeansNow() throws {
        let response = try response(retryAfter: "Sun, 06 Nov 1994 08:49:37 GMT")
        let formatter = ISO8601DateFormatter()
        let tenMinutesEarlier = try #require(formatter.date(from: "1994-11-06T08:39:37Z"))
        let later = try #require(formatter.date(from: "1994-11-06T09:00:00Z"))

        #expect(
            HTTPTransport.retryDelayNanoseconds(response: response, attempt: 1, now: tenMinutesEarlier)
                == 60_000_000_000
        )
        #expect(HTTPTransport.retryDelayNanoseconds(response: response, attempt: 1, now: later) == 0)
    }
}
