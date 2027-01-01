import Foundation
import Testing

@testable import VeetbotCore

/// A scripted server for the failure-recovery suites: every request a client
/// built from it sends is answered by the test's handler and recorded.
final class RecoveryServer: @unchecked Sendable {
    typealias Handler = (URLRequest) throws -> (Int, String)

    let id = UUID().uuidString
    private let handler: Handler
    private let lock = NSLock()
    private var recorded: [String] = []

    init(handler: @escaping Handler) {
        self.handler = handler
        RecoveryURLProtocol.register(self)
    }

    /// `METHOD /path?query` of every request, in arrival order.
    var requests: [String] { lock.withLock { recorded } }

    func requestCount(_ route: String) -> Int { requests.filter { $0 == route }.count }

    fileprivate func answer(_ request: URLRequest) throws -> (Int, String) {
        let query = request.url?.query.map { "?\($0)" } ?? ""
        lock.withLock {
            recorded.append("\(request.httpMethod ?? "") \(request.url?.path ?? "")\(query)")
        }
        return try handler(request)
    }

    func transport() throws -> HTTPTransport {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [RecoveryURLProtocol.self]
        configuration.httpAdditionalHeaders = [RecoveryURLProtocol.header: id]
        return HTTPTransport(
            configuration: try ConnectionConfiguration(baseURLString: "https://recovery.test"),
            bearerToken: "test-token",
            session: URLSession(configuration: configuration)
        )
    }

    func client() throws -> VeetbotAPIClient { VeetbotAPIClient(transport: try transport()) }

    /// The API's error envelope, as every route answers a failure.
    static func envelope(code: String, message: String) -> String {
        "{\"error\":{\"code\":\"\(code)\",\"message\":\"\(message)\",\"details\":{},\"request_id\":\"test\"}}"
    }
}

private final class RecoveryURLProtocol: URLProtocol {
    static let header = "X-Veetbot-Recovery-Test"
    private static let lock = NSLock()
    nonisolated(unsafe) private static var servers: [String: RecoveryServer] = [:]

    static func register(_ server: RecoveryServer) {
        lock.withLock { servers[server.id] = server }
    }

    override static func canInit(with request: URLRequest) -> Bool { true }
    override static func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        guard
            let id = request.value(forHTTPHeaderField: Self.header),
            let server = Self.lock.withLock({ Self.servers[id] }),
            let url = request.url
        else {
            client?.urlProtocol(self, didFailWithError: URLError(.unknown))
            return
        }
        do {
            let (status, body) = try server.answer(request)
            guard
                let response = HTTPURLResponse(
                    url: url, statusCode: status, httpVersion: nil,
                    headerFields: ["Content-Type": "application/json"]
                )
            else {
                client?.urlProtocol(self, didFailWithError: URLError(.badServerResponse))
                return
            }
            client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
            client?.urlProtocol(self, didLoad: Data(body.utf8))
            client?.urlProtocolDidFinishLoading(self)
        } catch {
            client?.urlProtocol(self, didFailWithError: error)
        }
    }

    override func stopLoading() {}
}

/// Waits up to four seconds for a main-actor condition another task brings about.
@MainActor
func recoveryEventually(_ condition: () -> Bool) async {
    for _ in 0..<800 where !condition() {
        try? await Task.sleep(nanoseconds: 5_000_000)
    }
    #expect(condition(), "Expected the condition within four seconds")
}
