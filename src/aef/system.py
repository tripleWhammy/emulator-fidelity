"""Processes and the clock behind protocols."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Protocol

from aef.errors import AefError

MAX_CAPTURE_CHARS = 1_000_000
_PIPE_JOIN_S = 3.0
_READ_CHUNK = 65536
_MAX_UTF8_BYTES_PER_CHAR = 4


class _TailReader(threading.Thread):
    """Drains one pipe, keeping only the last `limit` characters' worth of bytes."""

    def __init__(self, stream: IO[bytes], limit: int) -> None:
        super().__init__(daemon=True)
        self._stream = stream
        self._keep = limit * _MAX_UTF8_BYTES_PER_CHAR
        self._limit = limit
        self._buf: bytearray = bytearray()

    def run(self) -> None:
        try:
            while True:
                chunk = os.read(self._stream.fileno(), _READ_CHUNK)
                if not chunk:
                    return
                self._buf += chunk
                if len(self._buf) > 2 * self._keep:
                    del self._buf[: len(self._buf) - self._keep]
        except (OSError, ValueError):
            return

    def text(self) -> str:
        data = bytes(self._buf[-self._keep :])
        return data.decode("utf-8", errors="replace")[-self._limit :]


def _kill_group(pid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGKILL)


@dataclass(frozen=True)
class ProcessResult:
    returncode: int | None  # None: killed after timeout_s
    stdout: str
    stderr: str


class Process(Protocol):
    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_s: float,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
    ) -> ProcessResult: ...


class Clock(Protocol):
    def monotonic(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...

    def utc_now(self) -> datetime: ...


class SubprocessProcess:
    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_s: float,
        env: Mapping[str, str] | None = None,
        cwd: Path | None = None,
    ) -> ProcessResult:
        if not argv:
            raise ValueError("argv must not be empty")
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        limit = MAX_CAPTURE_CHARS
        try:
            proc = subprocess.Popen(
                list(argv),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=None if env is None else dict(env),
                cwd=cwd,
                shell=False,
                start_new_session=True,
            )
        except OSError as exc:
            raise AefError(f"cannot start {argv[0]}: {exc.strerror or exc}") from exc
        assert proc.stdout is not None and proc.stderr is not None
        out, err = proc.stdout, proc.stderr
        readers = (_TailReader(out, limit), _TailReader(err, limit))
        for reader in readers:
            reader.start()
        returncode: int | None
        try:
            returncode = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            returncode = None
        finally:
            # Also reached on KeyboardInterrupt: never leave the group running.
            if proc.poll() is None:
                _kill_group(proc.pid)
        if returncode is None:
            proc.wait()
        deadline = time.monotonic() + _PIPE_JOIN_S
        for reader in readers:
            reader.join(max(0.0, deadline - time.monotonic()))
        if any(reader.is_alive() for reader in readers):
            # A process outside the group still holds a pipe: stop waiting for it.
            _kill_group(proc.pid)
        for stream in (proc.stdout, proc.stderr):
            with contextlib.suppress(OSError, ValueError):
                stream.close()
        return ProcessResult(returncode, readers[0].text(), readers[1].text())


class SystemClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("seconds must not be negative")
        time.sleep(seconds)

    def utc_now(self) -> datetime:
        return datetime.now(UTC)
