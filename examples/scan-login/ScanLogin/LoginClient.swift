import Foundation

enum LoginError: Error {
    case invalidURL
    case httpStatus(Int)
    case network(Error)
}

struct LoginClient {
    private let session: URLSession

    init(session: URLSession = .shared) {
        self.session = session
    }

    func login(code: String) async throws {
        guard let raw = ProcessInfo.processInfo.environment["APPLOOP_LOGIN_URL"],
              let url = URL(string: raw),
              url.scheme?.lowercased() == "http",
              let host = url.host?.lowercased(),
              host == "127.0.0.1" || host == "localhost" || host == "::1" else {
            throw LoginError.invalidURL
        }

        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(["code": code])

        let response: URLResponse
        do {
            (_, response) = try await session.data(for: request)
        } catch {
            throw LoginError.network(error)
        }

        guard let http = response as? HTTPURLResponse else {
            throw LoginError.httpStatus(-1)
        }
        guard (200..<300).contains(http.statusCode) else {
            throw LoginError.httpStatus(http.statusCode)
        }
    }
}
