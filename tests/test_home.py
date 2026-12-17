"""B07: the run directory with the key file and CA bundle."""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from pathlib import Path

import pytest

from aef import home
from aef.errors import AefError
from aef.home import (
    AWS_KEY_PREFIXES,
    CA_FILE_NAME,
    FAKE_ACCESS_KEY_ID,
    FAKE_SECRET_ACCESS_KEY,
    KEY_FILE_NAME,
    RunHome,
    check_trusted,
    create_home,
    remove_home,
    run_home,
)
from tests.fakes import CERT_PEM


def mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def assert_private(path: Path) -> None:
    info = path.lstat()
    assert not stat.S_ISLNK(info.st_mode), path
    assert info.st_uid == os.getuid(), path
    assert stat.S_IMODE(info.st_mode) & 0o022 == 0, path


@pytest.fixture
def base(tmp_path: Path) -> Path:
    path = tmp_path / "runs"
    path.mkdir(mode=0o700)
    return path


@pytest.fixture
def loose_umask() -> Iterator[None]:
    previous = os.umask(0)
    yield
    os.umask(previous)


def test_o11_b07_ac05_files_and_directories_have_what_the_runner_checks(base: Path) -> None:
    made = create_home(CERT_PEM, base=base)
    for path in (made.key_file, made.ca_file):
        assert stat.S_ISREG(path.lstat().st_mode)
        assert_private(path)
    for directory in (made.root, base):
        assert stat.S_ISDIR(directory.lstat().st_mode)
        assert_private(directory)
    key = made.key_file.read_text().splitlines()[0].split("=", 1)[1]
    assert key == FAKE_ACCESS_KEY_ID
    assert not key.upper().startswith(AWS_KEY_PREFIXES)


def test_o11_b07_layout_and_exact_modes(base: Path) -> None:
    made = create_home(CERT_PEM, base=base)
    assert made.root.parent == base and made.root.name.startswith("aef-run-")
    assert made.key_file == made.root / KEY_FILE_NAME
    assert made.ca_file == made.root / CA_FILE_NAME
    assert sorted(p.name for p in made.root.iterdir()) == sorted([KEY_FILE_NAME, CA_FILE_NAME])
    assert (mode(made.root), mode(made.key_file), mode(made.ca_file)) == (0o700, 0o600, 0o600)


def test_o11_b07_key_file_and_ca_have_the_exact_contents(base: Path) -> None:
    made = create_home(CERT_PEM, base=base)
    assert made.key_file.read_text() == (
        f"aws_access_key_id={FAKE_ACCESS_KEY_ID}\naws_secret_access_key={FAKE_SECRET_ACCESS_KEY}\n"
    )
    assert made.ca_file.read_bytes() == CERT_PEM


def test_o11_b07_given_keys_are_written(base: Path) -> None:
    made = create_home(CERT_PEM, base=base, access_key="LOCALKEY", secret_key="localsecret")
    assert made.key_file.read_text() == (
        "aws_access_key_id=LOCALKEY\naws_secret_access_key=localsecret\n"
    )


def test_o11_b07_modes_do_not_depend_on_the_umask(base: Path, loose_umask: None) -> None:
    made = create_home(CERT_PEM, base=base)
    assert (mode(made.root), mode(made.key_file), mode(made.ca_file)) == (0o700, 0o600, 0o600)


def test_o11_b07_every_call_gets_its_own_directory(base: Path) -> None:
    first = create_home(CERT_PEM, base=base)
    second = create_home(CERT_PEM, base=base)
    assert first.root != second.root
    assert first.key_file.is_file() and second.key_file.is_file()


def test_o11_b07_a_missing_base_is_created_private(tmp_path: Path, loose_umask: None) -> None:
    target = tmp_path / "deep" / "runs"
    made = create_home(CERT_PEM, base=target)
    assert made.root.parent == target
    assert mode(target) == 0o700 and mode(tmp_path / "deep") == 0o700


def test_o11_b07_default_base_is_under_the_user_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    made = create_home(CERT_PEM)
    assert made.root.parent == tmp_path / ".cache" / "aef" / "runs"
    assert mode(made.root.parent) == 0o700


@pytest.mark.parametrize("loose", [0o777, 0o775, 0o757, 0o720])
def test_o11_b07_a_base_others_can_write_is_refused(base: Path, loose: int) -> None:
    base.chmod(loose)
    with pytest.raises(AefError, match="writable"):
        create_home(CERT_PEM, base=base)
    assert list(base.iterdir()) == []


def test_o11_b07_a_base_that_is_a_symbolic_link_is_refused(base: Path, tmp_path: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(base, target_is_directory=True)
    with pytest.raises(AefError, match="symbolic link"):
        create_home(CERT_PEM, base=link)
    assert list(base.iterdir()) == []


def test_o11_b07_a_base_below_a_symbolic_link_is_refused(base: Path, tmp_path: Path) -> None:
    (base / "inner").mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(base, target_is_directory=True)
    with pytest.raises(AefError, match="symbolic link"):
        create_home(CERT_PEM, base=link / "inner")
    assert list((base / "inner").iterdir()) == []


@pytest.mark.parametrize("prefix", [*AWS_KEY_PREFIXES, "akia", "Asia"])
def test_o11_b07_an_aws_issued_key_prefix_is_refused(base: Path, prefix: str) -> None:
    with pytest.raises(AefError, match="AWS"):
        create_home(CERT_PEM, base=base, access_key=prefix + "X" * 16)
    assert list(base.iterdir()) == []


@pytest.mark.parametrize(
    ("access_key", "secret_key"),
    [
        ("", "secret"),
        ("KEY", ""),
        ("KEY\nINJECTED=1", "secret"),
        ("KEY", "secret\naws_session_token=x"),
        ("KE Y", "secret"),
        ("KEY=1", "secret"),
        ("K" * 129, "secret"),
        ("KEY", "s" * 257),
    ],
)
def test_o11_b07_malformed_keys_are_refused(base: Path, access_key: str, secret_key: str) -> None:
    with pytest.raises(AefError, match="key"):
        create_home(CERT_PEM, base=base, access_key=access_key, secret_key=secret_key)
    assert list(base.iterdir()) == []


@pytest.mark.parametrize(
    "ca",
    [
        b"",
        b"hello",
        # The headers are joined at run time so secret scanners do not flag these fake keys.
        CERT_PEM + b"-----BEGIN " + b"PRIVATE KEY-----\nMIIfake\n-----END PRIVATE KEY-----\n",
        b"-----BEGIN " + b"EC PRIVATE KEY-----\nMIIfake\n-----END EC PRIVATE KEY-----\n",
    ],
)
def test_o11_b07_a_ca_bundle_that_is_not_only_certificates_is_refused(
    base: Path, ca: bytes
) -> None:
    with pytest.raises(AefError, match="CA"):
        create_home(ca, base=base)
    assert list(base.iterdir()) == []


def test_o11_b07_an_oversized_ca_bundle_is_refused(
    base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(home, "MAX_CA_BYTES", len(CERT_PEM) - 1)
    with pytest.raises(AefError, match="too large"):
        create_home(CERT_PEM, base=base)
    assert list(base.iterdir()) == []


def test_o11_b07_remove_home_deletes_the_directory_and_can_be_repeated(base: Path) -> None:
    made = create_home(CERT_PEM, base=base)
    remove_home(made)
    assert not made.root.exists()
    remove_home(made)
    assert base.is_dir()


def test_o11_b07_remove_home_refuses_a_directory_it_did_not_make(tmp_path: Path) -> None:
    precious = tmp_path / "precious"
    precious.mkdir()
    (precious / "thesis.txt").write_text("years of work")
    fake = RunHome(
        root=precious, key_file=precious / KEY_FILE_NAME, ca_file=precious / CA_FILE_NAME
    )
    with pytest.raises(ValueError):
        remove_home(fake)
    assert (precious / "thesis.txt").read_text() == "years of work"


def test_o11_b07_remove_home_does_not_follow_a_link_planted_inside(
    base: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    made = create_home(CERT_PEM, base=base)
    (made.root / "planted").symlink_to(outside, target_is_directory=True)
    remove_home(made)
    assert not made.root.exists()
    assert (outside / "keep.txt").read_text() == "keep"


def test_o11_b07_run_home_removes_the_directory_on_exit(base: Path) -> None:
    with run_home(CERT_PEM, base=base) as made:
        assert made.key_file.is_file() and made.ca_file.is_file()
        root = made.root
    assert not root.exists()


def test_o11_b07_run_home_removes_the_directory_when_the_body_fails(base: Path) -> None:
    roots: list[Path] = []
    with pytest.raises(KeyError), run_home(CERT_PEM, base=base) as made:
        roots.append(made.root)
        raise KeyError("the runner blew up")
    assert roots and not roots[0].exists()
    assert list(base.iterdir()) == []


def test_o11_b07_check_trusted_accepts_what_create_home_made(base: Path) -> None:
    made = create_home(CERT_PEM, base=base)
    check_trusted(made.key_file)
    check_trusted(made.ca_file)


@pytest.mark.parametrize("loose", [0o620, 0o602, 0o666])
def test_o11_b07_check_trusted_refuses_a_file_others_can_write(base: Path, loose: int) -> None:
    made = create_home(CERT_PEM, base=base)
    made.key_file.chmod(loose)
    with pytest.raises(AefError, match="writable"):
        check_trusted(made.key_file)


def test_o11_b07_check_trusted_refuses_a_directory_others_can_write(base: Path) -> None:
    made = create_home(CERT_PEM, base=base)
    made.root.chmod(0o770)
    with pytest.raises(AefError, match="writable"):
        check_trusted(made.key_file)


def test_o11_b07_check_trusted_refuses_a_symbolic_link(base: Path, tmp_path: Path) -> None:
    made = create_home(CERT_PEM, base=base)
    link = made.root / "alias"
    link.symlink_to(made.key_file)
    with pytest.raises(AefError, match="symbolic link"):
        check_trusted(link)
    directory_link = tmp_path / "via"
    directory_link.symlink_to(made.root, target_is_directory=True)
    with pytest.raises(AefError, match="symbolic link"):
        check_trusted(directory_link / KEY_FILE_NAME)


def test_o11_b07_check_trusted_refuses_a_missing_path_and_a_directory(base: Path) -> None:
    made = create_home(CERT_PEM, base=base)
    with pytest.raises(AefError):
        check_trusted(made.root / "absent")
    with pytest.raises(AefError, match="regular file"):
        check_trusted(made.root)
