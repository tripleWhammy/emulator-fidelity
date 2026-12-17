"""The run CA and the loopback TLS-terminating forwarder."""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import os
import socket
import ssl
import sys
import tempfile
import threading
from collections.abc import Coroutine, Generator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

DEFAULT_VALIDITY = timedelta(days=2)
BACKDATE = timedelta(minutes=5)

_LOOPBACK = "127.0.0.1"
_CHUNK = 65536
_HANDSHAKE_TIMEOUT_S = 30.0
_GRACEFUL_CLOSE_S = 5.0
_START_TIMEOUT_S = 10.0
_STOP_TIMEOUT_S = 3.0
_SETTLE_S = 0.5
_BACKLOG = 128


@dataclass(frozen=True)
class RunCA:
    cert_pem: bytes
    leaf_cert_pem: bytes
    leaf_key_pem: bytes = field(repr=False)


class Front(Protocol):
    @property
    def port(self) -> int: ...

    @property
    def endpoint(self) -> str: ...

    def close(self) -> None: ...


class FrontFactory(Protocol):
    def __call__(self, upstream_port: int, ca: RunCA) -> Front: ...


# --- the run CA


def make_run_ca(now: datetime, *, valid_for: timedelta = DEFAULT_VALIDITY) -> RunCA:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("make_run_ca needs a timezone-aware datetime")
    if valid_for <= timedelta(0):
        raise ValueError("make_run_ca needs a positive validity")
    start = now.replace(microsecond=0)
    not_before = start - BACKDATE
    not_after = start + valid_for

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "aef run CA")])
    ca_ski = x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key())
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(ca_ski, critical=False)
        .sign(ca_key, hashes.SHA256())
    )

    leaf_key = ec.generate_private_key(ec.SECP256R1())
    leaf_cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "aef front")]))
        .issuer_name(ca_name)
        .public_key(leaf_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(leaf_key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ca_ski),
            critical=False,
        )
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.IPv4Address(_LOOPBACK)),
                ]
            ),
            critical=False,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    # The CA key goes out of scope here: only the certificates and the leaf key are kept.
    del ca_key

    return RunCA(
        cert_pem=ca_cert.public_bytes(serialization.Encoding.PEM),
        leaf_cert_pem=leaf_cert.public_bytes(serialization.Encoding.PEM),
        leaf_key_pem=leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )


# --- loading the leaf into a server context


@contextlib.contextmanager
def _pem_path(data: bytes) -> Generator[str, None, None]:
    """A path OpenSSL can read `data` from, gone again when the block ends.

    On Linux the bytes live in an anonymous memory file and never reach a disk. Elsewhere they
    go to a temporary file of mode 0600 that is deleted at the end of the block.
    """
    if sys.platform == "linux" and os.path.isdir("/proc/self/fd"):
        fd = os.memfd_create("aef-front", os.MFD_CLOEXEC)
        try:
            os.write(fd, data)
            yield f"/proc/self/fd/{fd}"
        finally:
            os.close(fd)
        return
    fd, path = tempfile.mkstemp(prefix="aef-front-", suffix=".pem")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        yield path
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)


def _server_context(ca: RunCA) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    with _pem_path(ca.leaf_cert_pem + ca.leaf_key_pem) as path:
        context.load_cert_chain(path)
    return context


# --- the front


def _ignore_loop_errors(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
    """Failed handshakes and peers that vanish are normal for a front; keep them quiet."""


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Copy bytes from `reader` to `writer` until end of stream or a broken connection."""
    with contextlib.suppress(ConnectionError, OSError, ssl.SSLError):
        while chunk := await reader.read(_CHUNK):
            writer.write(chunk)
            await writer.drain()


async def _close_gracefully(writer: asyncio.StreamWriter) -> None:
    """Flush and close; abort if the peer does not finish the close in time."""
    try:
        writer.close()
        await asyncio.wait_for(writer.wait_closed(), _GRACEFUL_CLOSE_S)
    except (TimeoutError, ConnectionError, OSError, ssl.SSLError):
        writer.transport.abort()


def _socket_open(sock: socket.socket | None) -> bool:
    return sock is not None and sock.fileno() != -1


class TlsFront:
    def __init__(self, upstream_port: int, ca: RunCA, *, connect_timeout_s: float = 5.0) -> None:
        if not 1 <= upstream_port <= 65535:
            raise ValueError(f"upstream port out of range: {upstream_port}")
        if connect_timeout_s <= 0:
            raise ValueError("connect_timeout_s must be positive")
        self._upstream_port = upstream_port
        self._ca = ca
        self._connect_timeout_s = connect_timeout_s
        self._port = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._listener: socket.socket | None = None
        self._context: ssl.SSLContext | None = None
        # Loop-thread state: every connection task, every socket the front has open (accepted
        # and upstream), and every stream writer, so that close() can end all of them.
        self._tasks: set[asyncio.Task[None]] = set()
        self._sockets: set[socket.socket] = set()
        self._writers: set[asyncio.StreamWriter] = set()
        self._lock = threading.Lock()
        self._closed = False

    def start(self) -> None:
        with self._lock:
            if self._closed:
                raise ValueError("the front has been closed")
            if self._loop is not None:
                raise ValueError("the front has already been started")
            self._context = _server_context(self._ca)
            loop = asyncio.new_event_loop()
            loop.set_exception_handler(_ignore_loop_errors)
            thread = threading.Thread(
                target=self._run_loop, args=(loop,), name="aef-tls-front", daemon=True
            )
            self._loop = loop
            self._thread = thread
            thread.start()
            listening = False
            try:
                future = asyncio.run_coroutine_threadsafe(self._listen(), loop)
                self._port = future.result(timeout=_START_TIMEOUT_S)
                listening = True
            finally:
                if not listening:
                    self._closed = True
                    self._stop_locked()

    @property
    def port(self) -> int:
        if not self._port:
            raise ValueError("the front is not started")
        return self._port

    @property
    def endpoint(self) -> str:
        return f"https://{_LOOPBACK}:{self.port}"

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._stop_locked()

    # --- loop thread

    @staticmethod
    def _run_loop(loop: asyncio.AbstractEventLoop) -> None:
        asyncio.set_event_loop(loop)
        loop.run_forever()

    async def _listen(self) -> int:
        # Our own accept loop rather than asyncio.start_server: a connection accepted while
        # such a server closes can leave a transport that nothing closes. Here every accepted
        # socket is in self._sockets from the moment it exists.
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.setblocking(False)
            listener.bind((_LOOPBACK, 0))
            listener.listen(_BACKLOG)
        except OSError:
            listener.close()
            raise
        self._listener = listener
        asyncio.get_running_loop().add_reader(listener.fileno(), self._accept, listener)
        return int(listener.getsockname()[1])

    def _track(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _accept(self, listener: socket.socket) -> None:
        """Take every waiting connection; each socket is tracked from the moment it exists."""
        for _ in range(_BACKLOG):
            try:
                conn, _ = listener.accept()
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return  # e.g. out of file descriptors: the reader fires again later
            conn.setblocking(False)
            self._sockets.add(conn)
            self._track(self._serve(conn))

    async def _serve(self, conn: socket.socket) -> None:
        loop = asyncio.get_running_loop()
        client_w: asyncio.StreamWriter | None = None
        upstream_w: asyncio.StreamWriter | None = None
        upstream_sock: socket.socket | None = None
        try:
            assert self._context is not None
            try:
                client_r = asyncio.StreamReader(limit=_CHUNK)
                protocol = asyncio.StreamReaderProtocol(client_r)
                transport, _ = await loop.connect_accepted_socket(
                    lambda: protocol,
                    conn,
                    ssl=self._context,
                    ssl_handshake_timeout=_HANDSHAKE_TIMEOUT_S,
                )
                client_w = asyncio.StreamWriter(transport, protocol, client_r, loop)
                self._writers.add(client_w)
                upstream_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                upstream_sock.setblocking(False)
                self._sockets.add(upstream_sock)
                await asyncio.wait_for(
                    loop.sock_connect(upstream_sock, (_LOOPBACK, self._upstream_port)),
                    self._connect_timeout_s,
                )
                upstream_r, upstream_w = await asyncio.open_connection(
                    sock=upstream_sock, limit=_CHUNK
                )
            except (TimeoutError, ConnectionError, OSError, ssl.SSLError):
                return
            self._writers.add(upstream_w)
            to_upstream = asyncio.ensure_future(_pump(client_r, upstream_w))
            to_client = asyncio.ensure_future(_pump(upstream_r, client_w))
            try:
                await asyncio.wait({to_upstream, to_client}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                to_upstream.cancel()
                to_client.cancel()
                await asyncio.gather(to_upstream, to_client, return_exceptions=True)
            await asyncio.gather(_close_gracefully(client_w), _close_gracefully(upstream_w))
        finally:
            # Also reached on cancellation by close(): nothing of this connection stays open.
            for writer in (client_w, upstream_w):
                if writer is not None:
                    self._writers.discard(writer)
                    if not writer.transport.is_closing():
                        writer.transport.abort()
            if upstream_w is None and upstream_sock is not None:
                upstream_sock.close()  # never handed to a transport
            await self._settle(conn, upstream_sock)

    async def _settle(self, *socks: socket.socket | None) -> None:
        """Let closed transports really close their sockets (a scheduled callback does that).

        A socket still open at the deadline was never handed to a transport: close it here.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SETTLE_S
        while any(_socket_open(s) for s in socks) and loop.time() < deadline:
            await asyncio.sleep(0)
        for sock in socks:
            if sock is not None:
                sock.close()
                self._sockets.discard(sock)

    async def _shutdown(self) -> None:
        loop = asyncio.get_running_loop()
        # Stop listening first: no new connection is accepted while the open ones are ended.
        if self._listener is not None:
            loop.remove_reader(self._listener.fileno())
            self._listener.close()
        deadline = loop.time() + _STOP_TIMEOUT_S
        while self._tasks and loop.time() < deadline:
            for writer in list(self._writers):
                writer.transport.abort()
            for task in list(self._tasks):
                task.cancel()
            await asyncio.wait(list(self._tasks), timeout=max(deadline - loop.time(), 0.01))
        while any(_socket_open(s) for s in self._sockets) and loop.time() < deadline:
            await asyncio.sleep(0)
        for sock in list(self._sockets):
            sock.close()
        self._sockets.clear()
        with contextlib.suppress(TimeoutError, RuntimeError):
            await asyncio.wait_for(loop.shutdown_default_executor(), _STOP_TIMEOUT_S)

    # --- caller thread

    def _stop_locked(self) -> None:
        loop, thread = self._loop, self._thread
        if loop is None or thread is None:
            return
        if thread.is_alive():
            with contextlib.suppress(Exception):
                asyncio.run_coroutine_threadsafe(self._shutdown(), loop).result(
                    timeout=_STOP_TIMEOUT_S * 3
                )
            loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=_STOP_TIMEOUT_S)
        if not thread.is_alive():
            loop.close()


def start_front(upstream_port: int, ca: RunCA) -> Front:
    front = TlsFront(upstream_port, ca)
    front.start()
    return front
