"""The public address: the real Traefik configuration in front of the real API server.

Needs Docker and DAPIER_TEST_TRAEFIK=<image>. No database, no DNS and no public port.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import http.client
import json
import os
from pathlib import Path
import signal
import socket
import ssl
import subprocess
import time
import uuid

import pytest

x509 = pytest.importorskip("cryptography.x509")
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from src.dapier.api import server

IMAGE = os.getenv("DAPIER_TEST_TRAEFIK")
NAME = "dapier.dtcdev.click"
CONFIG = Path(__file__).parents[2] / "deploy/host/traefik-dapier.yml"


def echo(event, _context):
    if event["rawPath"] == "/internal/ops/status":
        time.sleep(1)
    if event["rawPath"] == "/about":
        time.sleep(20)
    return {"statusCode": 200, "body": json.dumps(event), "headers": {"content-type": "application/json"},
            "cookies": ["a=1; Secure", "b=2"]}


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as probe:
        return probe.getsockname()[1]


@contextmanager
def api(processes, seconds=3):
    port = free_port()
    pid = os.fork()
    if pid == 0:
        try:
            server.Server(server.listen("127.0.0.1", port), lambda: echo, processes=processes, seconds=seconds).run()
        finally:
            os._exit(0)
    try:
        yield port
    finally:
        os.kill(pid, signal.SIGTERM)
        os.waitpid(pid, 0)


def certificate(folder):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, NAME)])
    now = datetime.now(timezone.utc)
    signed = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
              .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
              .not_valid_after(now + timedelta(days=1))
              .add_extension(x509.SubjectAlternativeName([x509.DNSName(NAME)]), False).sign(key, hashes.SHA256()))
    (folder / "cert.pem").write_bytes(signed.public_bytes(serialization.Encoding.PEM))
    (folder / "key.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))


class Proxy:
    def __init__(self, folder, plain, tls, container):
        self.folder, self.plain, self.tls, self.container = folder, plain, tls, container

    def connect(self, version=None, timeout=20):
        context = ssl.create_default_context(cafile=self.folder / "cert.pem")
        if version:
            context.minimum_version = context.maximum_version = version
        plain = socket.create_connection(("127.0.0.1", self.tls), timeout=timeout)
        plain.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # As http.client does. It saves 40 ms.
        return context.wrap_socket(plain, server_hostname=NAME)

    def ask(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection(NAME, timeout=20)
        connection.sock = self.connect()
        connection.request(method, path, body, headers or {})
        response = connection.getresponse()
        return response.status, response.headers, response.read()

    def log(self):
        found = subprocess.run(["docker", "logs", self.container], check=True, capture_output=True, text=True)
        return found.stdout + found.stderr


@pytest.fixture
def proxy(tmp_path):
    if not IMAGE:
        pytest.skip("set DAPIER_TEST_TRAEFIK to a Traefik image")
    certificate(tmp_path)
    os.chmod(tmp_path, 0o755)
    names = []

    def start(upstream):
        plain, tls, name = free_port(), free_port(), f"dapier-address-{uuid.uuid4().hex[:8]}"
        text = CONFIG.read_text()
        # A test has no resolver, so it brings its own certificate.
        for line, value in {"API_ADDRESS\n": f"127.0.0.1:{upstream}\n", "        certResolver: letsencrypt\n": ""}.items():
            assert text.count(line) == 1
            text = text.replace(line, value)
        text += "  certificates:\n    - certFile: /rehearsal/cert.pem\n      keyFile: /rehearsal/key.pem\n"
        (tmp_path / "dapier.yml").write_text(text)
        names.append(name)
        subprocess.run(["docker", "run", "-d", "--name", name, "--network", "host", "--user", f"{os.getuid()}:{os.getgid()}",
                        "-v", f"{tmp_path}:/rehearsal:ro", IMAGE, f"--entrypoints.http.address=127.0.0.1:{plain}",
                        f"--entrypoints.https.address=127.0.0.1:{tls}", "--providers.file.filename=/rehearsal/dapier.yml",
                        "--accesslog=true", "--accesslog.format=json", "--log.level=WARN"],
                       check=True, stdout=subprocess.DEVNULL)
        found = Proxy(tmp_path, plain, tls, name)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                if found.ask("GET", "/health")[0] == 200:
                    return found
            except OSError:
                pass
            time.sleep(0.1)
        raise AssertionError(found.log())

    yield start
    for name in names:
        subprocess.run(["docker", "rm", "-f", name], check=True, stdout=subprocess.DEVNULL)


def test_the_application_sees_what_the_gateway_sends(proxy):
    with api(4) as port:
        edge = proxy(port)
        status, headers, body = edge.ask("POST", "/hooks/webhook/shop%20a?code=secret-code&x=1&x=2", b"\x00\xff", {
            "Content-Type": "application/octet-stream", "Cookie": "s=1; t=2", "Authorization": "Bearer b",
            "X-Forwarded-For": "6.6.6.6", "X-Slack-Signature": "v0=1", "Origin": "https://ops.example"})
        event = json.loads(body)
        assert status == 200 and headers.get_all("set-cookie") == ["a=1; Secure", "b=2"]
        assert headers["access-control-allow-origin"] == "*"
        # A caller cannot choose the address that rate limits and the audit log use.
        assert event["requestContext"]["http"]["sourceIp"] == "127.0.0.1"
        assert event["rawPath"] == "/hooks/webhook/shop a" and event["rawQueryString"] == "code=secret-code&x=1&x=2"
        assert event["headers"]["host"] == event["requestContext"]["domainName"] == NAME
        assert event["cookies"] == ["s=1", "t=2"] and event["headers"]["x-slack-signature"] == "v0=1"
        assert event["headers"]["authorization"] == "Bearer b" and (event["body"], event["isBase64Encoded"]) == ("AP8=", True)

        assert (edge.ask("GET", "/nothing")[0], edge.ask("GET", "/hooks/webhook/shop")[0]) == (404, 404)
        large = b"x" * 5_900_000
        assert len(json.loads(edge.ask("POST", "/hooks/developer", large, {"Content-Type": "text/plain"})[2])["body"]) == len(large)
        with edge.connect() as connection:  # Refused by its announced length, before the body is sent.
            connection.sendall(f"POST /hooks/developer HTTP/1.1\r\nHost: {NAME}\r\nContent-Length: 6000001\r\n\r\n".encode())
            assert b" 413 " in connection.recv(100)
        # A request over the time limit ends with the gateway's answer, and the service goes on.
        assert edge.ask("GET", "/about")[0] == 503 and edge.ask("GET", "/health")[0] == 200

        with edge.connect(ssl.TLSVersion.TLSv1_2) as secure:
            assert secure.version() == "TLSv1.2"
        plain = http.client.HTTPConnection("127.0.0.1", edge.plain, timeout=5)
        plain.request("GET", "/oauth/callback?code=secret-code", headers={"Host": NAME})
        redirect = plain.getresponse()
        assert redirect.status == 301 and redirect.headers["location"].startswith(f"https://{NAME}")
        assert "secret-code" not in edge.log() and "/hooks/" not in edge.log()


def test_slow_senders_and_a_burst_do_not_block_the_service(proxy):
    with api(2) as port:
        edge = proxy(port)
        slow = [edge.connect() for _ in range(8)]
        for connection in slow:
            connection.sendall(f"POST /hooks/developer HTTP/1.1\r\nHost: {NAME}\r\nContent-Length: 1000\r\n\r\nx".encode())
        started = time.monotonic()
        assert edge.ask("GET", "/health")[0] == 200
        assert time.monotonic() - started < 1
        for connection in slow:
            connection.close()
        # Eight one-second requests on two processes: the rest wait, none is refused.
        with ThreadPoolExecutor(8) as threads:
            answers = list(threads.map(lambda _: edge.ask("GET", "/internal/ops/status")[0], range(8)))
        assert answers == [200] * 8


def test_a_stopped_api_is_an_error_until_it_returns(proxy):
    with api(1) as port:
        edge = proxy(port)
    assert edge.ask("GET", "/health")[0] == 502
