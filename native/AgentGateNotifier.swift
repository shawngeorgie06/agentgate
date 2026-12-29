// Shows AgentGate's approval notifications. A separate app from AgentGate.app, so building it never changes the
// signature that macOS Keychain trusts. The broker runs it with a command; macOS runs it without one on a click.
import Cocoa
import UserNotifications

let slot = "agentgate-approval"  // one notification, replaced as requests come and go
let arguments = Array(CommandLine.arguments.dropFirst())
let failed: Int32 = 1, invalid: Int32 = 2, blocked: Int32 = 3

struct Message: Decodable { let title: String; let body: String; let quiet: Bool }
struct Settings: Decodable { let config_dir: String; let port: Int }

func openApprovals() {
    guard let resource = Bundle.main.url(forResource: "settings", withExtension: "json"),
          let data = try? Data(contentsOf: resource), let settings = try? JSONDecoder().decode(Settings.self, from: data),
          (1...65535).contains(settings.port) else { return }
    let path = URL(fileURLWithPath: settings.config_dir).appendingPathComponent("operator-token").path
    guard let info = try? FileManager.default.attributesOfItem(atPath: path),
          info[.type] as? FileAttributeType == .typeRegular,
          (info[.ownerAccountID] as? NSNumber)?.uint32Value == getuid(),
          (info[.posixPermissions] as? NSNumber)?.intValue == 0o600,
          let token = try? String(contentsOfFile: path, encoding: .utf8).trimmingCharacters(in: .whitespacesAndNewlines),
          token.range(of: "^[A-Za-z0-9_-]{32,512}$", options: .regularExpression) != nil,
          let url = URL(string: "http://127.0.0.1:\(settings.port)/app#key=\(token)&view=approvals") else { return }
    NSWorkspace.shared.open(url)
}

func post(_ message: Message, to center: UNUserNotificationCenter) {
    center.getNotificationSettings { settings in
        guard settings.authorizationStatus == .authorized || settings.authorizationStatus == .provisional else { exit(blocked) }
        let content = UNMutableNotificationContent()
        content.title = message.title
        content.body = message.body
        if message.quiet {
            if #available(macOS 12.0, *) { content.interruptionLevel = .passive }
        } else {
            content.sound = .default
        }
        center.add(UNNotificationRequest(identifier: slot, content: content, trigger: nil)) { exit($0 == nil ? 0 : failed) }
    }
}

final class Delegate: NSObject, NSApplicationDelegate {
    func applicationDidFinishLaunching(_ notification: Notification) {
        guard let command = arguments.first else {
            openApprovals()
            DispatchQueue.main.asyncAfter(deadline: .now() + 1) { exit(0) }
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
