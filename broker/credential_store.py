from __future__ import annotations

import base64
import json
import os
import threading
import tempfile

from argon2.low_level import Type, hash_secret_raw
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from broker.access_list import clear_access_list

# Argon2id parameters (interactive-grade; tune up for production hardware).
_ARGON2_TIME_COST = 3
_ARGON2_MEMORY_COST = 64 * 1024  # KiB
_ARGON2_PARALLELISM = 4
_KEY_LEN = 32  # AES-256
_SALT_LEN = 16
_NONCE_LEN = 12  # 96-bit GCM nonce


# Version 2 seals each entry together with its name, so entries cannot be renamed or swapped in the file.
# Files without a version are from before that.
_VERSION = 2


class CredentialDecryptionError(Exception):
    """Raised when a credential cannot be decrypted (wrong key or tampering)."""


class CredentialVersionError(ValueError):
    """Raised for a file that a newer AgentGate saved."""


def _b64e(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"))


def _bound_to(name: str) -> bytes:
    # A name typed in a terminal can hold bytes that are not text, and older files may have one.
    return name.encode("utf-8", "surrogatepass")


class CredentialStore:
    def __init__(self, path: str, master_password: str, check_open=None) -> None:
        """check_open gets the descriptor of an existing file before it is read, and raises to refuse it."""
        self._lock = threading.RLock()
        # Saving replaces the file. Follow a link first, or it would replace the link and leave the real file behind.
        self._path = os.path.realpath(path)
        self._password = master_password.encode("utf-8")
        saved = self._load(check_open)
        self._data = ({"version": _VERSION, "salt": _b64e(os.urandom(_SALT_LEN)), "credentials": {}}
                      if saved is None else saved)
        self._key = self._derive_key(_b64d(self._data["salt"]))
        if saved is None:
            self._write(self._data)

    # --- persistence -----------------------------------------------------
    def _load(self, check_open=None) -> dict | None:
        """The saved file, or None when there is none yet."""
        try:
            # Without O_NONBLOCK a pipe at this path would hang before check_open could refuse it.
            fd = os.open(self._path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
        except FileNotFoundError:
            return None
        try:
            if check_open is not None:
                check_open(fd)
            with open(fd, "r", encoding="utf-8", closefd=False) as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                raise ValueError("the saved credentials file does not hold credentials")
            if "version" in data and data["version"] != _VERSION:
                raise CredentialVersionError("A newer AgentGate saved these credentials. Update AgentGate to open them.")
            return data
        finally:
            os.close(fd)

    def _write(self, data: dict, check=None) -> None:
        directory = os.path.dirname(os.path.abspath(self._path))
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix='.agentgate-credentials-', dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                clear_access_list(stream.fileno())
                json.dump(data, stream, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            if check is not None:
                check(temporary)
            os.replace(temporary, self._path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _derive_key(self, salt: bytes, password: bytes | None = None) -> bytes:
        return hash_secret_raw(
            secret=self._password if password is None else password,
            salt=salt,
            time_cost=_ARGON2_TIME_COST,
            memory_cost=_ARGON2_MEMORY_COST,
            parallelism=_ARGON2_PARALLELISM,
            hash_len=_KEY_LEN,
            type=Type.ID,
        )

    @staticmethod
    def _seal(key: bytes, name: str, value: str, bound: bool) -> dict:
        nonce = os.urandom(_NONCE_LEN)
        ciphertext = AESGCM(key).encrypt(nonce, value.encode("utf-8"), _bound_to(name) if bound else None)
        return {"nonce": _b64e(nonce), "ciphertext": _b64e(ciphertext)}

    # --- public API ------------------------------------------------------
    @property
    def bound(self) -> bool:
        """Whether every entry is sealed together with its name."""
        return "version" in self._data

    def update(self, values: dict[str, str], *, delete=()) -> None:
        """Persist a complete encrypted candidate before publishing it in memory."""
        with self._lock:
            entries = dict(self._data["credentials"])
            for name in delete:
                entries.pop(name, None)
            for name, value in values.items():
                entries[name] = self._seal(self._key, name, value, self.bound)
            candidate = {**self._data, "credentials": entries}
            self._write(candidate)
            self._data = candidate

    def store(self, name: str, value: str) -> None:
        self.update({name: value})

    def retrieve(self, name: str) -> str:
        with self._lock:
            if name not in self._data["credentials"]:
                raise KeyError(name)
            entry = self._data["credentials"][name]
            try:
                plaintext = AESGCM(self._key).decrypt(
                    _b64d(entry["nonce"]), _b64d(entry["ciphertext"]),
                    _bound_to(name) if self.bound else None
                )
            except InvalidTag as exc:
                raise CredentialDecryptionError(
                    f"could not decrypt credential '{name}' (wrong password or tampered store)"
                ) from exc
            return plaintext.decode("utf-8")

    def delete(self, name: str) -> None:
        with self._lock:
            if name not in self._data["credentials"]:
                raise KeyError(name)
            self.update({}, delete=(name,))

    def verify(self) -> None:
        """Raise unless every saved credential decrypts. Opening a store alone does not check the password."""
        with self._lock:
            for name in self._data["credentials"]:
                self.retrieve(name)

    def change_password(self, new_password: str) -> None:
        """Re-encrypt every credential under a new password and salt, replacing the file in one step."""
        self._reseal(new_password.encode("utf-8"))

    def bind_names(self) -> None:
        """Seal the entries of an older file with their names. Only the holder of the vault lock may call this.

        The new salt gives a new key, so an entry copied from the old file can never be put back.
        """
        with self._lock:
            if not self.bound:
                self._reseal(self._password)

    def _reseal(self, password: bytes) -> None:
        with self._lock:
            plaintext = {name: self.retrieve(name) for name in self._data["credentials"]}
            salt = os.urandom(_SALT_LEN)
            key = self._derive_key(salt, password)
            entries = {name: self._seal(key, name, value, True) for name, value in plaintext.items()}
            candidate = {**self._data, "version": _VERSION, "salt": _b64e(salt), "credentials": entries}

            def check(path: str) -> None:
                # Read the new file back before it replaces the only copy.
                saved = CredentialStore(path, password.decode("utf-8"))
                if {name: saved.retrieve(name) for name in saved.list_names()} != plaintext:
                    raise CredentialDecryptionError("the re-encrypted credentials could not be read back")
            self._write(candidate, check)
            self._data, self._key, self._password = candidate, key, password

    def list_names(self) -> list[str]:
        with self._lock:
            return sorted(self._data["credentials"].keys())
