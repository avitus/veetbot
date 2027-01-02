import SwiftUI

#if os(macOS)
/// A progress receipt can only address the editing worker on this Mac.
struct EditJobReceipt: Hashable {
    let url: URL

    private static let linkPattern = try! NSRegularExpression(
        pattern: #"(?<![\w/=:])http://127\.0\.0\.1:59381/[0-9a-f]{32}/[0-9a-f]{32}/progress\.json(?=$|[\s)>`\]]|[.,!](?=\s|$))"#
    )

    static func find(in text: String) -> [Self] {
        // Every finished reply is searched on each render; the pattern cannot
        // match without this literal prefix.
        guard text.contains("http://127.0.0.1:59381/") else { return [] }
        let source = text as NSString
        var seen = Set<URL>()
        return linkPattern.matches(in: text, range: NSRange(location: 0, length: source.length))
            .compactMap { match in
                guard let url = URL(string: source.substring(with: match.range)),
                      seen.insert(url).inserted else { return nil }
                return Self(url: url)
            }
    }

    static func from(_ activity: ToolActivity) -> Self? {
        guard activity.name.hasPrefix("mcp.final_cut."), activity.presentationStatus == .completed,
              let result = activity.result else { return nil }
        return from(result)
    }

    static func from(_ result: ToolResultView) -> Self? {
        if let link = result.structured?["progress_url"]?.stringValue { return find(in: link).first }
        for case .text(let text) in result.content {
            if let object = try? JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any],
               let link = object["progress_url"] as? String { return find(in: link).first }
        }
        return nil
    }

    func preview(version: String?) -> URL? {
        guard let version, version.utf8.count == 32,
              version.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) })
        else { return nil }
        return url.deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent(version).appendingPathComponent("preview.mp4")
    }
}

/// Receipts appear first in tool results and may be repeated in the saved answer.
struct ConversationEditJob: Identifiable {
    let receipt: EditJobReceipt
    let title: String
    var id: URL { receipt.url }

    static func collect(from timeline: [ConversationActivity]) -> [Self] {
        var jobs: [Self] = []
        var seen = Set<EditJobReceipt>()
        var title = "Editing on this Mac"
        func append(_ receipt: EditJobReceipt?) {
            guard let receipt, seen.insert(receipt).inserted else { return }
            jobs.append(Self(receipt: receipt, title: title))
        }
        for item in timeline {
            switch item {
            case .message(let message):
                if message.role == .user {
                    title = ToolLedgerGroups.title(of: message) ?? "Editing on this Mac"
                } else if !message.isStreaming {
                    for receipt in EditJobReceipt.find(in: message.text) { append(receipt) }
                }
            case .tool(let activity): append(EditJobReceipt.from(activity))
            case .toolBundle(let bundle):
                for activity in bundle.activities { append(EditJobReceipt.from(activity)) }
            }
        }
        return jobs
    }
}

struct EditJobCompletedStep: Decodable, Identifiable {
    let title: String
    let detail: String
    var id: String { title }
}

struct EditJobProgress: Decodable {
    let stage: String
    let status: String
    let done: Int
    let total: Int
    let gap_count: Int
    let version: String?
    var completed_steps: [EditJobCompletedStep]?

    var stageLabel: String {
        guard total > 0, (0...total).contains(done) else { return stage }
        switch stage {
        case "Identifying original footage":
            return "\(stage) · \(done) of \(total) clips identified"
        case "Cataloging focus", "Cataloging stability":
            return "\(stage) · range \(done) of \(total)"
        default:
            return stage
        }
    }

    var showsRangeCounts: Bool {
        total > 0 && (0...total).contains(done)
            && (["Reviewing excerpts", "Review finished with gaps", "Review complete"].contains(stage)
                || stage.hasPrefix("Reviewing excerpts · "))
    }

    var terminal: Bool { ["complete", "gaps", "failed"].contains(status) }
}

private final class LocalEditRedirectPolicy: NSObject, URLSessionTaskDelegate {
    func urlSession(
        _ session: URLSession, task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
        completionHandler: @escaping @Sendable (URLRequest?) -> Void
    ) { completionHandler(nil) }
}

/// Standalone conversations (including People) have no Activity panel to reveal.
struct EditJobProgressAction: View {
    @Environment(\.inspectorReveal) private var inspectorReveal
    let receipt: EditJobReceipt

    var body: some View {
        if let inspectorReveal {
            Button("View task progress") { inspectorReveal.progress(receipt.url) }
                .buttonStyle(SecondaryCapsuleButtonStyle())
        } else {
            EditJobProgressView(receipt: receipt)
        }
    }
}

struct EditJobProgressView: View {
    let receipt: EditJobReceipt
    @State private var progress: EditJobProgress?
    @State private var unavailable = false

    var body: some View {
        VStack(alignment: .leading, spacing: VeetSpace.s2) {
            if unavailable {
                Label("Progress unavailable", systemImage: "exclamationmark.circle")
                    .veetType(.ui, weight: .semibold)
                Text("Check the editing Mac and selected folder.")
                    .veetType(.meta)
            } else if let progress {
                Label(progress.stageLabel, systemImage: symbol(for: progress.status))
                    .veetType(.ui, weight: .semibold)
                if progress.showsRangeCounts {
                    ProgressView(value: Double(progress.done), total: Double(progress.total))
                        .accessibilityLabel("Excerpt review")
                    Text("\(progress.done) of \(progress.total) ranges processed")
                        .veetType(.meta).monospacedDigit()
                } else if !progress.terminal {
                    ProgressView().progressViewStyle(.linear)
                        .accessibilityLabel(progress.stageLabel)
                }
                if progress.gap_count > 0 {
                    Text("Ranges with gaps: \(progress.gap_count)")
                        .veetType(.meta).foregroundColor(AppTheme.amberText)
                }
                if let url = receipt.preview(version: progress.version) {
                    Link("Play verified preview", destination: url)
                        .buttonStyle(SecondaryCapsuleButtonStyle())
                }
                if let steps = progress.completed_steps, !steps.isEmpty {
                    Text("Completed steps").veetType(.ui, weight: .semibold)
                    ForEach(steps) { step in
                        VStack(alignment: .leading) {
                            Label(step.title, systemImage: "checkmark.circle")
                                .veetType(.meta, weight: .semibold)
                            Text(step.detail).veetType(.meta).monospacedDigit()
                        }
                    }
                }
            } else {
                ProgressView("Checking the editing Mac…").controlSize(.small)
            }
        }
        .tint(AppTheme.teal)
        .task(id: receipt) {
            let configuration = URLSessionConfiguration.ephemeral
            #if DEBUG && !SWIFT_PACKAGE
            ConversationNavigationUITestFixture.configureEditingSessionIfRequested(configuration)
            #endif
            configuration.timeoutIntervalForRequest = 4
            configuration.httpShouldSetCookies = false
            configuration.urlCredentialStorage = nil
            configuration.connectionProxyDictionary = [:]
            let session = URLSession(configuration: configuration, delegate: LocalEditRedirectPolicy(), delegateQueue: nil)
            defer { session.invalidateAndCancel() }
            while !Task.isCancelled {
                do {
                    let (data, response) = try await session.data(from: receipt.url)
                    let code = (response as? HTTPURLResponse)?.statusCode
                    try Task.checkCancellation()
                    if code == 404 {
                        unavailable = true
                        return
                    }
                    guard code == 200 else { throw URLError(.badServerResponse) }
                    let update = try JSONDecoder().decode(EditJobProgress.self, from: data)
                    try Task.checkCancellation()
                    progress = update
                    unavailable = false
                    if update.terminal { return }
                } catch {
                    if Task.isCancelled { return }
                    unavailable = true
                }
                try? await Task.sleep(for: .seconds(unavailable ? 15 : 3))
            }
        }
    }

    private func symbol(for status: String) -> String {
        switch status {
        case "complete": "checkmark.circle.fill"
        case "failed", "gaps": "exclamationmark.triangle"
        case "queued": "clock"
        default: "film"
        }
    }
}
#endif
