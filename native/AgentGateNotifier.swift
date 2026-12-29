// Shows AgentGate's approval notifications. A separate app from AgentGate.app, so building it never changes the
// signature that macOS Keychain trusts. The broker runs it with a command; macOS runs it without one on a click.
import Cocoa
import CryptoKit
import UserNotifications

let slot = "agentgate-approval"  // one notification, replaced as requests come and go
let arguments = Array(CommandLine.arguments.dropFirst())
let failed: Int32 = 1, invalid: Int32 = 2, blocked: Int32 = 3

struct Message: Decodable { let title: String; let body: String; let quiet: Bool }
struct Settings: Decodable { let config_dir: String; let port: Int }

struct Identity: Decodable { let code: String; let proof: String }

/// Opens the page after the broker on this port has proved that it knows the key. The link holds a proof that works
/// once and only with that running broker, never the key, so a page served by any other program gains nothing.
func openApprovals(done: @escaping (Bool) -> Void) {
    guard let resource = Bundle.main.url(forResource: "settings", withExtension: "json"),
          let data = try? Data(contentsOf: resource), let settings = try? JSONDecoder().decode(Settings.self, from: data),
          (1...65535).contains(settings.port) else { return done(false) }
    let path = URL(fileURLWithPath: settings.config_dir).appendingPathComponent("operator-token").path
    guard let info = try? FileManager.default.attributesOfItem(atPath: path),
          info[.type] as? FileAttributeType == .typeRegular,
          (info[.ownerAccountID] as? NSNumber)?.uint32Value == getuid(),
          (info[.posixPermissions] as? NSNumber)?.intValue == 0o600,
          let token = try? String(contentsOfFile: path, encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines),
          token.range(of: "^[A-Za-z0-9_-]{32,512}$", options: .regularExpression) != nil else { return done(false) }
    let nonce = (0..<16).map { _ in String(format: "%02x", UInt8.random(in: 0...255)) }.joined()
    func proof(_ purpose: String, _ value: String) -> String {
        return HMAC<SHA256>.authenticationCode(for: Data("agentgate-\(purpose):\(settings.port):\(value)".utf8),
                                               using: SymmetricKey(data: Data(token.utf8)))
            .map { String(format: "%02x", $0) }.joined()
    }
    var request = URLRequest(url: URL(string: "http://127.0.0.1:\(settings.port)/api/identity?nonce=\(nonce)")!)
    request.timeoutInterval = 5
    URLSession(configuration: .ephemeral).dataTask(with: request) { data, _, _ in
        let identity = data.flatMap { try? JSONDecoder().decode(Identity.self, from: $0) }
        DispatchQueue.main.async {
            guard let identity = identity, identity.code.range(of: "^[0-9a-f]{32}$", options: .regularExpression) != nil,
                  identity.proof == proof("identity", "\(nonce):\(identity.code)"),
                  let page = URL(string: "http://127.0.0.1:\(settings.port)/app#open=\(identity.code).\(proof("open", identity.code))&view=approvals")
            else { return done(false) }
            done(NSWorkspace.shared.open(page))
        }
    }.resume()
}

func post(_ message: Message, to center: UNUserNotificationCenter) {
    center.getNotificationSettings { settings in
        guard settings.authorizationStatus == .authorized || settings.authorizationStatus == .provisional else { exit(blocked) }
        let content = UNMutableNotificationContent()
        content.title = message.title
        content.body = message.body
        if message.quiet {
            content.interruptionLevel = .passive
        } else {
            content.sound = .default
        }
        center.add(UNNotificationRequest(identifier: slot, content: content, trigger: nil)) { exit($0 == nil ? 0 : failed) }
    }
}

final class Delegate: NSObject, NSApplicationDelegate {
    func applicationDidFinishLaunching(_ notification: Notification) {
        guard let command = arguments.first else {
            openApprovals { opened in
                if !opened {
                    NSApp.activate(ignoringOtherApps: true)
                    let alert = NSAlert()
                    alert.messageText = "AgentGate is not running"
                    alert.informativeText = "Open AgentGate to start it, then review the request in Approvals."
                    alert.runModal()
                }
                DispatchQueue.main.asyncAfter(deadline: .now() + 1) { exit(0) }
            }
            return
        }
        let center = UNUserNotificationCenter.current()
        switch command {
        case "authorize":
            center.requestAuthorization(options: [.alert, .sound]) { granted, error in
                if granted { exit(0) }
                if let error = error { FileHandle.standardError.write(Data("\(error.localizedDescription)\n".utf8)) }
                // Refused by the owner, or never asked because macOS does not accept this app.
                center.getNotificationSettings { exit($0.authorizationStatus == .denied ? blocked : failed) }
            }
        case "post":
            let data = FileHandle.standardInput.readData(ofLength: 4096)
            guard let message = try? JSONDecoder().decode(Message.self, from: data) else { exit(invalid) }
            post(message, to: center)
        case "clear":
            center.removeDeliveredNotifications(withIdentifiers: [slot])
            // Removal has no completion of its own; a later answer from the same service means it was handled.
            center.getDeliveredNotifications { _ in exit(0) }
        default:
            exit(invalid)
        }
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let delegate = Delegate()
app.delegate = delegate
app.run()
