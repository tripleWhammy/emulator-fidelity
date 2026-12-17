"""B04: the targets file."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from aef import cli, targets
from aef.cli import Deps
from aef.errors import AefError
from aef.targets import Health, Target, get_target, load_targets, parse_targets, render_targets
from tests.fakes import DIGEST, make_target, targets_yaml

AWS_LOOKING_KEY = "AKIA" + "A" * 16


def deps() -> Deps:
    return Deps(stdout=io.StringIO(), stderr=io.StringIO())


def text_of(stream: Any) -> str:
    assert isinstance(stream, io.StringIO)
    return stream.getvalue()


def test_o11_b04_parse_reads_a_minimal_entry_with_defaults() -> None:
    (target,) = parse_targets(targets_yaml({"name": "floci", "image": "floci/floci:2.6.0"}))
    assert target == Target(
        name="floci",
        image="floci/floci:2.6.0",
        digest=DIGEST,
        port=4566,
        health=Health(path="/health", status=200),
        services=("sqs", "sns"),
        tls="front",
        licence="MIT",
        version="",
        ca_file=None,
        start_timeout_s=60.0,
        access_key=None,
        secret_key=None,
    )


def test_o11_b04_parse_reads_the_optional_fields() -> None:
    text = targets_yaml(
        {
            "name": "aws-emulator",
            "tls": "native",
            "ca_file": "certs/aws-emulator-ca.pem",
            "version": "1.4.0",
            "start_timeout_s": 90,
            "access_key": "LOCALKEY",
            "secret_key": "localsecret",
        }
    )
    (target,) = parse_targets(text)
    assert (target.tls, target.ca_file, target.version) == (
        "native",
        "certs/aws-emulator-ca.pem",
        "1.4.0",
    )
    assert target.start_timeout_s == 90.0
    assert (target.access_key, target.secret_key) == ("LOCALKEY", "localsecret")


def test_o11_b04_parse_keeps_file_order() -> None:
    text = targets_yaml({"name": "moto"}, {"name": "elasticmq", "services": ["sqs"]})
    assert [t.name for t in parse_targets(text)] == ["moto", "elasticmq"]


@pytest.mark.parametrize(
    ("entry", "field"),
    [
        ({"digest": None}, "digest"),
        ({"digest": "sha256:abc"}, "digest"),
        ({"digest": "latest"}, "digest"),
        ({"digest": 123}, "digest"),
        ({"digest": "SHA256:" + "AB" * 32}, "digest"),
        ({"image": "floci/floci@" + DIGEST}, "image"),
        ({"image": ""}, "image"),
        ({"image": "floci floci"}, "image"),
        ({"image": "-v/etc:/host"}, "image"),
        ({"image": None}, "image"),
        ({"port": 0}, "port"),
        ({"port": 70000}, "port"),
        ({"port": "4566"}, "port"),
        ({"port": True}, "port"),
        ({"health": None}, "health"),
        ({"health": {"path": "/health"}}, "health"),
        ({"health": {"path": "/health", "status": 200, "retries": 3}}, "health"),
        ({"health": {"path": "health", "status": 200}}, "health"),
        ({"health": {"path": "/health", "status": 99}}, "health"),
        ({"health": {"path": "/a b", "status": 200}}, "health"),
        ({"services": []}, "services"),
        ({"services": "sqs"}, "services"),
        ({"services": ["sqs", "sqs"]}, "services"),
        ({"services": ["SQS"]}, "services"),
        ({"services": [1]}, "services"),
        ({"tls": "none"}, "tls"),
        ({"tls": "native"}, "ca_file"),
        ({"tls": "front", "ca_file": "ca.pem"}, "ca_file"),
        ({"licence": ""}, "licence"),
        ({"licence": None}, "licence"),
        ({"privileged": True}, "privileged"),
        ({"start_timeout_s": 0}, "start_timeout_s"),
        ({"start_timeout_s": -1}, "start_timeout_s"),
        ({"start_timeout_s": "fast"}, "start_timeout_s"),
        ({"start_timeout_s": 3601}, "start_timeout_s"),
        ({"start_timeout_s": True}, "start_timeout_s"),
        ({"access_key": "akia" + "a" * 16, "secret_key": "x"}, "access_key"),
        ({"access_key": "LOCAL KEY", "secret_key": "x"}, "access_key"),
        ({"ca_file": 7, "tls": "native"}, "ca_file"),
        ({"access_key": AWS_LOOKING_KEY, "secret_key": "x"}, "access_key"),
        ({"access_key": "LOCALKEY"}, "secret_key"),
        ({"secret_key": "localsecret"}, "access_key"),
        ({"version": 2.6}, "version"),
    ],
)
def test_o11_b04_invalid_entry_names_the_target_and_the_field(
    entry: dict[str, Any], field: str
) -> None:
    with pytest.raises(AefError) as caught:
        parse_targets(targets_yaml({"name": "good"}, {"name": "floci", **entry}))
    assert "floci" in str(caught.value) and field in str(caught.value)


@pytest.mark.parametrize("name", ["Floci", "a b", "", "-x", "x" * 33, 7, None, "floci\n"])
def test_o11_b04_invalid_name_names_the_entry_position(name: Any) -> None:
    with pytest.raises(AefError, match="target #2"):
        parse_targets(targets_yaml({"name": "good"}, {"name": name}))


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("", "empty"),
        ("- just\n- a list\n", "mapping"),
        ("version: 2\ntargets: []\n", "version"),
        ("version: true\ntargets: []\n", "version"),
        ("targets:\n  - name: x\n", "version"),
        ("version: 1\n", "targets"),
        ("version: 1\ntargets: []\n", "targets"),
        ("version: 1\ntargets: {}\n", "targets"),
        ("version: 1\ntargets: [1]\n", "target #1"),
        ("version: 1\ntargets: [{name: x}]\nextra: 1\n", "extra"),
        ("version: 1\ntargets: [unclosed\n", "YAML"),
        ("version: 1\ntargets: !!python/object/apply:os.system ['id']\n", "YAML"),
    ],
)
def test_o11_b04_invalid_file_is_a_tool_error(text: str, needle: str) -> None:
    with pytest.raises(AefError, match=needle):
        parse_targets(text)


def test_o11_b04_duplicate_names_are_refused() -> None:
    with pytest.raises(AefError, match="floci"):
        parse_targets(targets_yaml({"name": "floci"}, {"name": "floci"}))


def test_o11_b04_too_many_targets_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(targets, "MAX_TARGETS", 2)
    text = targets_yaml({"name": "a"}, {"name": "b"}, {"name": "c"})
    with pytest.raises(AefError, match="too many"):
        parse_targets(text)


def test_o11_b04_load_reads_a_file(tmp_path: Path) -> None:
    path = tmp_path / "targets.yaml"
    path.write_text(targets_yaml({"name": "moto"}))
    assert [t.name for t in load_targets(path)] == ["moto"]


def test_o11_b04_load_of_a_missing_file_names_it(tmp_path: Path) -> None:
    with pytest.raises(AefError, match=r"nowhere\.yaml"):
        load_targets(tmp_path / "nowhere.yaml")


def test_o11_b04_load_refuses_an_oversized_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "targets.yaml"
    path.write_text(targets_yaml({"name": "moto"}))
    monkeypatch.setattr(targets, "MAX_TARGETS_BYTES", 40)
    with pytest.raises(AefError, match="too large"):
        load_targets(path)


def test_o11_b04_load_refuses_bytes_that_are_not_utf8(tmp_path: Path) -> None:
    path = tmp_path / "targets.yaml"
    path.write_bytes(b"version: 1\ntargets: \xff\xfe\n")
    with pytest.raises(AefError):
        load_targets(path)


def test_o11_b04_get_target_finds_by_name_or_lists_the_known_ones() -> None:
    known = (make_target("floci"), make_target("moto"))
    assert get_target(known, "moto") is known[1]
    with pytest.raises(AefError) as caught:
        get_target(known, "ministack")
    assert "ministack" in str(caught.value)
    assert "floci" in str(caught.value) and "moto" in str(caught.value)


def test_o11_b04_render_markdown_is_a_table_sorted_by_name() -> None:
    known = (
        make_target("moto", image="motoserver/moto:5.1.0", services=("sqs", "sns", "events")),
        make_target("elasticmq", image="softwaremill/elasticmq", services=("sqs",)),
    )
    assert render_targets(known, "md") == (
        "| name | image | digest | services |\n"
        "|---|---|---|---|\n"
        f"| elasticmq | softwaremill/elasticmq | {DIGEST} | sqs |\n"
        f"| moto | motoserver/moto:5.1.0 | {DIGEST} | sqs, sns, events |\n"
    )


def test_o11_b04_render_json_lists_name_image_digest_services() -> None:
    known = (make_target("moto"), make_target("floci", services=("sqs",)))
    text = render_targets(known, "json")
    assert text.endswith("\n")
    assert json.loads(text) == [
        {"name": "floci", "image": "example/floci", "digest": DIGEST, "services": ["sqs"]},
        {"name": "moto", "image": "example/moto", "digest": DIGEST, "services": ["sqs", "sns"]},
    ]


def test_o11_b04_render_rejects_an_unknown_format() -> None:
    with pytest.raises(ValueError):
        render_targets((make_target(),), "html")


def test_o11_b04_ac02_tag_without_digest_exits_2_naming_target_and_digest(tmp_path: Path) -> None:
    path = tmp_path / "targets.yaml"
    path.write_text(targets_yaml({"name": "floci", "image": "floci/floci:latest", "digest": None}))
    mine = deps()
    assert cli.main(["targets", "--targets-file", str(path)], mine) == 2
    message = text_of(mine.stderr)
    assert message.startswith("aef: error: ")
    assert "floci" in message and "digest" in message
    assert text_of(mine.stdout) == ""


@pytest.mark.parametrize("fmt", ["md", "json"])
def test_o11_b04_targets_command_prints_the_file(tmp_path: Path, fmt: str) -> None:
    path = tmp_path / "targets.yaml"
    path.write_text(targets_yaml({"name": "moto"}, {"name": "floci"}))
    mine = deps()
    assert cli.main(["targets", "--format", fmt, "--targets-file", str(path)], mine) == 0
    assert text_of(mine.stdout) == render_targets(load_targets(path), fmt)


def test_o11_b04_targets_command_without_a_file_exits_2(tmp_path: Path) -> None:
    mine = deps()
    assert cli.main(["targets", "--targets-file", str(tmp_path / "absent.yaml")], mine) == 2
    assert "absent.yaml" in text_of(mine.stderr)
