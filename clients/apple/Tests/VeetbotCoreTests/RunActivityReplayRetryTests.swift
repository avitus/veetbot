import Foundation
import Testing

@testable import VeetbotCore

/// The Email panel's Activity tab replays a draft's run (ADR-0237). A replay
/// that failed is read again when the panel asks again, and a replay that a
/// newer one replaced changes nothing on its way out.
@MainActor
@Suite struct RunActivityReplayRetryTests {
    private struct Broken: Error, LocalizedError {
        var errorDescription: String? { "The run could not be read." }
    }

    private static let completed = SSEFrame(id: 1, event: "run.completed", data: [:])

    @Test
    func aRunWhoseReplayFailedIsReadAgainWhenAskedAgain() async {
        let replay = RunActivityReplay()
        let runID = UUID()
        await replay.load(runID: runID) { _ in
            AsyncThrowingStream { $0.finish(throwing: Broken()) }
        }
        #expect(replay.errorMessage == "The run could not be read.")

        await replay.load(runID: runID) { _ in
            AsyncThrowingStream { continuation in
                continuation.yield(Self.completed)
                continuation.finish()
            }
        }

        #expect(replay.errorMessage == nil)
        #expect(replay.state.runStatus == .completed)
        #expect(!replay.isLoading)
    }

    @Test
    func aReplacedReplayEndingLateLeavesItsSuccessorAlone() async {
        let replay = RunActivityReplay()
        let first = UUID()
        let second = UUID()
        var endFirst: AsyncThrowingStream<SSEFrame, Error>.Continuation?
        let firstFrames = AsyncThrowingStream<SSEFrame, Error> { endFirst = $0 }
        var feedSecond: AsyncThrowingStream<SSEFrame, Error>.Continuation?
        let secondFrames = AsyncThrowingStream<SSEFrame, Error> { feedSecond = $0 }

        let replaced = Task { @MainActor in await replay.load(runID: first) { _ in firstFrames } }
        await recoveryEventually { replay.runID == first }
        let successor = Task { @MainActor in await replay.load(runID: second) { _ in secondFrames } }
        await recoveryEventually { replay.runID == second }

        // The first draft's stream ends only now, as a cancelled read does.
        endFirst?.finish(throwing: CancellationError())
        await replaced.value
        #expect(replay.runID == second)
        #expect(replay.isLoading)

        feedSecond?.yield(Self.completed)
        feedSecond?.finish()
        await successor.value
        #expect(replay.state.runStatus == .completed)
        #expect(replay.errorMessage == nil)
        #expect(!replay.isLoading)
    }
}
