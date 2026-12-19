"""Install and preview keys, created once and never rotated behind a paired device.

Both live in ``<hermes root>/plugin-data/hermex-push/`` (hermes-agent's per-plugin state
convention), mode 0600, created under a file lock so two gateway processes starting together
agree on one key. hermex#490 first pinned them inside the plugin's install directory, but
``hermes plugins install --force`` swaps that directory and ``remove`` deletes it, which would
unpair every phone; keys found there are migrated on first use.

- ``install_key``: 64 hex chars. The relay capability; the phone sends it on every relay call.
- ``preview_key``: 32 raw bytes. AES-256-GCM key for sealed previews; the phone's Notification
  Service Extension holds a copy and the relay never sees it.
"""

from __future__ import annotations

import base64
import os
import secrets
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

from . import PLUGIN_NAME

PREVIEW_KEY_BYTES = 32
INSTALL_KEY_HEX_CHARS = 64


def hermes_root() -> Path:
    """The root Hermes home, never a profile home. Sessions run under a profile scope
    (``HERMES_HOME=<root>/profiles/<name>``) and each profile installs its own copy of the plugin,
    but one host pairs with one phone, so every profile must share the same keys."""
    try:
        from hermes_constants import get_default_hermes_root
        return Path(get_default_hermes_root())
    except Exception:
        home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes").expanduser()
        return home.parents[1] if home.parent.name == "profiles" else home


def key_dir(home: Path | None = None) -> Path:
    return (home or hermes_root()) / "plugin-data" / PLUGIN_NAME


def legacy_key_dir(home: Path | None = None) -> Path:
    """Where the first release kept the keys: inside the plugin install directory."""
    return (home or hermes_root()) / "plugins" / PLUGIN_NAME


def _migrate_legacy_keys(directory: Path, legacy: Path) -> None:
    """Move an existing key pair out of the install directory so a reinstall cannot wipe it.
    Only a complete legacy pair moves, and never over keys that already exist."""
    names = ("install_key", "preview_key")
    if any((directory / n).exists() for n in names) or not all((legacy / n).exists() for n in names):
        return
    for name in names:
        os.replace(legacy / name, directory / name)
        os.chmod(directory / name, 0o600)


@dataclass(frozen=True)
class Keys:
    install_key: str
    preview_key: bytes

    @property
    def preview_key_b64(self) -> str:
        return base64.b64encode(self.preview_key).decode("ascii")


def _write_private(path: Path, data: bytes) -> None:
    """Atomic 0600 write: tmp file with the final mode, then rename over the target."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)


def _read_or_create(path: Path, make: "callable[[], bytes]") -> bytes:
    if path.exists():
        os.chmod(path, 0o600)
        return path.read_bytes()
    data = make()
    _write_private(path, data)
    return data


@contextmanager
def _exclusive_lock(path: Path) -> Iterator[None]:
    with open(path, "w") as fh:
        if sys.platform == "win32":
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)


def load_or_create_keys(home: Path | None = None) -> Keys:
    """Return the host's keys, generating any that are missing. Safe to call from every process."""
    directory = key_dir(home)
    directory.mkdir(parents=True, exist_ok=True)
    with _exclusive_lock(directory / ".keys.lock"):
        _migrate_legacy_keys(directory, legacy_key_dir(home))
        install = _read_or_create(
            directory / "install_key", lambda: secrets.token_hex(INSTALL_KEY_HEX_CHARS // 2).encode("ascii")
        ).decode("ascii").strip()
        preview = _read_or_create(directory / "preview_key", lambda: secrets.token_bytes(PREVIEW_KEY_BYTES))
    if len(install) != INSTALL_KEY_HEX_CHARS or len(preview) != PREVIEW_KEY_BYTES:
        raise ValueError("hermex-push key files are malformed; remove them to regenerate (this unpairs every device)")
    return Keys(install_key=install, preview_key=preview)
