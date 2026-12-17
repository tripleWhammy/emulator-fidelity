"""B14: SubprocessProcess and SystemClock."""

from __future__ import annotations

import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from aef.errors import AefError
from aef.system import MAX_CAPTURE_CHARS, ProcessResult, SubprocessProcess, SystemClock

PY = sys.executable


def test_o11_b14_run_captures_output_and_exit_code() -> None:
    code = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"
    result = SubprocessProcess().run([PY, "-c", code], timeout_s=30)
    assert result == ProcessResult(returncode=3, stdout="out\n", stderr="err\n")


def test_o11_b14_timeout_kills_the_process_and_returns_none() -> None:
    started = time.monotonic()
    result = SubprocessProcess().run([PY, "-c", "import time; time.sleep(60)"], timeout_s=0.5)
    assert result.returncode is None
    assert time.monotonic() - started < 20


def test_o11_b14_timeout_keeps_output_written_before_the_kill() -> None:
    code = "import sys, time; print('early', flush=True); time.sleep(60)"
    result = SubprocessProcess().run([PY, "-c", code], timeout_s=4.0)
    assert result.returncode is None
    assert "early" in result.stdout


def test_o11_b14_timeout_does_not_wait_for_a_grandchild_holding_the_pipes(tmp_path: Path) -> None:
    marker = tmp_path / "grandchild-survived"
    grandchild = (
        f"import time, pathlib; time.sleep(6); pathlib.Path({str(marker)!r}).write_text('x')"
    )
    code = (
        "import subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}]); time.sleep(60)"
    )
    started = time.monotonic()
    result = SubprocessProcess().run([PY, "-c", code], timeout_s=1.0)
    assert result.returncode is None
    assert time.monotonic() - started < 5.5
    time.sleep(max(0.0, 7.5 - (time.monotonic() - started)))
    assert not marker.exists(), "the grandchild outlived the kill"


def test_o11_b14_missing_program_is_a_tool_error() -> None:
    with pytest.raises(AefError, match="aef-no-such-program"):
        SubprocessProcess().run(["aef-no-such-program", "--version"], timeout_s=5)


def test_o11_b14_empty_argv_is_rejected() -> None:
    with pytest.raises(ValueError):
        SubprocessProcess().run([], timeout_s=5)


@pytest.mark.parametrize("timeout_s", [0, -1.0])
def test_o11_b14_timeout_must_be_positive(timeout_s: float) -> None:
    with pytest.raises(ValueError):
        SubprocessProcess().run([PY, "-c", "pass"], timeout_s=timeout_s)


def test_o11_b14_env_replaces_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AEF_OUTER", "leaks")
    code = "import os; print(os.environ.get('AEF_OUTER'), os.environ.get('AEF_INNER'))"
    result = SubprocessProcess().run([PY, "-c", code], timeout_s=30, env={"AEF_INNER": "1"})
    assert result.stdout == "None 1\n"


def test_o11_b14_env_none_inherits_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AEF_OUTER", "seen")
    code = "import os; print(os.environ.get('AEF_OUTER'))"
    result = SubprocessProcess().run([PY, "-c", code], timeout_s=30)
    assert result.stdout == "seen\n"


def test_o11_b14_cwd_is_honoured(tmp_path: Path) -> None:
    result = SubprocessProcess().run(
        [PY, "-c", "import os; print(os.getcwd())"], timeout_s=30, cwd=tmp_path
    )
    assert Path(result.stdout.strip()).resolve() == tmp_path.resolve()


def test_o11_b14_arguments_never_reach_a_shell(tmp_path: Path) -> None:
    hostile = f"$(touch {tmp_path}/pwned); echo `id` > {tmp_path}/pwned2"
    result = SubprocessProcess().run(
        [PY, "-c", "import sys; print(sys.argv[1])", hostile], timeout_s=30
    )
    assert result.stdout == hostile + "\n"
    assert list(tmp_path.iterdir()) == []


def test_o11_b14_stdin_is_closed_so_a_reader_does_not_hang() -> None:
    code = "import sys; print(repr(sys.stdin.read()))"
    result = SubprocessProcess().run([PY, "-c", code], timeout_s=30)
    assert result.stdout == "''\n"


def test_o11_b14_oversized_output_keeps_only_the_tail() -> None:
    code = f"import sys; sys.stdout.write('a' * {MAX_CAPTURE_CHARS + 5000} + 'END')"
    result = SubprocessProcess().run([PY, "-c", code], timeout_s=60)
    assert len(result.stdout) == MAX_CAPTURE_CHARS
    assert result.stdout.endswith("END")


def test_o11_b14_undecodable_output_does_not_raise() -> None:
    code = "import sys; sys.stdout.buffer.write(b'ok \\xff\\xfe end')"
    result = SubprocessProcess().run([PY, "-c", code], timeout_s=30)
    assert result.returncode == 0
    assert result.stdout.startswith("ok ") and result.stdout.endswith(" end")


def test_o11_b14_clock_monotonic_moves_forward_across_sleep() -> None:
    clock = SystemClock()
    before = clock.monotonic()
    clock.sleep(0.02)
    assert clock.monotonic() - before >= 0.02


def test_o11_b14_clock_utc_now_is_aware_utc() -> None:
    now = SystemClock().utc_now()
    assert now.tzinfo is not None and now.utcoffset() == timedelta(0)
    assert abs(now - datetime.now(UTC)) < timedelta(seconds=5)


def test_o11_b14_clock_rejects_a_negative_sleep() -> None:
    with pytest.raises(ValueError):
        SystemClock().sleep(-0.1)
