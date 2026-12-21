import Foundation

final class DirectPadSession: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didReceive challenge: URLAuthenticationChallenge,
                    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void) {
        completionHandler(.cancelAuthenticationChallenge, nil)
    }
}

final class PadTransport {
    enum Failure: Error { case expired, refused, unavailable, canvasUnavailable, unconfirmed, retryable }

    private let session: URLSession

    init() {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.httpCookieStorage = nil
        configuration.httpShouldSetCookies = false
        configuration.urlCredentialStorage = nil
        configuration.urlCache = nil
        configuration.requestCachePolicy = .reloadIgnoringLocalCacheData
        configuration.timeoutIntervalForResource = 9
        configuration.connectionProxyDictionary = ["HTTPEnable": 0, "HTTPSEnable": 0,
                                                   "SOCKSEnable": 0, "ProxyAutoConfigEnable": 0,
                                                   "ProxyAutoDiscoveryEnable": 0]
        session = URLSession(configuration: configuration, delegate: DirectPadSession(), delegateQueue: nil)
    }

    func close() { session.invalidateAndCancel() }

    func deliver(_ command: PadCommand, to link: PairingLink, deadline: TimeInterval) async throws -> PadReply {
        let request = try link.request(for: JSONEncoder().encode(command))
        for attempt in 0..<2 {
            try Task.checkCancellation()
            guard ProcessInfo.processInfo.systemUptime < deadline else { throw Failure.expired }
            do {
                return try await send(request, action: command.action)
            } catch Failure.retryable where attempt == 0 {
                try await Task.sleep(for: .milliseconds(250))
            } catch let error as URLError where attempt == 0 && [.timedOut, .networkConnectionLost].contains(error.code) {
                try await Task.sleep(for: .milliseconds(250))
            }
        }
        throw Failure.unconfirmed
    }

    private func send(_ request: URLRequest, action: PadCommand.Action) async throws -> PadReply {
        let (bytes, response) = try await session.bytes(for: request)
        guard let http = response as? HTTPURLResponse, http.url == request.url else { throw Failure.refused }
        switch http.statusCode {
        case 200, 408, 409, 422: break
        case 410: throw Failure.expired
        case 300..<400, 401, 403: throw Failure.refused
        case 503: throw Failure.unavailable
        default: throw Failure.unconfirmed
        }
        guard http.mimeType == "application/json", http.expectedContentLength <= 8192 else {
            throw Failure.unconfirmed
        }
        var payload = Data()
        for try await byte in bytes {
            guard payload.count < 8192 else { throw Failure.unconfirmed }
            payload.append(byte)
        }
        if http.statusCode != 200 {
            struct ErrorReply: Decodable {
                struct Body: Decodable { let code: String }
                let error: Body
            }
            let code = try JSONDecoder().decode(ErrorReply.self, from: payload).error.code
            switch (http.statusCode, code) {
            case (409, "PAD_BUSY"), (408, "REQUEST_TIMEOUT"): throw Failure.retryable
            case (422, "BRIDGE_REJECTED") where action == .status: throw Failure.canvasUnavailable
            default: throw Failure.unconfirmed
            }
        }
        return try PadReply.validated(from: payload)
    }
}
