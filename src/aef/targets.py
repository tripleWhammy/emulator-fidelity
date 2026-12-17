"""The targets file: model and validation."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import yaml

from aef.errors import AefError
from aef.home import AWS_KEY_PREFIXES

TLS_FRONT = "front"
TLS_NATIVE = "native"
MAX_TARGETS_BYTES = 1024 * 1024
MAX_TARGETS = 64
DEFAULT_START_TIMEOUT_S = 60.0
# The one value a targets file may give instead of a digest: a target whose image the operator
# builds on their own machine (the AWS Emulator) and has not pinned yet. Listed, never run.
DIGEST_UNSET = "TODO (operator)"


@dataclass(frozen=True)
class Health:
    path: str
    status: int


@dataclass(frozen=True)
class Target:
    """`digest` is empty while the targets file gives `DIGEST_UNSET`."""

    name: str
    image: str
    digest: str
    port: int
    health: Health
    services: tuple[str, ...]
    tls: str
    licence: str
    version: str = ""
    ca_file: str | None = None
    start_timeout_s: float = DEFAULT_START_TIMEOUT_S
    access_key: str | None = None
    secret_key: str | None = None


_NAME = r"[a-z0-9][a-z0-9-]{0,31}"
_IMAGE = r"[A-Za-z0-9][A-Za-z0-9._/:-]*"
_DIGEST = r"sha256:[0-9a-f]{64}"
_HEALTH_PATH = r"/[A-Za-z0-9._/~-]*"
_KEY_CHARS = r"[A-Za-z0-9+/_-]"
_ENTRY_KEYS = frozenset(
    {
        "name",
        "image",
        "digest",
        "port",
        "health",
        "services",
        "tls",
        "licence",
        "version",
        "ca_file",
        "start_timeout_s",
        "access_key",
        "secret_key",
    }
)


def parse_targets(text: str) -> tuple[Target, ...]:
    entries = _entries(_load_yaml(text))
    parsed: list[Target] = []
    seen: set[str] = set()
    for position, entry in enumerate(entries, start=1):
        target = _parse_entry(entry, position)
        if target.name in seen:
            raise AefError(f"target {target.name}: name is used more than once")
        seen.add(target.name)
        parsed.append(target)
    return tuple(parsed)


def load_targets(path: Path) -> tuple[Target, ...]:
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_TARGETS_BYTES + 1)
    except OSError as error:
        raise AefError(f"cannot read targets file {path}: {error.strerror}") from error
    if len(data) > MAX_TARGETS_BYTES:
        raise AefError(f"targets file {path} is too large (over {MAX_TARGETS_BYTES} bytes)")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise AefError(f"targets file {path} is not valid UTF-8") from error
    return parse_targets(text)


def get_target(targets: Sequence[Target], name: str) -> Target:
    for target in targets:
        if target.name == name:
            return target
    known = ", ".join(target.name for target in targets)
    raise AefError(f"unknown target {name!r} (known targets: {known})")


def require_digest(target: Target) -> None:
    """Refuses a target whose digest is still `DIGEST_UNSET`: it cannot be started or scored."""
    if not target.digest:
        raise AefError(
            f"target {target.name}: no digest is set (the targets file says {DIGEST_UNSET!r}); "
            "build the image on this machine, push it to a local registry and put the digest "
            "that docker push prints in the targets file (see docs/calibration.md)"
        )


def render_targets(targets: Sequence[Target], fmt: str) -> str:
    ordered = sorted(targets, key=lambda target: target.name)
    if fmt == "md":
        lines = ["| name | image | digest | services |", "|---|---|---|---|"]
        lines += [
            f"| {t.name} | {t.image} | {t.digest or DIGEST_UNSET} | {', '.join(t.services)} |"
            for t in ordered
        ]
        return "".join(f"{line}\n" for line in lines)
    if fmt == "json":
        rows = [
            {
                "name": t.name,
                "image": t.image,
                "digest": t.digest or None,
                "services": list(t.services),
            }
            for t in ordered
        ]
        return json.dumps(rows, indent=2) + "\n"
    raise ValueError(f"unknown format: {fmt!r}")


def _load_yaml(text: str) -> object:
    if not text.strip():
        raise AefError("targets file is empty")
    try:
        return cast(object, yaml.safe_load(text))
    # Besides YAMLError, the safe constructors leak ValueError, KeyError and others.
    except Exception as error:
        detail = " ".join(str(error).split())
        raise AefError(f"targets file is not valid YAML: {detail}") from error


def _entries(document: object) -> list[object]:
    if not isinstance(document, dict):
        raise AefError("targets file: the top level must be a mapping")
    top = cast(dict[object, object], document)
    version = top.get("version")
    if type(version) is not int or version != 1:
        raise AefError("targets file: version must be the integer 1")
    entries = top.get("targets")
    if not isinstance(entries, list) or not entries:
        raise AefError("targets file: targets must be a non-empty list")
    for key in top:
        if key not in ("version", "targets"):
            raise AefError(f"targets file: unknown key {key!r}")
    found = cast(list[object], entries)
    if len(found) > MAX_TARGETS:
        raise AefError(f"targets file: too many targets (at most {MAX_TARGETS})")
    return found


def _parse_entry(entry: object, position: int) -> Target:
    if not isinstance(entry, dict):
        raise AefError(f"target #{position}: the entry must be a mapping")
    fields = cast(dict[object, object], entry)
    name = fields.get("name")
    if not isinstance(name, str) or not re.fullmatch(_NAME, name):
        raise AefError(f"target #{position}: name must match {_NAME}")
    where = f"target {name}"
    for key in fields:
        if key not in _ENTRY_KEYS:
            raise AefError(f"{where}: unknown key {key!r}")

    image = _matching(fields, "image", _IMAGE, where)
    digest = (
        "" if fields.get("digest") == DIGEST_UNSET else _matching(fields, "digest", _DIGEST, where)
    )
    port = fields.get("port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise AefError(f"{where}: port must be an integer from 1 to 65535")
    health = _health(fields.get("health"), where)
    services = _services(fields.get("services"), where)
    tls = fields.get("tls")
    if not isinstance(tls, str) or tls not in (TLS_FRONT, TLS_NATIVE):
        raise AefError(f"{where}: tls must be {TLS_FRONT} or {TLS_NATIVE}")
    licence = _non_empty(fields, "licence", where)
    version = fields.get("version", "")
    if not isinstance(version, str):
        raise AefError(f"{where}: version must be a string")

    ca_file = None
    if tls == TLS_NATIVE:
        ca_file = _non_empty(fields, "ca_file", where)
    elif "ca_file" in fields:
        raise AefError(f"{where}: ca_file is only allowed with tls: {TLS_NATIVE}")

    timeout = fields.get("start_timeout_s", DEFAULT_START_TIMEOUT_S)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not 0 < timeout <= 3600
    ):
        raise AefError(f"{where}: start_timeout_s must be a number over 0 and at most 3600")

    access_key, secret_key = _keys(fields, where)
    return Target(
        name=name,
        image=image,
        digest=digest,
        port=port,
        health=health,
        services=services,
        tls=tls,
        licence=licence,
        version=version,
        ca_file=ca_file,
        start_timeout_s=float(timeout),
        access_key=access_key,
        secret_key=secret_key,
    )


def _non_empty(fields: dict[object, object], key: str, where: str) -> str:
    value = fields.get(key)
    if not isinstance(value, str) or not value:
        raise AefError(f"{where}: {key} must be a non-empty string")
    return value


def _matching(fields: dict[object, object], key: str, pattern: str, where: str) -> str:
    value = fields.get(key)
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise AefError(f"{where}: {key} is required and must match {pattern}")
    return value


def _health(value: object, where: str) -> Health:
    if not isinstance(value, dict):
        raise AefError(f"{where}: health must be a mapping with path and status")
    health = cast(dict[object, object], value)
    if set(health) != {"path", "status"}:
        raise AefError(f"{where}: health must have exactly path and status")
    path = health["path"]
    if not isinstance(path, str) or not re.fullmatch(_HEALTH_PATH, path):
        raise AefError(f"{where}: health path must match {_HEALTH_PATH}")
    status = health["status"]
    if type(status) is not int or not 100 <= status <= 599:
        raise AefError(f"{where}: health status must be an integer from 100 to 599")
    return Health(path=path, status=status)


def _services(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise AefError(f"{where}: services must be a non-empty list")
    services: list[str] = []
    for item in cast(list[object], value):
        if not isinstance(item, str) or not re.fullmatch(_NAME, item):
            raise AefError(f"{where}: services entries must match {_NAME}")
        if item in services:
            raise AefError(f"{where}: services lists {item} more than once")
        services.append(item)
    return tuple(services)


def _keys(fields: dict[object, object], where: str) -> tuple[str | None, str | None]:
    if "access_key" not in fields and "secret_key" not in fields:
        return None, None
    for key in ("access_key", "secret_key"):
        if key not in fields:
            raise AefError(f"{where}: {key} is missing (set both keys or neither)")
    access_key = _matching(fields, "access_key", _KEY_CHARS + "{1,128}", where)
    secret_key = _matching(fields, "secret_key", _KEY_CHARS + "{1,256}", where)
    if access_key.upper().startswith(AWS_KEY_PREFIXES):
        raise AefError(f"{where}: access_key looks like a real AWS key")
    return access_key, secret_key
