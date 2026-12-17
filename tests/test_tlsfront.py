"""B06: the run CA and the loopback TLS front."""

from __future__ import annotations

import ipaddress
import socket
import ssl
import tempfile
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID

from aef.home import FAKE_ACCESS_KEY_ID
from aef.tlsfront import (
    BACKDATE,
    DEFAULT_VALIDITY,
    Front,
    RunCA,
    TlsFront,
    make_run_ca,
    start_front,
)
from tests.fakes import FakeEmulator, RawUpstream, free_port

NOW = datetime.now(UTC).replace(microsecond=0)
BODY = b'{"QueueName":"orders.fifo","Attributes":{"FifoQueue":"true"}}'


@pytest.fixture(scope="module")
def ca() -> RunCA:
    return make_run_ca(NOW)


def trusting(run_ca: RunCA) -> ssl.SSLContext:
    """A client that trusts the run CA and nothing else, with the hostname checked."""
    context = ssl.create_default_context(cadata=run_ca.cert_pem.decode("ascii"))
    context.verify_flags |= ssl.VERIFY_X509_STRICT  # the default from Python 3.13
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    return context


def exchange(
    port: int, context: ssl.SSLContext, payload: bytes, *, hostname: str = "127.0.0.1"
) -> bytes:
    """Send `payload` over TLS and read to end of stream."""
    with (
        socket.create_connection(("127.0.0.1", port), timeout=15) as raw,
        context.wrap_socket(raw, server_hostname=hostname) as tls,
    ):
        assert tls.version() in ("TLSv1.2", "TLSv1.3")
        tls.sendall(payload)
        chunks: list[bytes] = []
        while chunk := tls.recv(65536):
            chunks.append(chunk)
        return b"".join(chunks)


def signed_request(port: int) -> tuple[bytes, list[tuple[str, str]]]:
    headers = [
        ("Host", f"127.0.0.1:{port}"),
        ("Content-Type", "application/x-amz-json-1.0"),
        ("X-Amz-Target", "AmazonSQS.CreateQueue"),
        ("X-Amz-Date", "20270110T000000Z"),
        (
            "Authorization",
            f"AWS4-HMAC-SHA256 Credential={FAKE_ACCESS_KEY_ID}/20270110/us-east-1/sqs/aws4_request, "
            "SignedHeaders=content-type;host;x-amz-date;x-amz-target, Signature=" + "ab" * 32,
        ),
        ("Content-Length", str(len(BODY))),
    ]
    head = "POST /queues?Action=Create HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers)
    return head.encode("ascii") + b"\r\n" + BODY, headers


@pytest.fixture
def started(ca: RunCA) -> Iterator[list[Front]]:
    """Fronts opened by a test; closed afterwards even when it fails."""
    fronts: list[Front] = []
    yield fronts
    for front in fronts:
        front.close()


# --- the run CA


def test_o11_b06_run_ca_holds_pems_and_no_ca_private_key(ca: RunCA) -> None:
    assert ca.cert_pem.startswith(b"-----BEGIN CERTIFICATE-----")
    assert ca.cert_pem.count(b"BEGIN CERTIFICATE") == 1 and b"PRIVATE KEY" not in ca.cert_pem
    assert ca.leaf_cert_pem.startswith(b"-----BEGIN CERTIFICATE-----")
    assert b"PRIVATE KEY" not in ca.leaf_cert_pem
    assert b"PRIVATE KEY" in ca.leaf_key_pem and b"ENCRYPTED" not in ca.leaf_key_pem


def test_o11_b06_run_ca_repr_does_not_show_the_leaf_key(ca: RunCA) -> None:
    assert "PRIVATE KEY" not in repr(ca) and "PRIVATE KEY" not in str(ca)


def test_o11_b06_ca_certificate_is_a_self_signed_ca_valid_for_the_run(ca: RunCA) -> None:
    cert = x509.load_pem_x509_certificate(ca.cert_pem)
    basic = cert.extensions.get_extension_for_class(x509.BasicConstraints)
    assert basic.critical and basic.value.ca and basic.value.path_length == 0
    assert cert.issuer == cert.subject and cert.subject.rfc4514_string() == "CN=aef run CA"
    cert.extensions.get_extension_for_class(x509.SubjectKeyIdentifier)
    assert cert.not_valid_before_utc == NOW - BACKDATE
    assert cert.not_valid_after_utc == NOW + DEFAULT_VALIDITY
    usage = cert.extensions.get_extension_for_class(x509.KeyUsage).value
    assert usage.key_cert_sign


def test_o11_b06_leaf_is_for_loopback_only_and_signed_by_the_ca(ca: RunCA) -> None:
    issuer = x509.load_pem_x509_certificate(ca.cert_pem)
    leaf = x509.load_pem_x509_certificate(ca.leaf_cert_pem)
    leaf.verify_directly_issued_by(issuer)
    assert leaf.subject.rfc4514_string() == "CN=aef front"
    key_id = issuer.extensions.get_extension_for_class(x509.SubjectKeyIdentifier).value.digest
    authority = leaf.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value
    assert authority.key_identifier == key_id
    assert not leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert names.get_values_for_type(x509.DNSName) == ["localhost"]
    assert names.get_values_for_type(x509.IPAddress) == [ipaddress.ip_address("127.0.0.1")]
    usages = leaf.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(usages) == [ExtendedKeyUsageOID.SERVER_AUTH]
    assert leaf.not_valid_before_utc == NOW - BACKDATE
    assert leaf.not_valid_after_utc == NOW + DEFAULT_VALIDITY


def test_o11_b06_validity_follows_the_given_clock_and_length() -> None:
    moment = datetime(2031, 5, 6, 7, 8, 9, tzinfo=UTC)
    made = make_run_ca(moment, valid_for=timedelta(hours=3))
    leaf = x509.load_pem_x509_certificate(made.leaf_cert_pem)
    assert leaf.not_valid_before_utc == moment - BACKDATE
    assert leaf.not_valid_after_utc == moment + timedelta(hours=3)


def test_o11_b06_every_run_gets_its_own_ca_and_leaf_key(ca: RunCA) -> None:
    other = make_run_ca(NOW)
    assert other.cert_pem != ca.cert_pem
    assert other.leaf_key_pem != ca.leaf_key_pem
    first = x509.load_pem_x509_certificate(ca.cert_pem)
    second = x509.load_pem_x509_certificate(other.cert_pem)
    assert first.serial_number != second.serial_number
    assert first.public_key().public_numbers() != second.public_key().public_numbers()  # pyright: ignore[reportAttributeAccessIssue,reportUnknownMemberType]


@pytest.mark.parametrize("valid_for", [timedelta(0), timedelta(seconds=-1)])
def test_o11_b06_run_ca_rejects_a_validity_that_is_not_positive(valid_for: timedelta) -> None:
    with pytest.raises(ValueError):
        make_run_ca(NOW, valid_for=valid_for)


def test_o11_b06_run_ca_rejects_a_naive_datetime() -> None:
    with pytest.raises(ValueError):
        make_run_ca(datetime(2027, 1, 10))


# --- the front


def test_o11_b06_ac04_request_and_response_pass_through_unchanged(
    ca: RunCA, started: list[Front]
) -> None:
    with FakeEmulator() as emulator:
        front = start_front(emulator.port, ca)
        started.append(front)
        payload, headers = signed_request(front.port)
        answer = exchange(front.port, trusting(ca), payload)
        assert answer == emulator.response
        assert len(emulator.seen) == 1
        seen = emulator.seen[0]
        assert (seen.method, seen.path) == ("POST", "/queues?Action=Create")
        assert seen.headers == headers
        assert seen.body == BODY


def test_o11_b06_endpoint_is_https_on_loopback_and_a_port_of_its_own(
    ca: RunCA, started: list[Front]
) -> None:
    with FakeEmulator() as emulator:
        front = start_front(emulator.port, ca)
        started.append(front)
        assert 0 < front.port < 65536 and front.port != emulator.port
        assert front.endpoint == f"https://127.0.0.1:{front.port}"


def test_o11_b06_certificate_also_verifies_for_localhost(ca: RunCA, started: list[Front]) -> None:
    with FakeEmulator() as emulator:
        front = start_front(emulator.port, ca)
        started.append(front)
        payload, _ = signed_request(front.port)
        assert (
            exchange(front.port, trusting(ca), payload, hostname="localhost") == emulator.response
        )


def test_o11_b06_handshake_fails_for_another_hostname(ca: RunCA, started: list[Front]) -> None:
    with FakeEmulator() as emulator:
        front = start_front(emulator.port, ca)
        started.append(front)
        with pytest.raises(ssl.SSLCertVerificationError):
            exchange(front.port, trusting(ca), b"x", hostname="example.com")
        assert emulator.seen == []


def test_o11_b06_handshake_fails_for_a_client_that_does_not_trust_the_run_ca(
    ca: RunCA, started: list[Front]
) -> None:
    other = make_run_ca(NOW)
    with FakeEmulator() as emulator:
        front = start_front(emulator.port, ca)
        started.append(front)
        for context in (ssl.create_default_context(), trusting(other)):
            with pytest.raises(ssl.SSLCertVerificationError):
                exchange(front.port, context, b"x")
        assert emulator.seen == []


def test_o11_b06_handshake_fails_once_the_certificate_has_expired(started: list[Front]) -> None:
    old = make_run_ca(datetime(2020, 1, 1, tzinfo=UTC), valid_for=timedelta(days=1))
    with FakeEmulator() as emulator:
        front = start_front(emulator.port, old)
        started.append(front)
        with pytest.raises(ssl.SSLCertVerificationError):
            exchange(front.port, trusting(old), b"x")


def test_o11_b06_bytes_that_are_not_http_pass_through_both_ways(
    ca: RunCA, started: list[Front]
) -> None:
    payload = bytes(range(256)) * 64 + b"\r\n\r\nnot http at all\x00"
    reply = payload[::-1]
    with RawUpstream(len(payload), reply) as upstream:
        front = start_front(upstream.port, ca)
        started.append(front)
        assert exchange(front.port, trusting(ca), payload) == reply
        assert upstream.received == [payload]


def test_o11_b06_two_megabytes_each_way_arrive_complete(ca: RunCA, started: list[Front]) -> None:
    payload = bytes(i % 251 for i in range(2 * 1024 * 1024))
    reply = bytes((i * 7) % 253 for i in range(2 * 1024 * 1024))
    with RawUpstream(len(payload), reply) as upstream:
        front = start_front(upstream.port, ca)
        started.append(front)
        assert exchange(front.port, trusting(ca), payload) == reply
        assert upstream.received == [payload]


def test_o11_b06_concurrent_connections_do_not_mix(ca: RunCA, started: list[Front]) -> None:
    with FakeEmulator() as emulator:
        front = start_front(emulator.port, ca)
        started.append(front)
        payload, _ = signed_request(front.port)
        answers: list[bytes] = []
        lock = threading.Lock()

        def work() -> None:
            answer = exchange(front.port, trusting(ca), payload)
            with lock:
                answers.append(answer)

        threads = [threading.Thread(target=work) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert answers == [emulator.response] * 12
        assert len(emulator.seen) == 12


def test_o11_b06_a_slow_upstream_is_waited_for(ca: RunCA, started: list[Front]) -> None:
    with FakeEmulator(delay_s=0.4) as emulator:
        front = start_front(emulator.port, ca)
        started.append(front)
        payload, _ = signed_request(front.port)
        assert exchange(front.port, trusting(ca), payload) == emulator.response


def test_o11_b06_a_dead_upstream_ends_the_connection_and_the_front_survives(
    ca: RunCA, started: list[Front]
) -> None:
    front = start_front(free_port(), ca)
    started.append(front)
    for _ in range(2):
        try:
            answer = exchange(front.port, trusting(ca), b"GET / HTTP/1.1\r\n\r\n")
        except TimeoutError:
            pytest.fail("the front held the connection open although the upstream is dead")
        except (ssl.SSLError, OSError):
            answer = b""
        assert answer == b""
    with socket.create_connection(("127.0.0.1", front.port), timeout=5):
        pass


def test_o11_b06_close_stops_listening_and_can_be_repeated(ca: RunCA) -> None:
    with FakeEmulator() as emulator:
        front = start_front(emulator.port, ca)
        port = front.port
        front.close()
        front.close()
        with pytest.raises(OSError), socket.create_connection(("127.0.0.1", port), timeout=2):
            pass


def test_o11_b06_close_ends_open_connections_promptly(ca: RunCA) -> None:
    with RawUpstream(10**9, b"") as upstream:
        front = start_front(upstream.port, ca)
        with (
            socket.create_connection(("127.0.0.1", front.port), timeout=10) as raw,
            trusting(ca).wrap_socket(raw, server_hostname="127.0.0.1") as tls,
        ):
            tls.sendall(b"held open")
            began = time.monotonic()
            front.close()
            assert time.monotonic() - began < 10
            tls.settimeout(8)
            try:
                rest = tls.recv(1024)
            except TimeoutError:
                pytest.fail("close() left an open connection open")
            except (ssl.SSLError, OSError):
                rest = b""
            assert rest == b""


def test_o11_b06_close_leaves_no_thread_behind(ca: RunCA) -> None:
    before = set(threading.enumerate())
    front = start_front(free_port(), ca)
    assert set(threading.enumerate()) - before, "the front runs on a thread of its own"
    front.close()
    deadline = time.monotonic() + 5
    while (left := [t for t in set(threading.enumerate()) - before if t.is_alive()]) and (
        time.monotonic() < deadline
    ):
        time.sleep(0.05)
    assert left == []


def test_o11_b06_the_leaf_key_is_not_left_in_a_temporary_file(
    ca: RunCA, started: list[Front], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    started.append(start_front(free_port(), ca))
    assert list(tmp_path.rglob("*")) == []


@pytest.mark.parametrize("port", [0, -1, 65536])
def test_o11_b06_front_rejects_an_upstream_port_out_of_range(ca: RunCA, port: int) -> None:
    with pytest.raises(ValueError):
        TlsFront(port, ca)


def test_o11_b06_tls_front_listens_only_after_start(ca: RunCA, started: list[Front]) -> None:
    with FakeEmulator() as emulator:
        front = TlsFront(emulator.port, ca)
        front.start()
        started.append(front)
        payload, _ = signed_request(front.port)
        assert exchange(front.port, trusting(ca), payload) == emulator.response
