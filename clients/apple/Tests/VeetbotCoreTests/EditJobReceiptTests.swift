#if os(macOS)
import Foundation
import Testing

@testable import VeetbotCore

struct EditJobReceiptTests {
    @Test func onlyRecognizesLocalEditingJobsAndBuildsLocalPreview() throws {
        let grant = String(repeating: "1", count: 32)
        let job = String(repeating: "a", count: 32)
        let root = "http://127.0.0.1:59381/\(grant)"
        let link = "\(root)/\(job)/progress.json"
        let receipts = EditJobReceipt.find(in: "[Progress](\(link)) \(link)")
        let payload = try JSONEncoder().encode(["progress_url": link])
        let tool = ToolResultView(content: [.text(String(decoding: payload, as: UTF8.self))])
        #expect(EditJobReceipt.from(tool) == receipts.first)
        #expect(receipts.count == 1)
        let markdownLink = "[Track](\(link))"
        #expect(MarkdownContentParser.parse(markdownLink).flatMap(\.linkDestinations) == receipts.map(\.url))
        #expect(MarkdownContentParser.parse("`\(markdownLink)`").flatMap(\.linkDestinations).isEmpty)
        #expect(MarkdownContentParser.parse("```\n\(markdownLink)\n```").flatMap(\.linkDestinations).isEmpty)
        let receipt = try #require(receipts.first)
        #expect(receipt.preview(version: grant)?.absoluteString == "\(root)/\(grant)/preview.mp4")
        #expect(receipt.preview(version: "../private") == nil)
        #expect(EditJobReceipt.find(in: link + "?redirect=1").isEmpty)
        #expect(EditJobReceipt.find(in: link.replacingOccurrences(of: "127.0.0.1", with: "example.com")).isEmpty)
    }
    @MainActor
    @Test func activityCollectsEachJobOnceFromLiveToolsAndSavedReplies() throws {
        let grant = String(repeating: "1", count: 32)
        let root = "http://127.0.0.1:59381/\(grant)"
        let link = "\(root)/\(grant)/progress.json"
        let next = "\(root)/\(String(repeating: "2", count: 32))/progress.json"
        let reducer = RunStateReducer()
        reducer.reduce(SSEFrame(id: 2, event: "tool.call.completed", data: [
            "call_id": .string("edit"), "name": .string("mcp.final_cut.highlight_reel"),
            "result_item": .object(["content": .array([]), "is_error": .bool(false),
                                    "trust": .string("external_untrusted")]),
            "structured_result": .object(["progress_url": .string(link)]),
        ]))
        let request = TimelineItem(id: "request", role: .user, content: [.text("Make a reel")])
        let repeated = TimelineItem(id: "replay", role: .assistant, content: [.text("[Progress](\(link))")])
        let nextRequest = TimelineItem(id: "next", role: .user, content: [.text("Revise the opening")])
        let answer = TimelineItem(id: "answer", role: .assistant, content: [.text("Track it at \(next).")])
        let timeline = [.message(request)] + reducer.activityTimeline + [.message(repeated), .message(nextRequest), .message(answer)]
        let streaming = TimelineItem(id: "partial", role: .assistant, content: [.text(next)], isStreaming: true)
        #expect(ConversationEditJob.collect(from: [.message(streaming)]).isEmpty)
        let jobs = ConversationEditJob.collect(from: timeline)
        #expect(ConversationEditJob.collect(from: reducer.activityTimeline).map(\.id.absoluteString) == [link])
        #expect(jobs.map(\.id.absoluteString) == [link, next])
        #expect(jobs.map(\.title) == ["Make a reel", "Revise the opening"])
        #expect(ConversationEditJob.collect(from: [.message(TimelineItem(id: "user", role: .user, content: [.text(link)]))]).isEmpty)
    }

    @Test func reviewCountsBelongOnlyToTheReviewStage() {
        func snapshot(_ stage: String, _ status: String, done: Int = 2, total: Int = 3) -> EditJobProgress {
            EditJobProgress(stage: stage, status: status, done: done, total: total, gap_count: 0, version: nil)
        }
        #expect(snapshot("Reviewing excerpts", "running", done: 0, total: 1).showsRangeCounts)
        #expect(snapshot("Reviewing excerpts · 2 excerpts from 1 clip reviewed", "running").showsRangeCounts)
        #expect(snapshot("Identifying original footage", "running").stageLabel == "Identifying original footage · 2 of 3 clips identified")
        #expect(snapshot("Cataloging stability", "running").stageLabel == "Cataloging stability · range 2 of 3")
        #expect(snapshot("Rendering preview", "running").stageLabel == "Rendering preview")
        #expect(!snapshot("Rendering preview", "running").showsRangeCounts)
        #expect(!snapshot("Reviewing excerpts", "running", total: 0).showsRangeCounts)
        #expect(snapshot("Review finished with gaps", "gaps").terminal)
        #expect(snapshot("Check the folder", "failed").terminal)
    }
}
#endif
