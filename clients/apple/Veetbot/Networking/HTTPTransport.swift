import Foundation

public enum AuthorizationState: Equatable, Sendable {
    case authenticated
    case requiresReauthentication
}

public enum HTTPMethod: String, Sendable {
    case get = "GET"
    case put = "PUT"
    case patch = "PATCH"
    case post = "POST"
    case delete = "DELETE"
}

public struct TransportRequest: Sendable {
    public let method: HTTPMethod
    public let path: String
    public let queryItems: [URLQueryItem]
    public let body: Data?
    public let headers: [String: String]
    public let requiresAuthentication: Bool
    public let retryAttempts: Int
    /// Seconds of backoff a request that is safe to repeat may spend waiting
    /// out a server restart, beyond `retryAttempts`.
    public let restartWindow: TimeInterval

    /// A deploy restarts the API and gives it three minutes to report ready
    /// (`HEALTH_TIMEOUT_SECS` in `deploy/app/release.sh`); until it binds, the
    /// proxy answers every request with its own 502 page.
    public static let serverRestartWindow: TimeInterval = 180

    public init(
        method: HTTPMethod,
        path: String,
        queryItems: [URLQueryItem] = [],
        body: Data? = nil,
        headers: [String: String] = [:],
        requiresAuthentication: Bool = true,
        retryAttempts: Int = 1,
        restartWindow: TimeInterval = 0
    ) {
        self.method = method
        self.path = path
        self.queryItems = queryItems
        self.body = body
        self.headers = headers
        self.requiresAuthentication = requiresAuthentication
        self.retryAttempts = max(1, retryAttempts)
        self.restartWindow = max(0, restartWindow)
    }
}

public enum HTTPTransportError: Error, LocalizedError {
    case notConfigured
    case missingToken
    case invalidResponse
    case reauthenticationRequired(APIError)
    case authorizationDenied(APIError)
    case api(APIError)
    case connection(URLError)

    public var errorDescription: String? {
        switch self {
        case .notConfigured:
            return "Configure a Veetbot server connection first."
        case .missingToken:
            return "Enter a bearer token to connect."
        case .invalidResponse:
            return "The server returned an invalid HTTP response."
        case .reauthenticationRequired(let error),
            .authorizationDenied(let error),
            .api(let error):
            return error.message
        case .connection(let error):
            return error.localizedDescription
        }
    }
}

public final class RejectRedirectsDelegate: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    public func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

/// Reports how much of an upload's body has been sent, and refuses redirects
/// exactly as the shared session delegate does (ADR-0120).
final class UploadProgressDelegate: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    private let report: @Sendable (Double) -> Void

    init(report: @escaping @Sendable (Double) -> Void) {
        self.report = report
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        didSendBodyData bytesSent: Int64,
        totalBytesSent: Int64,
        totalBytesExpectedToSend: Int64
    ) {
        guard totalBytesExpectedToSend > 0 else { return }
        report(min(1, Double(totalBytesSent) / Double(totalBytesExpectedToSend)))
    }

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        completionHandler(nil)
    }
}

public actor HTTPTransport {
    public let configuration: ConnectionConfiguration
    private var bearerToken: String?
    private var isRetired = false
    private let session: URLSession
    private let credentialIsCurrent: (@Sendable () async throws -> Bool)?
    private let sleep: @Sendable (UInt64) async throws -> Void
    private var state: AuthorizationState = .authenticated

    public init(
        configuration: ConnectionConfiguration,
        bearerToken: String?,
        session: URLSession? = nil,
        credentialIsCurrent: (@Sendable () async throws -> Bool)? = nil,
        sleep: @escaping @Sendable (UInt64) async throws -> Void = {
            try await Task.sleep(nanoseconds: $0)
        }
    ) {
        self.configuration = configuration
        self.bearerToken = bearerToken?.trimmingCharacters(in: .whitespacesAndNewlines)
        self.credentialIsCurrent = credentialIsCurrent
        self.sleep = sleep
        if let session {
            self.session = session
        } else {
            let config = URLSessionConfiguration.ephemeral
            config.waitsForConnectivity = true
            config.timeoutIntervalForRequest = 60
            config.timeoutIntervalForResource = 60 * 60
            config.httpShouldSetCookies = false
            config.httpCookieAcceptPolicy = .never
            config.urlCache = nil
            self.session = URLSession(
                configuration: config,
                delegate: RejectRedirectsDelegate(),
                delegateQueue: nil
            )
        }
    }

    public func authorizationState() -> AuthorizationState { state }

    /// Stop follow-ups and retries from a client that outlived its connection.
    func retire() {
        isRetired = true
        bearerToken = nil
    }

    private func checkActive() throws {
        try Task.checkCancellation()
        guard !isRetired else { throw CancellationError() }
    }

    private func checkBeforeSending() async throws {
        try checkActive()
        if let credentialIsCurrent {
            guard try await credentialIsCurrent() else {
                retire()
                throw CancellationError()
            }
        }
    }

    public func send<Response: Decodable>(
        _ request: TransportRequest,
        as type: Response.Type = Response.self
    ) async throws -> Response {
        let (data, _) = try await sendData(request)
        return try JSONDecoder.server.decode(Response.self, from: data)
    }

    /// Sends within the request's retry bound, keeping cancellation separate from authorization failures.
    ///
    /// A request with a restart window keeps retrying past that bound while the
    /// proxy answers for a restarting API, until the window's backoff is spent.
    /// A zero-delay response cannot extend retries beyond the ordinary attempt bound.
    ///
    /// An `uploading` body is sent as an upload task so its progress can be
    /// reported; the request's own `body` must then be nil and its headers carry
    /// the file's type (ADR-0120).
    public func sendData(
        _ request: TransportRequest,
        accepting additionalStatusCodes: Set<Int> = [],
        uploading uploadBody: Data? = nil,
        progress: (@Sendable (Double) -> Void)? = nil
    ) async throws -> (Data, HTTPURLResponse) {
        let urlRequest = try makeURLRequest(request)
        let restartWindow = UInt64(request.restartWindow * 1_000_000_000)
        var restartWait: UInt64 = 0
        var attempt = 0
        while true {
            attempt += 1
            do {
                try await checkBeforeSending()
                try checkActive()
                let (data, response): (Data, URLResponse)
                if let uploadBody {
                    (data, response) = try await session.upload(
                        for: urlRequest,
                        from: uploadBody,
                        delegate: progress.map(UploadProgressDelegate.init(report:))
                    )
                } else {
                    (data, response) = try await session.data(for: urlRequest)
                }
                try checkActive()
                guard let http = response as? HTTPURLResponse else {
                    throw HTTPTransportError.invalidResponse
                }
                if (200...299).contains(http.statusCode)
                    || additionalStatusCodes.contains(http.statusCode)
                {
                    state = .authenticated
                    return (data, http)
                }
                if http.statusCode.isRetryableHTTPStatus {
                    let delay = Self.retryDelayNanoseconds(response: http, attempt: attempt)
                    let restarting = Self.isServerRestart(data: data, response: http)
                    if attempt < request.retryAttempts
                        || (restarting && restartWindow > 0 && delay > 0 && restartWait + delay <= restartWindow)
                    {
                        if restarting { restartWait += delay }
                        try await self.sleep(delay)
                        continue
                    }
                }
                try throwAPIError(data: data, response: http)
            } catch is CancellationError {
                throw CancellationError()
            } catch let error as HTTPTransportError {
                throw error
            } catch let error as URLError {
                try checkActive()
                if error.code == .cancelled { throw CancellationError() }
                guard attempt < request.retryAttempts, error.isRetryableConnectionFailure else {
                    throw HTTPTransportError.connection(error)
                }
                let delay = UInt64(min(0.25 * pow(2, Double(attempt - 1)), 2) * 1_000_000_000)
                try await self.sleep(delay)
            }
        }
    }

    /// A 502, 503 or 504 without the API's error envelope is the proxy's own
    /// page: the API behind it is not listening, as while a deploy restarts it.
    private static func isServerRestart(data: Data, response: HTTPURLResponse) -> Bool {
        [502, 503, 504].contains(response.statusCode)
            && (try? JSONDecoder.server.decode(APIError.self, from: data)) == nil
    }

    private func makeSSERequest(path: String, lastEventID: Int?) throws -> URLRequest {
        var headers = ["Accept": "text/event-stream"]
        if let lastEventID {
            headers["Last-Event-ID"] = String(lastEventID)
        }
        return try makeURLRequest(
            TransportRequest(method: .get, path: path, headers: headers)
        )
    }

    func openEventStream(path: String, lastEventID: Int?) async throws -> (URLSession.AsyncBytes, URLResponse) {
        try await checkBeforeSending()
        let request = try makeSSERequest(path: path, lastEventID: lastEventID)
        let result = try await session.bytes(for: request)
        try checkActive()
        return result
    }

    public func decodeStreamingError(data: Data, response: HTTPURLResponse) throws -> Never {
        try checkActive()
        try throwAPIError(data: data, response: response)
    }

    private func makeURLRequest(_ request: TransportRequest) throws -> URLRequest {
        try checkActive()
        let url = try configuration.url(path: request.path, queryItems: request.queryItems)
        var urlRequest = URLRequest(url: url)
        urlRequest.httpMethod = request.method.rawValue
        urlRequest.httpBody = request.body
        urlRequest.setValue("application/json", forHTTPHeaderField: "Accept")
        urlRequest.setValue(UUID().uuidString.lowercased(), forHTTPHeaderField: "X-Request-Id")
        if request.body != nil {
            urlRequest.setValue("application/json", forHTTPHeaderField: "Content-Type")
        }
        if request.requiresAuthentication {
            guard let token = bearerToken, !token.isEmpty else {
                state = .requiresReauthentication
                throw HTTPTransportError.missingToken
            }
            urlRequest.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        }
        for (name, value) in request.headers {
            urlRequest.setValue(value, forHTTPHeaderField: name)
        }
        return urlRequest
    }

    private func throwAPIError(data: Data, response: HTTPURLResponse) throws -> Never {
        var error =
            (try? JSONDecoder.server.decode(APIError.self, from: data))
            ?? APIError(
                code: .unknown("http_\(response.statusCode)"),
                message: HTTPURLResponse.localizedString(forStatusCode: response.statusCode),
                requestID: response.value(forHTTPHeaderField: "X-Request-Id") ?? "unknown"
            )
        error.statusCode = response.statusCode
        switch response.statusCode {
        case 401:
            state = .requiresReauthentication
            throw HTTPTransportError.reauthenticationRequired(error)
        case 403:
            throw HTTPTransportError.authorizationDenied(error)
        default:
            throw HTTPTransportError.api(error)
        }
    }

    static func retryDelayNanoseconds(
        response: HTTPURLResponse,
        attempt: Int,
        now: Date = Date()
    ) -> UInt64 {
        let fallback = min(0.25 * pow(2, Double(attempt - 1)), 2)
        guard let rawValue = response.value(forHTTPHeaderField: "Retry-After") else {
            return UInt64(fallback * 1_000_000_000)
        }
        let delay: TimeInterval
        if let seconds = TimeInterval(rawValue), seconds >= 0 {
            delay = seconds
        } else if let date = Self.httpDate(from: rawValue) {
            delay = max(0, date.timeIntervalSince(now))
        } else {
            delay = fallback
        }
        return UInt64(min(delay, 60) * 1_000_000_000)
    }

    private static func httpDate(from value: String) -> Date? {
        let formats = [
            "EEE',' dd MMM yyyy HH':'mm':'ss z",
            "EEEE',' dd'-'MMM'-'yy HH':'mm':'ss z",
            "EEE MMM d HH':'mm':'ss yyyy",
        ]
        for format in formats {
            let formatter = DateFormatter()
            formatter.locale = Locale(identifier: "en_US_POSIX")
            formatter.calendar = Calendar(identifier: .gregorian)
            formatter.timeZone = TimeZone(secondsFromGMT: 0)
            formatter.dateFormat = format
            if let date = formatter.date(from: value) {
                return date
            }
        }
        return nil
    }
}

extension URLError {
    fileprivate var isRetryableConnectionFailure: Bool {
        switch code {
        case .timedOut, .cannotFindHost, .cannotConnectToHost, .networkConnectionLost,
            .dnsLookupFailed, .notConnectedToInternet, .internationalRoamingOff,
            .callIsActive, .dataNotAllowed:
            return true
        default:
            return false
        }
    }
}

extension Int {
    fileprivate var isRetryableHTTPStatus: Bool {
        self == 429 || (500...599).contains(self)
    }
}
