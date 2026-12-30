# AgentGate in the background on macOS

AgentGate can run as a per-user macOS LaunchAgent. It starts when you log in and remains running when you close its web window. A separate AgentGate app opens the local browser interface when you want it. It first checks that the program on the port is your AgentGate, and never sends it the operator credential. The service runs on `127.0.0.1`, using the same agent credentials and operator credential as the terminal setup.

The installer creates a private, secret-free service definition in `~/Library/LaunchAgents/com.agentgate.broker.plist`. Paths point to your project, Python environment, configuration directory, and native Keychain helper. Private service output goes to `broker.stdout.log` and `broker.stderr.log` in the configuration directory. Installing the definition does not start the service.

One-time setup saves your existing AgentGate master password in your macOS login Keychain through the native setup interface. Enter it privately there. The background broker retrieves it through the native helper; it is not stored in the service definition, command-line arguments, or a permanent environment variable. macOS may request permission to access that Keychain item. Failed or unavailable unlock cannot expose saved provider credentials.

Before activating the background service, stop the existing terminal broker. Both startup paths hold the same private credential-store process lock. A second broker cannot open the same store while another instance holds the lock. The lock file remains after shutdown; its existence does not mean the broker is running.

The service starts at login and restarts unexpected exits with a 30-second throttle. Configuration errors, including a missing or incorrect saved unlock, pause startup instead of retrying indefinitely. Its private log records the error and "Background startup paused." Open **AgentGate.app**, use **Set up saved unlock…** if needed, then **Open AgentGate** to retry. A paused job remains loaded but is not running; macOS also tries it again at the next login.

A locked Keychain or another broker holding the vault lock also pauses startup. Unlock the Keychain or stop the other broker before retrying.

It starts quietly without opening browser windows on each restart. Closing the browser does not stop agents or revoke their access. To stop the service, unload the LaunchAgent; merely killing a supervised process makes macOS restart it. Uninstalling unloads the service and removes its definition, while preserving your accounts, policies, identities, and audit records. Keychain removal is a separate explicit action.

Log out stops the per-user service. Log in starts it again. The broker is unavailable while your Mac is asleep or shut down. This is local background operation, not cloud hosting or a public website. Never expose its listener through an internet proxy.

If the app cannot connect, check whether the service is loaded, whether Keychain unlock succeeded, and whether another process owns the configured port. Provider failures do not require repeated service restarts, and uncertain sends or issue creation must not be automatically retried. The installer never kills a process merely because it uses the port.

Reinstall the service definition after moving the project, replacing its Python environment, changing the configuration directory, or moving the native helper. Existing installations also need the updated definition for pause-on-error behavior; an already loaded job uses its old definition until it is unloaded and loaded again. This startup integration supports macOS only; Windows and Linux startup managers are not implemented.

Apple describes the lifecycle and plist configuration in [Creating Launch Daemons and Agents](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html).

The native app is built with the system Swift compiler and signed locally with the stable bundle identifier `com.agentgate.app`. Building or updating it does not itself read or write Keychain items or activate a service. The staged app is compiled, signed, and verified before replacing an existing installation. A locally signed app update can trigger another macOS Keychain access prompt because its code changes. Keep the private configuration directory outside the source repository.

## Notifications

A small separate app, **AgentGate Notifier.app**, lets the background service tell you that a request is waiting, even when the AgentGate page is closed. It needs macOS 12 or later. Build it once, then restart the service. If your service does not use port 8765, add `--port`:

```sh
.venv/bin/python -m broker.mac_install --notifier --project-dir "$PWD" --config-dir "$HOME/.config/agentgate" --output "$HOME/Applications/AgentGate Notifier.app"
```

In AgentGate, open **Approvals**, choose **Turn on Mac notifications**, and answer the message macOS shows at the top right of your screen: point at it and choose **Options**, then **Allow**. Do not click the message itself, because macOS takes that as a no and opens System Settings. You can take your time to answer; if the message goes away, click the date and time to find it. After a no, macOS does not ask again: turn on **Allow notifications** in **System Settings → Notifications → AgentGate**, then choose **Turn on Mac notifications** again. They are off until you do this. To stop them, or to cancel while macOS is still asking, use the same button.

- A notification shows the agent, what it wants to do and when the request expires, never the content. For anything other than Gmail, GitHub and Calendar it only says that access is asked for, because the agent can choose the name. It can appear on a locked screen, depending on your macOS settings.
- It cannot approve or deny anything. Click it to open Approvals in your browser and review the request there. The link holds a code that works once and only with your running AgentGate, never the operator key.
- There is one notification at a time. It is updated as requests come and go, and removed when none is waiting. New requests alert at most once every 10 seconds; in between, the text is updated quietly.
- Requests you start in the app yourself, such as sending a draft, do not notify you.
- If a notification cannot be shown, the request still waits and expires as usual, and **Approvals** says what is wrong. AgentGate tries again every 30 seconds.

It is a separate app so that building it never changes AgentGate.app, whose signature your Keychain trusts. Like AgentGate.app, it reads the private operator credential, to prove that a click came from it. It cannot read the saved unlock. Set `AGENTGATE_NOTIFIER` to the program inside the app to use another place.

## Change the master password

1. In **AgentGate.app**, choose **Disable automatic startup…** to stop the broker.
2. Run `.venv/bin/python -m cli.commands password-change` with `CREDENTIALS_PATH` set to `~/.config/agentgate/credentials.json`. Enter the current password, then the new one twice.
3. Choose **Enable automatic startup**, then **Set up saved unlock…** and enter the new password. Until you do, the service pauses because its saved password is out of date.

## Older credential files

The first time this version of AgentGate starts, it saves the credential file in a newer format that ties each entry to its name. Your accounts, keys and master password stay the same. An older AgentGate cannot open the file after that, so to go back you need a copy made before the update. If the file cannot be saved, AgentGate prints a warning, keeps using the old one and tries again at the next start.

## Build and install

The existing Gmail/GitHub setup and private credentials are reused. Developers can build the opener and install its definition with:

```sh
.venv/bin/python -m broker.mac_install --project-dir "$PWD" --config-dir "$HOME/.config/agentgate" --output "$HOME/Applications/AgentGate.app" --build-only
.venv/bin/python -m broker.mac_service --project-dir "$PWD" --config-dir "$HOME/.config/agentgate" --helper-path "$HOME/Applications/AgentGate.app/Contents/MacOS/AgentGateKeychain"
```

Stop the previous broker once, then open **AgentGate.app** and enter the original master password in its secure setup window. Save and Open validates the existing vault, saves the unlock, and loads the installed login service. Future app launches simply open the browser. Enable/Disable automatic startup and Forget saved unlock are available in the AgentGate application menu. Disabling stops the broker and preserves accounts; forgetting unlock does not stop an already-unlocked broker.

The vault must be a private owner-controlled regular file (`0600`) in a private configuration directory. New credential writes preserve that mode. Existing installations created by the earlier terminal broker may need a one-time permissions correction after stopping that broker: `chmod 600 ~/.config/agentgate/credentials.json`. If a macOS access list also lets other accounts in, run `chmod -N ~/.config/agentgate/credentials.json` too; the setup window does not check for one. The broker does not start until this is done, and it does not change or decrypt the stored contents.

The native helper's private `read` command refuses to display a saved password when stdout is a terminal. The broker captures its output through a pipe. Use the setup app to manage the saved unlock.

Run `examples/background_smoke.py` with the virtualenv Python on macOS to verify actual launchd startup and supervised restart using temporary sample data. It never uses live provider accounts or stores a real password in its fake test helper.
