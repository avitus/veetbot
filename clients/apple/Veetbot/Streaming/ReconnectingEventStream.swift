import Foundation

public enum ReconnectingEventStreamError: Error, LocalizedError, Sendable {
    case reconnectLimitExceeded(lastError: String?)

    public var errorDescription: String? {
        switch self {
        case .reconnectLimitExceeded(let lastError):
            let summary = "The run stream could not be reconnected after several attempts."
            guard let lastError, !lastError.isEmpty else { return summary }
            return "\(summary) Last error: \(lastError)"
        }
    }
}

public struct ReconnectingEventStream: Sendable {
    private let reader: SSEReader
    private let maximumConsecutiveReconnects: Int
    private let maximumTotalReconnects: Int
    private let restartWindow: TimeInterval
    private let sleep: @Sendable (UInt64) async throws -> Void

    public init(
        reader: SSEReader,
        maximumConsecutiveReconnects: Int = 8,
        maximumTotalReconnects: Int = 32,
        restartWindow: TimeInterval = TransportRequest.serverRestartWindow,
        sleep: @escaping @Sendable (UInt64) async throws -> Void = {
            try await Task.sleep(nanoseconds: $0)
        }
    ) {
        self.reader = reader
        self.maximumConsecutiveReconnects = maximumConsecutiveReconnects
        self.maximumTotalReconnects = maximumTotalReconnects
        self.restartWindow = max(0, restartWindow)
        self.sleep = sleep
    }

    /// A run's frames across connections, resuming after the last durable id until a
    /// terminal frame, an authorization failure or the reconnect limit ends it.
    ///
    /// While a deploy restarts the API, the proxy answers a reconnect with its
    /// own 502, 503 or 504 page. That is an interruption, not the API refusing
    /// the run: those answers are waited out for up to `restartWindow` seconds
    /// of backoff, separately from the reconnect limits.
    public func frames(runID: UUID) -> AsyncThrowingStream<SSEFrame, Error> {
        let reader = reader
        let maximumConsecutiveReconnects = maximumConsecutiveReconnects
        let maximumTotalReconnects = maximumTotalReconnects
        let restartWindow = UInt64(restartWindow * 1_000_000_000)
        let sleep = sleep
        return BoundedFrameStream.make { channel in
            var lastPersistedID: Int?
            var reconnects = ReconnectAttemptCounter()
            var lastReconnectError: String?
            var restartAttempts = 0
            var restartWait: UInt64 = 0
            streamLoop: while !Task.isCancelled {
                let reconnectStartID = lastPersistedID
                var overflowReconnect = false
                var shouldReconnect = false
                var serverRestarting = false
                do {
                    let stream = reader.frames(
                        path: "/v1/runs/\(runID.uuidString)/events",
                        lastEventID: lastPersistedID
                    )
                    for try await frame in stream {
                        if frame.event == "stream.overflow" {
                            overflowReconnect = true
                            if let watermark = frame.data["last_sequence"]?.intValue {
                                lastPersistedID = max(lastPersistedID ?? 0, watermark)
                            }
                            shouldReconnect = true
                            break
                        }
                        guard await channel.send(frame) else { return }
                        // The API answered, so a later restart is a new one.
                        restartAttempts = 0
                        restartWait = 0
                        if let id = frame.id {
                            // IDs are per session. Non-contiguous values are not gaps.
                            lastPersistedID = id
                        }
                        if frame.isTerminal { return }
                    }
                    if !shouldReconnect {
                        // Suspension is deliberately not terminal. EOF before a terminal frame
                        // is a transport interruption and reconnects from durable state.
                        lastReconnectError =
                            "The server closed the stream before a terminal event."
                        shouldReconnect = true
                    }
                } catch is CancellationError {
                    throw CancellationError()
                } catch let error as HTTPTransportError {
                    switch error {
                    case .api(let apiError) where apiError.isServerRestartPage:
                        lastReconnectError = "The server is restarting or cannot be reached."
                        serverRestarting = true
                        shouldReconnect = true
                    case .reauthenticationRequired, .authorizationDenied, .api,
                        .missingToken:
                        throw error
                    default:
                        lastReconnectError = error.localizedDescription
                        shouldReconnect = true
                    }
                } catch {
                    lastReconnectError = error.localizedDescription
                    shouldReconnect = true
                }

                guard shouldReconnect else { continue streamLoop }
                if serverRestarting {
                    let delay = UInt64(min(0.25 * pow(2, Double(restartAttempts)), 4) * 1_000_000_000)
                    guard restartWait + delay <= restartWindow else {
                        throw ReconnectingEventStreamError.reconnectLimitExceeded(
                            lastError: lastReconnectError
                        )
                    }
                    restartAttempts += 1
                    restartWait += delay
                    try await sleep(delay)
                    continue streamLoop
                }
                let durableProgress =
                    switch (reconnectStartID, lastPersistedID) {
                    case (.some(let before), .some(let after)): after > before
                    case (.none, .some): true
                    default: false
                    }
                reconnects.record(
                    durableProgress: durableProgress,
                    overflow: overflowReconnect
                )
                guard
                    reconnects.consecutive <= maximumConsecutiveReconnects,
                    reconnects.total <= maximumTotalReconnects
                else {
                    throw ReconnectingEventStreamError.reconnectLimitExceeded(
                        lastError: lastReconnectError
                    )
                }
                let exponent = max(0, reconnects.consecutive - 1)
                let delaySeconds = min(0.25 * pow(2, Double(exponent)), 4)
                try await sleep(UInt64(delaySeconds * 1_000_000_000))
            }
        }
    }
}

struct ReconnectAttemptCounter {
    private(set) var consecutive = 0
    private(set) var total = 0

    mutating func record(durableProgress: Bool, overflow: Bool) {
        total += 1
        if durableProgress, !overflow {
            consecutive = 0
        } else {
            consecutive += 1
        }
    }
}
