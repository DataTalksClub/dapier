"""The API over plain HTTP: the gateway's routes, its event, and one request per process."""

import base64
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import signal
import socket
import time

import pytest
import yaml

from src.dapier.api import server


class Template(yaml.SafeLoader):
    pass


Template.add_multi_constructor("!", lambda loader, suffix, node: None)


def functions():
    resources = yaml.load((Path(__file__).parent.parent / "template.yaml").read_text(), Template)["Resources"]
    return [(name, resource["Properties"]) for name, resource in resources.items()
            if resource["Type"] == "AWS::Serverless::Function"]


def test_the_routes_are_those_of_the_template():
    found = {}
    for _, properties in functions():
        for event in (properties.get("Events") or {}).values():
            if event["Type"] == "HttpApi":
                found.setdefault(event["Properties"]["Method"], []).append(event["Properties"]["Path"])
    assert {method: sorted(routes) for method, routes in server.ROUTES.items()} == {
        method: sorted(routes) for method, routes in found.items()}


@pytest.mark.parametrize("method, path, expected", [
    ("GET", "/", {}), ("GET", "/health", {}), ("GET", "/health/", None), ("POST", "/health", None),
    ("GET", "/nope", None), ("GET", "/workflows/a/b", {"proxy": "a/b"}), ("GET", "/workflows/", None),
    ("POST", "/hooks/custom/shop", {"source": "shop"}), ("POST", "/hooks/custom/a/b", None),
    ("DELETE", "/api/agent/connections/x", {"proxy": "connections/x"}), ("GET", "/hooks/developer", None),
])
def test_only_the_gateways_routes_reach_the_application(method, path, expected):
    assert server.match(method, path) == expected


def test_the_event_has_the_gateways_shape():
    event = server.build_event("POST", "/hooks/webhook/a%20b?x=1&x=2&empty=&q=%C3%A9", [
        ("Host", "dapier.example"), ("Cookie", "a=1; b=2"), ("X-Many", "1"), ("X-Many", "2"),
        ("X-Forwarded-For", "6.6.6.6, 10.0.0.9"), ("Content-Type", "application/json; charset=utf-8")],
        b'{"a": 1}', {"proxy": "a b"}, "request-1")
    assert event["rawPath"] == event["requestContext"]["http"]["path"] == "/hooks/webhook/a b"
    assert event["queryStringParameters"] == {"x": "1,2", "empty": "", "q": "é"}
    assert event["cookies"] == ["a=1", "b=2"] and "cookie" not in event["headers"]
    assert event["headers"]["x-many"] == "1,2"
    # A caller writes its own X-Forwarded-For. Only the entry the proxy adds counts.
    assert event["requestContext"]["http"]["sourceIp"] == "10.0.0.9"
    assert (event["body"], event["isBase64Encoded"]) == ('{"a": 1}', False)
    for kind, body in (("application/x-www-form-urlencoded", b"a=1"), ("application/json", b"\xff")):
        event = server.build_event("POST", "/hooks/slack/x", [("content-type", kind)], body, {}, "r")
        assert event["isBase64Encoded"] and base64.b64decode(event["body"]) == body


def application(event, _context):
    path = event["requestContext"]["http"]["path"]
    if path == "/hooks/webhook/slow":
        try:
            time.sleep(5)
        except Exception:
            return {"statusCode": 200, "body": "swallowed"}
    if path == "/hooks/webhook/fail":
        raise ValueError("secret text")
    if path == "/hooks/webhook/short":
        time.sleep(0.4)
    if path == "/assets/font":
        return {"statusCode": 200, "headers": {"content-type": "font/woff2"}, "isBase64Encoded": True,
                "body": base64.b64encode(b"\0\xff").decode()}
    if path == "/auth/login":
        return {"statusCode": 302, "headers": {"location": "/"}, "cookies": ["a=1; HttpOnly", "b=2"], "body": ""}
    return {"statusCode": 200, "headers": {"content-type": "application/json"},
            "body": json.dumps({"pid": os.getpid(), "event": event})}


@pytest.fixture
def port(tmp_path):
    listener = server.listen("127.0.0.1", 0)
    number = listener.getsockname()[1]
    pid = os.fork()
    if pid == 0:
        try:
            import logging

            logging.basicConfig(filename=tmp_path / "log", level=logging.INFO, force=True)
            server.Server(listener, lambda: application, processes=3, seconds=1).run()
        finally:
            os._exit(0)
    listener.close()
    os.environ["API_SERVER_PID"] = str(pid)
    yield number
    del os.environ["API_SERVER_PID"]
    os.kill(pid, signal.SIGTERM)
    os.waitpid(pid, 0)


def ask(port, method, path, body=None, headers=None, **options):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    connection.request(method, path, body, headers or {}, **options)
    response = connection.getresponse()
    return response.status, response, response.read()


def test_answers_like_the_gateway(port, tmp_path):
    status, response, body = ask(port, "GET", "/health", headers={"Origin": "https://console.example"})
    assert status == 200 and response.headers["access-control-allow-origin"] == "*"
    assert ask(port, "GET", "/assets/font")[2] == b"\0\xff"
    assert ask(port, "GET", "/auth/login?code=sign-in-code")[1].headers.get_all("set-cookie") == ["a=1; HttpOnly", "b=2"]
    status, _, body = ask(port, "GET", "/nope")
    assert (status, body) == (404, b'{"message": "Not Found"}')
    status, response, _ = ask(port, "OPTIONS", "/internal/ops/status", headers={"Origin": "https://console.example"})
    assert status == 204 and "authorization" in response.headers["access-control-allow-headers"]
    status, _, body = ask(port, "POST", "/hooks/webhook/x", iter([b'{"a":', b"1}"]),
                          {"Content-Type": "application/json"}, encode_chunked=True)
    assert status == 200 and json.loads(body)["event"]["body"] == '{"a":1}'
    status, _, body = ask(port, "POST", "/hooks/webhook/fail", "{}")
    assert (status, body) == (500, b'{"message": "Internal Server Error"}')
    with socket.create_connection(("127.0.0.1", port), timeout=10) as connection:
        connection.sendall(b"POST /hooks/webhook/x HTTP/1.1\r\nContent-Length: 6000001\r\n\r\n")
        assert b" 413 " in connection.recv(100)
    log = (tmp_path / "log").read_text()
    assert "/auth/login" in log and "sign-in-code" not in log and "/hooks/webhook/" not in log


def test_a_request_over_its_time_ends_and_its_process_is_replaced(port):
    started = time.monotonic()
    assert ask(port, "POST", "/hooks/webhook/slow", "{}")[0] == 503
    assert time.monotonic() - started < 3
    with ThreadPoolExecutor(6) as threads:
        assert {status for status, _, _ in threads.map(lambda _: ask(port, "GET", "/health"), range(30))} == {200}


def test_a_stop_answers_who_is_already_connected(port):
    """Nine requests on three processes: six still wait to be accepted when the stop comes."""
    with ThreadPoolExecutor(9) as threads:
        running = [threads.submit(ask, port, "POST", "/hooks/webhook/short", "{}") for _ in range(9)]
        time.sleep(0.15)
        os.kill(int(os.environ["API_SERVER_PID"]), signal.SIGTERM)
        assert [answer.result()[0] for answer in running] == [200] * 9


def test_a_stop_finishes_running_requests(port):
    with ThreadPoolExecutor(1) as threads:
        running = threads.submit(ask, port, "POST", "/hooks/webhook/short", "{}")
        time.sleep(0.15)
        os.kill(int(os.environ["API_SERVER_PID"]), signal.SIGTERM)
        assert running.result()[0] == 200
