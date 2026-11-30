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
        let receipt = try #require(receipts.first)
        #expect(receipt.preview(version: grant)?.absoluteString == "\(root)/\(grant)/preview.mp4")
        #expect(receipt.preview(version: "../private") == nil)
        #expect(EditJobReceipt.find(in: link + "?redirect=1").isEmpty)
        #expect(EditJobReceipt.find(in: link.replacingOccurrences(of: "127.0.0.1", with: "example.com")).isEmpty)
    }
}
#endif
