// Shared by AgentGate.app and AgentGate Notifier.app: opens the operator page without handing the key to whatever
// program happens to be on the port.
import CryptoKit
import Foundation

private struct Identity: Decodable { let code: String; let proof: String }

private final class Answer: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
    private let lock = NSLock()
    private var stored: Data?
    var data: Data? {
        get { lock.lock(); defer { lock.unlock() }; return stored }
        set { lock.lock(); stored = newValue; lock.unlock() }
    }
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

/// The operator key, or nil when its file is missing or others could have written it.
func operatorKey(_ configDir: String) -> String? {
    let path = URL(fileURLWithPath: configDir).appendingPathComponent("operator-token").path
    guard let info = try? FileManager.default.attributesOfItem(atPath: path),
          info[.type] as? FileAttributeType == .typeRegular,
          (info[.ownerAccountID] as? NSNumber)?.uint32Value == getuid(),
          (info[.posixPermissions] as? NSNumber)?.intValue == 0o600,
          let key = try? String(contentsOfFile: path, encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines),
          key.range(of: "^[A-Za-z0-9_-]{32,512}$", options: .regularExpression) != nil else { return nil }
    return key
}

/// A link to the page, or nil unless the broker on this port proves that it knows the key. The link holds a proof
/// that works once and only with that running broker, never the key, so any other program on the port gains nothing.
/// Waits up to three seconds: do not call it on the main thread.
func pageLink(port: Int, key: String, view: String? = nil) -> URL? {
    let nonce = (0..<16).map { _ in String(format: "%02x", UInt8.random(in: 0...255)) }.joined()
    func proof(_ purpose: String, _ value: String) -> String {
        return HMAC<SHA256>.authenticationCode(for: Data("agentgate-\(purpose):\(port):\(value)".utf8),
                                               using: SymmetricKey(data: Data(key.utf8)))
            .map { String(format: "%02x", $0) }.joined()
    }
    guard let url = URL(string: "http://127.0.0.1:\(port)/api/identity?nonce=\(nonce)") else { return nil }
    var request = URLRequest(url: url)
    request.timeoutInterval = 2
    let answer = Answer(), finished = DispatchSemaphore(value: 0)
    let session = URLSession(configuration: .ephemeral, delegate: answer, delegateQueue: nil)
    session.dataTask(with: request) { data, _, _ in
        answer.data = data
        finished.signal()
    }.resume()
    let late = finished.wait(timeout: .now() + 3) == .timedOut
    session.invalidateAndCancel()
    guard !late, let data = answer.data, let identity = try? JSONDecoder().decode(Identity.self, from: data),
          identity.code.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil,
          identity.proof == proof("identity", "\(nonce):\(identity.code)") else { return nil }
    let place = view.map { "&view=\($0)" } ?? ""
    return URL(string: "http://127.0.0.1:\(port)/app#open=\(identity.code).\(proof("open", identity.code))\(place)")
}
