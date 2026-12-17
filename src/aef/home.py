"""The per-run directory with the key file and CA bundle."""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import shutil
import stat
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from aef.errors import AefError

FAKE_ACCESS_KEY_ID = "FAKE" * 5
FAKE_SECRET_ACCESS_KEY = "fake" * 10
AWS_KEY_PREFIXES = (
    "ABIA",
    "ACCA",
    "AGPA",
    "AIDA",
    "AIPA",
    "AKIA",
    "ANPA",
    "ANVA",
    "APKA",
    "AROA",
    "ASCA",
    "ASIA",
)
KEY_FILE_NAME = "credentials"
CA_FILE_NAME = "ca.pem"
MAX_CA_BYTES = 64 * 1024

_RUN_PREFIX = "aef-run-"
_ACCESS_KEY_RE = re.compile(r"[A-Za-z0-9+/_-]{1,128}")
_SECRET_KEY_RE = re.compile(r"[A-Za-z0-9+/_-]{1,256}")
_CA_START = b"-----BEGIN CERTIFICATE-----"
_LOOSE_BITS = stat.S_IWGRP | stat.S_IWOTH
_DIR_MODE = 0o700
_FILE_MODE = 0o600
_MAX_CREATE_TRIES = 16


@dataclass(frozen=True)
class RunHome:
    root: Path
    key_file: Path
    ca_file: Path


def _absolute(path: Path) -> Path:
    """`path` against the current directory, lexically: no link is resolved."""
    return path if path.is_absolute() else Path.cwd() / path


def _walk_for_links(path: Path) -> list[Path]:
    """Walk `path` and its parents upwards, refusing any symbolic link.

    Stops at the first existing directory the current user does not own (the system's part of the
    tree). Returns the components that do not exist yet, deepest first.
    """
    uid = os.getuid()
    missing: list[Path] = []
    for component in (path, *path.parents):
        try:
            info = component.lstat()
        except FileNotFoundError:
            missing.append(component)
            continue
        except OSError as exc:
            raise AefError(f"cannot inspect {component}: {exc.strerror or exc}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise AefError(f"{component} is a symbolic link; refusing to use a path through it")
        if stat.S_ISDIR(info.st_mode) and info.st_uid != uid:
            break
    return missing


def _check_keys(access_key: str, secret_key: str) -> None:
    if not _ACCESS_KEY_RE.fullmatch(access_key):
        raise AefError("the access key must be 1 to 128 characters of A-Z a-z 0-9 + / _ -")
    if not _SECRET_KEY_RE.fullmatch(secret_key):
        raise AefError("the secret key must be 1 to 256 characters of A-Z a-z 0-9 + / _ -")
    upper = access_key.upper()
    for prefix in AWS_KEY_PREFIXES:
        if upper.startswith(prefix):
            raise AefError(
                f"the access key starts with the AWS-issued prefix {prefix}; use a fake key"
            )


def _check_ca(ca_cert_pem: bytes) -> None:
    limit = MAX_CA_BYTES
    if len(ca_cert_pem) > limit:
        raise AefError(f"the CA bundle is too large ({len(ca_cert_pem)} bytes, limit {limit})")
    if not ca_cert_pem.startswith(_CA_START):
        raise AefError("the CA bundle must start with -----BEGIN CERTIFICATE-----")
    if b"PRIVATE KEY" in ca_cert_pem:
        raise AefError("the CA bundle contains a private key; it must hold certificates only")


def _check_base(base: Path) -> list[Path]:
    """Validate the base directory; return the directories still to create, outermost first."""
    missing = _walk_for_links(base)
    if base not in missing:
        info = base.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise AefError(f"the run base {base} is not a directory")
        if info.st_uid != os.getuid():
            raise AefError(f"the run base {base} is not owned by the current user")
        if info.st_mode & _LOOSE_BITS:
            raise AefError(f"the run base {base} is group- or other-writable")
    for component in missing:
        parent = component.parent
        if parent not in missing:
            try:
                info = parent.lstat()
            except OSError as exc:
                raise AefError(f"cannot inspect {parent}: {exc.strerror or exc}") from exc
            if not stat.S_ISDIR(info.st_mode):
                raise AefError(f"{parent} is not a directory")
    return list(reversed(missing))


def _open_dir(path: Path, dir_fd: int | None = None) -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    return os.open(path, flags, dir_fd=dir_fd)


def _make_private_dir(path: Path) -> None:
    """Create one directory with mode 0700 whatever the umask; never follow a link."""
    try:
        os.mkdir(path, _DIR_MODE)
    except FileExistsError:
        # Someone else made it meanwhile: accept only a private directory of ours.
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise AefError(f"{path} is a symbolic link") from None
        if not stat.S_ISDIR(info.st_mode):
            raise AefError(f"{path} is not a directory") from None
        if info.st_uid != os.getuid() or info.st_mode & _LOOSE_BITS:
            raise AefError(f"{path} is group- or other-writable or not owned by you") from None
        return
    fd = _open_dir(path)
    try:
        os.fchmod(fd, _DIR_MODE)
    finally:
        os.close(fd)


def _write_private(dir_fd: int, name: str, data: bytes) -> None:
    """Write `name` inside `dir_fd`: created exclusively, no link followed, mode 0600."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(name, flags, _FILE_MODE, dir_fd=dir_fd)
    with os.fdopen(fd, "wb") as handle:
        os.fchmod(handle.fileno(), _FILE_MODE)
        handle.write(data)


def _make_run_dir(base: Path) -> Path:
    for _ in range(_MAX_CREATE_TRIES):
        root = base / f"{_RUN_PREFIX}{secrets.token_hex(8)}"
        try:
            os.mkdir(root, _DIR_MODE)
        except FileExistsError:
            continue
        return root
    raise AefError(f"could not create a fresh run directory in {base}")


def _remove_tree(root: Path) -> None:
    try:
        info = root.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode):
        raise AefError(f"{root} is a symbolic link; not removing it")
    if not stat.S_ISDIR(info.st_mode):
        raise AefError(f"{root} is not a directory; not removing it")
    try:
        shutil.rmtree(root)
    except FileNotFoundError:
        return


def check_trusted(path: Path) -> None:
    path = _absolute(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise AefError(f"{path} does not exist") from None
    except OSError as exc:
        raise AefError(f"cannot inspect {path}: {exc.strerror or exc}") from exc
    _walk_for_links(path)
    if not stat.S_ISREG(info.st_mode):
        raise AefError(f"{path} is not a regular file")
    uid = os.getuid()
    parent = path.parent
    try:
        parent_info = parent.lstat()
    except OSError as exc:
        raise AefError(f"cannot inspect {parent}: {exc.strerror or exc}") from exc
    for where, what in ((path, info), (parent, parent_info)):
        if what.st_uid != uid:
            raise AefError(f"{where} is not owned by the current user")
        if what.st_mode & _LOOSE_BITS:
            raise AefError(f"{where} is group- or other-writable")


def create_home(
    ca_cert_pem: bytes,
    *,
    base: Path | None = None,
    access_key: str = FAKE_ACCESS_KEY_ID,
    secret_key: str = FAKE_SECRET_ACCESS_KEY,
) -> RunHome:
    _check_keys(access_key, secret_key)
    _check_ca(ca_cert_pem)
    where = _absolute(base) if base is not None else Path.home() / ".cache" / "aef" / "runs"
    try:
        to_create = _check_base(where)
        for directory in to_create:
            _make_private_dir(directory)
        root = _make_run_dir(where)
    except OSError as exc:
        raise AefError(
            f"cannot create the run directory in {where}: {exc.strerror or exc}"
        ) from exc
    credentials = f"aws_access_key_id={access_key}\naws_secret_access_key={secret_key}\n"
    done = False
    try:
        dir_fd = _open_dir(root)
        try:
            os.fchmod(dir_fd, _DIR_MODE)
            _write_private(dir_fd, KEY_FILE_NAME, credentials.encode("ascii"))
            _write_private(dir_fd, CA_FILE_NAME, ca_cert_pem)
        finally:
            os.close(dir_fd)
        done = True
    except OSError as exc:
        raise AefError(f"cannot write the run directory {root}: {exc.strerror or exc}") from exc
    finally:
        if not done:
            with contextlib.suppress(OSError, AefError):
                _remove_tree(root)
    return RunHome(root, root / KEY_FILE_NAME, root / CA_FILE_NAME)


def remove_home(home: RunHome) -> None:
    if not home.root.name.startswith(_RUN_PREFIX):
        raise ValueError(f"not a run directory (name must start with {_RUN_PREFIX}): {home.root}")
    try:
        _remove_tree(home.root)
    except OSError as exc:
        raise AefError(f"cannot remove {home.root}: {exc.strerror or exc}") from exc


@contextmanager
def run_home(
    ca_cert_pem: bytes,
    *,
    base: Path | None = None,
    access_key: str = FAKE_ACCESS_KEY_ID,
    secret_key: str = FAKE_SECRET_ACCESS_KEY,
) -> Generator[RunHome, None, None]:
    made = create_home(ca_cert_pem, base=base, access_key=access_key, secret_key=secret_key)
    completed = False
    try:
        yield made
        completed = True
    finally:
        if completed:
            remove_home(made)
        else:
            # The body's exception passes through; a cleanup failure must not replace it.
            with contextlib.suppress(OSError, AefError):
                remove_home(made)
