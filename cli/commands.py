from __future__ import annotations

import argparse
import contextlib
import getpass
import json
import os
import sys

from broker import state
from broker.audit import KEY_NAME, open_log
from broker.config import Config, ConfigError
from broker.credential_store import CredentialDecryptionError, CredentialStore, CredentialVersionError
from broker.integrations.gmail import INTERNAL_PREFIX
from broker.policy_engine import PolicyEngine, PolicyError
from broker.process_lock import CredentialProcessLock
from broker.services import reserved_for_actions


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentgate", description="AgentGate operator CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    s = sub.add_parser("cred-store", help="store a credential")
    s.add_argument("name")
    d = sub.add_parser("cred-delete", help="delete a credential")
    d.add_argument("name")
    sub.add_parser("cred-list", help="list credential names")
    sub.add_parser("password-change", help="change the master password")
    sub.add_parser("policy-validate", help="validate the policy file")
    sub.add_parser("status", help="print broker status")
    sub.add_parser("log-check", help="look for changed or missing records in the audit log")
    gmail = sub.add_parser("gmail-connect", help="connect Gmail using Google OAuth")
    gmail.add_argument("--client-file", required=True, help="Google Desktop app client JSON")
    sub.add_parser("gmail-disconnect", help="remove local Gmail authorization")
    token = sub.add_parser("mcp-token-create", help="create a private local MCP bearer token")
    token.add_argument("--path", required=True, help="destination token file (must not already exist)")
    return parser


def _password(master_password: str | None) -> str:
    if master_password:
        return master_password
    env = os.environ.get("AGENTGATE_MASTER_PASSWORD")
    if env:
        return env
    return getpass.getpass("AgentGate master password: ")


def _open_store(config: Config, master_password: str | None, vault: str | None = None) -> CredentialStore:
    """Open the vault and check the password, so a typo can never write an entry the broker cannot read."""
    try:
        store = CredentialStore(vault or config.credentials_path, _password(master_password))
        store.verify()
    except CredentialVersionError as exc:
        raise ConfigError(str(exc)) from None
    except (CredentialDecryptionError, KeyError, ValueError, TypeError, AttributeError):
        raise ConfigError("could not unlock saved credentials. Enter the original master password; "
                          "if it is correct, the credential file may be damaged.") from None
    return store


@contextlib.contextmanager
def _editable_store(config: Config, master_password: str | None):
    """The vault, held exclusively: a running broker would overwrite a change made behind its back."""
    # Follow links once, so the file that is opened is the one that is locked even if a link changes meanwhile.
    vault = os.path.realpath(config.credentials_path)
    try:
        lock = CredentialProcessLock(vault + ".broker.lock").__enter__()
    except ConfigError as exc:
        raise ConfigError(f"{exc} Stop the broker, then run this command again.") from None
    try:
        yield _open_store(config, master_password, vault)
    finally:
        lock.__exit__(None, None, None)


def _credential_value() -> str:
    value = os.environ.get("AGENTGATE_CRED_VALUE")
    if value:
        return value
    if sys.stdin.isatty():
        return getpass.getpass("Credential value: ")
    return sys.stdin.readline().rstrip("\r\n")


def _new_password() -> str:
    """Read the new master password: twice from a terminal, or one line from stdin."""
    if sys.stdin.isatty():
        password = getpass.getpass("New master password: ")
        if password != getpass.getpass("Repeat the new master password: "):
            raise ConfigError("The new passwords did not match. Nothing was changed.")
    else:
        password = sys.stdin.readline().rstrip("\r\n")
    # The upper limit and NUL rule match what the macOS Keychain helper can save.
    if len(password) < 8 or len(password.encode("utf-8")) > 4096 or "\x00" in password:
        raise ConfigError("The new master password must be 8 to 4096 characters. Nothing was changed.")
    return password


def run(
    argv: list[str],
    config: Config | None = None,
    master_password: str | None = None,
) -> int:
    if config is None:
        try:
            config = Config.from_env()
        except ConfigError as exc:
            print(f"[AgentGate] configuration error: {exc}", file=sys.stderr)
            return 2
    args = build_parser().parse_args(argv)
    try:
        return _run(args, config, master_password)
    except ConfigError as exc:
        print(f"[AgentGate] {exc}", file=sys.stderr)
        return 1


def _log_check(config: Config, store: CredentialStore) -> int:
    if KEY_NAME not in store.list_names():
        print("This audit log has no seals yet. AgentGate adds them from its next start.", file=sys.stderr)
        return 1
    try:
        found = open_log(config.logs_path, store).check()
    except OSError:
        raise ConfigError("could not read the audit log. Check its permissions.") from None
    print(f"records checked: {found['checked']}")
    if found["unsealed"]:
        print(f"older records without a seal, which cannot be checked: {found['unsealed']}")
    for problem in found["problems"]:
        print(f"PROBLEM: {problem}", file=sys.stderr)
    if found["more_problems"]:
        print(f"PROBLEM: and {found['more_problems']} more", file=sys.stderr)
    if found["problems"]:
        return 1
    print("nothing was changed or removed")
    return 0


def _run(args: argparse.Namespace, config: Config, master_password: str | None) -> int:
    if args.command == "mcp-token-create":
        from broker.http_auth import create_token_file
        try:
            create_token_file(args.path)
        except OSError:
            print("Could not create the MCP token file. Check permissions and use a new path.", file=sys.stderr)
            return 1
        print("Private MCP token file created. Its value is not displayed.")
        return 0

    if args.command == "gmail-connect":
        from broker.accounts import clash
        from broker.connections import ACCOUNT_NAME, TOKEN_NAME, CaptureStore
        from broker.integrations.gmail import GmailSetupError, connect
        try:
            with _editable_store(config, master_password) as store:
                signed_in = CaptureStore()
                account = connect(args.client_file, signed_in)
                problem = clash(store, 'gmail', TOKEN_NAME, ACCOUNT_NAME, account, account='')
                if problem is not None:
                    raise GmailSetupError(problem)
                store.update({TOKEN_NAME: signed_in.values[TOKEN_NAME], ACCOUNT_NAME: json.dumps({'email': account})})
        except ConfigError:
            raise
        except GmailSetupError as exc:
            print(f"Gmail connection failed. {exc}", file=sys.stderr)
            return 1
        except Exception:
            print("Gmail connection failed. Check the client file, permissions, and browser consent.", file=sys.stderr)
            return 1
        print(f"Gmail connected: {account}. Restart the broker to use this connection.")
        return 0

    if args.command == "gmail-disconnect":
        from broker.connections import ACCOUNT_NAME, TOKEN_NAME
        with _editable_store(config, master_password) as store:
            store.update({}, delete=(TOKEN_NAME, ACCOUNT_NAME))
        print("Local Gmail authorization removed. Stop running brokers and revoke access in your Google account to disconnect fully.")
        return 0

    if args.command == "cred-store":
        if not args.name or len(args.name) > 256 or not args.name.isprintable() or args.name.startswith(INTERNAL_PREFIX):
            print("credential name must be 1-256 printable characters and must not start with "
                  f"'{INTERNAL_PREFIX}'", file=sys.stderr)
            return 1
        if reserved_for_actions(args.name):
            print("this name belongs to an AgentGate action; choose another name for the key", file=sys.stderr)
            return 1
        with _editable_store(config, master_password) as store:
            value = _credential_value()
            if not value:
                print("no credential value was given; nothing was stored", file=sys.stderr)
                return 1
            store.store(args.name, value)
        print(f"stored credential '{args.name}'")
        return 0

    if args.command == "cred-delete":
        try:
            with _editable_store(config, master_password) as store:
                store.delete(args.name)
        except KeyError:
            print(f"no such credential '{args.name}'", file=sys.stderr)
            return 1
        print(f"deleted credential '{args.name}'")
        return 0

    if args.command == "password-change":
        if not os.path.exists(config.credentials_path):
            print("There is no credential file yet. The first broker start sets the master password.", file=sys.stderr)
            return 1
        with _editable_store(config, master_password) as store:
            try:
                store.change_password(_new_password())
            except (OSError, CredentialDecryptionError):
                print("Could not save the re-encrypted credentials. The old password still works.", file=sys.stderr)
                return 1
        print("Master password changed. Use the new one the next time the broker starts, "
              "and update AGENTGATE_MASTER_PASSWORD if you set it.")
        if sys.platform == "darwin":
            print("If AgentGate starts at login, open AgentGate.app and choose \"Set up saved unlock…\" "
                  "to save the new password.")
        print("Old backups of the credential file still open with the old password.")
        return 0

    if args.command == "cred-list":
        names = _open_store(config, master_password).list_names()
        for name in names:
            print(name)
        return 0

    if args.command == "log-check":
        return _log_check(config, _open_store(config, master_password))

    if args.command == "policy-validate":
        errors = PolicyEngine.validate_file(config.policies_path)
        if errors:
            for e in errors:
                print(f"INVALID: {e}", file=sys.stderr)
            return 1
        for warning in PolicyEngine.from_file(config.policies_path).warnings():
            print(f"WARNING: {warning}", file=sys.stderr)
        print("policy file is valid")
        return 0

    if args.command == "status":
        print(f"mode: {state.read_mode(config.state_path)}")
        try:
            print(f"policies: {len(PolicyEngine.from_file(config.policies_path).list_policies())}")
        except PolicyError as exc:
            print(f"INVALID: {exc}", file=sys.stderr)
            return 1
        return 0

    return 2


def main() -> None:
    raise SystemExit(run(sys.argv[1:]))


if __name__ == "__main__":
    main()
