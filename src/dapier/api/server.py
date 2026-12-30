"""Serve the API over plain HTTP, for a host without API Gateway and Lambda.

It hands ``router.handler`` the event that API Gateway sends (payload format 2.0) and
keeps Lambda's model: several processes, each with one request at a time and a time
limit. Run it behind a TLS proxy that appends the caller to X-Forwarded-For.
"""

import base64
from http.server import BaseHTTPRequestHandler
import json
import logging
import os
import re
import select
import signal
import socket
import time
from urllib.parse import parse_qsl, unquote
import uuid

logger = logging.getLogger(__name__)
# The gateway's routes. A test keeps them equal to template.yaml.
ROUTES = {
    "GET": """/ /about /privacy /terms /workflows /templates /workflows/{proxy+} /connections /emails /credentials
        /tokens /runs /costs /audit /schedules /assets/{proxy+} /designer/{proxy+} /device /oauth/callback
        /auth/login /auth/callback /auth/error /auth/logout /health /api/catalog /internal/ops/status
        /hooks/dropbox /hooks/youtube /hooks/ses-notifications""".split(),
    "POST": """/hooks/dropbox /hooks/youtube /hooks/ses-notifications /hooks/custom/{source} /hooks/zoom/{proxy+}
        /hooks/slack/{proxy+} /hooks/webhook/{proxy+} /hooks/telegram/{proxy+} /hooks/developer""".split(),
    "ANY": "/api/admin/{proxy+} /api/agent/{proxy+}".split(),
}
CORS = {"access-control-allow-origin": "*", "access-control-allow-methods": "GET,POST",
        "access-control-allow-headers": "authorization,content-type,x-dropbox-signature"}
MAX_BODY = 6_000_000  # Lambda takes no larger event.
TEXT = re.compile(r"text/|application/(?:[\w.-]+\+)?(?:json|xml|javascript)\b", re.IGNORECASE)
RECEIVE_SECONDS = 10


def _pattern(route):
    return re.compile("".join(
        "(.+)" if part == "{proxy+}" else "([^/]+)" if part.startswith("{") else re.escape(part)
        for part in re.split(r"(\{[^}]+\})", route)))


_COMPILED = {method: [(re.findall(r"\{(\w+)\+?\}", route), _pattern(route)) for route in routes]
             for method, routes in ROUTES.items()}


def match(method, path):
    """The path's parameters, or None when the gateway has no such route."""
    for names, pattern in _COMPILED.get(method, []) + _COMPILED["ANY"]:
        found = pattern.fullmatch(path)
        if found:
            return dict(zip(names, found.groups()))
    return None


def build_event(method, target, headers, body, parameters, request_id):
    """``headers`` is a list of pairs, as received."""
    path, _, query = target.partition("?")
    joined, cookies = {}, []
    for name, value in headers:
        name = name.lower()
        if name == "cookie":
            cookies += [part.strip() for part in value.split(";") if part.strip()]
        else:
            joined[name] = f"{joined[name]},{value}" if name in joined else value
    values = {}
    for name, value in parse_qsl(query, keep_blank_values=True):
        values[name] = f"{values[name]},{value}" if name in values else value
    event = {
        "version": "2.0", "rawPath": unquote(path), "rawQueryString": query, "headers": joined,
        "requestContext": {
            "requestId": request_id, "domainName": joined.get("host", ""),
            "http": {"method": method, "path": unquote(path), "protocol": "HTTP/1.1",
                     # The proxy adds the last entry. The caller can write the ones before it.
                     "sourceIp": joined.get("x-forwarded-for", "").rpartition(",")[2].strip(),
                     "userAgent": joined.get("user-agent", "")}},
        "isBase64Encoded": False,
    }
    if cookies:
        event["cookies"] = cookies
    if values:
        event["queryStringParameters"] = values
    if parameters:
        event["pathParameters"] = parameters
    if body:
        try:
            if not TEXT.match(joined.get("content-type", "")):
                raise ValueError
            event["body"] = body.decode()
        except ValueError:
            event.update(body=base64.b64encode(body).decode(), isBase64Encoded=True)
    return event


class TimedOut(BaseException):
    """Not an Exception, so no handler can swallow it."""


class BadRequest(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


class Request(BaseHTTPRequestHandler):
    server_version, sys_version = "dapier", ""
    handler, seconds, spent = None, 30, False

    def setup(self):
        self.request.settimeout(RECEIVE_SECONDS)
        super().setup()

    def log_message(self, *_):
        pass  # The default log would hold query strings, which carry sign-in codes.

    def _body(self):
        if self.headers.get("transfer-encoding", "").lower() == "chunked":
            body = b""
            while True:
                try:
                    size = int(self.rfile.readline(32).split(b";")[0], 16)
                except ValueError:
                    raise BadRequest(400, "Bad Request") from None
                if size < 0 or len(body) + size > MAX_BODY:
                    raise BadRequest(413, "Request Entity Too Large")
                if size == 0:
                    while self.rfile.readline(8192).strip():
                        pass
                    return body
                body += self.rfile.read(size)
                self.rfile.readline(8)
        length = self.headers.get("content-length", "0")
        if not length.isdecimal():
            raise BadRequest(400, "Bad Request")
        if int(length) > MAX_BODY:
            raise BadRequest(413, "Request Entity Too Large")
        body = self.rfile.read(int(length))
        if len(body) != int(length):
            raise BadRequest(400, "Bad Request")
        return body

    def _answer(self, request_id):
        path = unquote(self.path.partition("?")[0])
        parameters = match(self.command, path)
        if parameters is None:
            if self.command == "OPTIONS" and self.headers.get("origin"):
                return {"statusCode": 204, "headers": {}, "body": ""}
            return _message(404, "Not Found")
        event = build_event(self.command, self.path, self.headers.items(), self._body(), parameters, request_id)

        def expire(*_):
            raise TimedOut

        signal.signal(signal.SIGALRM, expire)
        signal.setitimer(signal.ITIMER_REAL, self.seconds)
        try:
            return self.handler(event, None)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)

    def _serve(self):
        started, request_id = time.monotonic(), str(uuid.uuid4())
        self.close_connection = True
        try:
            response = self._answer(request_id)
            status = int(response["statusCode"])
            body = response.get("body") or ""
            body = base64.b64decode(body) if response.get("isBase64Encoded") else body.encode()
        except BadRequest as error:
            status, response, body = error.status, *_plain(error.message)
        except TimedOut:
            type(self).spent = True  # Whatever it was doing is unfinished: do not reuse the process.
            status, response, body = 503, *_plain("Service Unavailable")
        except OSError:
            return  # The caller went away or was too slow to send its request.
        except Exception:
            logger.exception("request %s failed", request_id)
            status, response, body = 500, *_plain("Internal Server Error")
        headers = list((response.get("headers") or {}).items())
        headers += [("set-cookie", cookie) for cookie in response.get("cookies") or []]
        if self.headers.get("origin"):
            headers += CORS.items() if self.command == "OPTIONS" else [
                ("access-control-allow-origin", CORS["access-control-allow-origin"])]
        try:
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, str(value).replace("\r", "").replace("\n", ""))
            self.send_header("x-request-id", request_id)
            if status != 204:
                self.send_header("content-length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except OSError:
            pass
        logger.info("%s %s %s %d ms %s", self.command, status, _logged(self.path),
                    (time.monotonic() - started) * 1000, request_id)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_HEAD = _serve


def _plain(message):
    return {"headers": {"content-type": "application/json"}}, json.dumps({"message": message}).encode()


def _message(status, message):
    response, body = _plain(message)
    return {"statusCode": status, "body": body.decode(), **response}


def _logged(target):
    """The path without its query, on one line. Hook names can be secrets, so only their kind."""
    path = target.partition("?")[0]
    if path.startswith("/hooks/"):
        path = "/".join(path.split("/")[:3])
    return path.encode("ascii", "backslashreplace").decode()[:200]


class Server:
    """The parent only starts and replaces processes. ``prepare`` runs in each of them
    and returns the handler, so nothing is opened before the fork."""

    def __init__(self, listener, prepare, *, processes=4, seconds=30):
        if processes < 1 or not 0 < seconds <= 300:
            raise ValueError("Invalid process count or time limit")
        self.listener, self.prepare, self.processes, self.seconds = listener, prepare, processes, seconds
        self.active = set()
        self.stopping = False

    def stop(self, *_):
        self.stopping = True

    def _work(self, parent):
        stopping = []
        signal.signal(signal.SIGTERM, lambda *_: stopping.append(True))
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        request = type("Bound", (Request,), {"handler": staticmethod(self.prepare()), "seconds": self.seconds})
        self.listener.setblocking(False)
        while not request.spent and os.getppid() == parent:
            # A caller who has connected before the stop still gets an answer.
            last = bool(stopping)
            if not select.select([self.listener], [], [], 0 if last else 0.5)[0]:
                if last:
                    return
                continue
            try:
                connection, address = self.listener.accept()
            except BlockingIOError:
                continue  # Another process took it.
            with connection:
                connection.setblocking(True)
                try:
                    request(connection, address, self)
                except OSError:
                    pass

    def step(self):
        for pid in list(self.active):
            if os.waitpid(pid, os.WNOHANG)[0]:
                self.active.remove(pid)
        while not self.stopping and len(self.active) < self.processes:
            parent = os.getpid()
            pid = os.fork()
            if pid == 0:
                code = 1
                try:
                    self._work(parent)
                    code = 0
                except BaseException as error:
                    logger.error("API process stopped: %s", type(error).__name__)
                    time.sleep(1)  # A process that cannot start must not spin.
                finally:
                    os._exit(code)
            self.active.add(pid)

    def run(self):
        for name in (signal.SIGTERM, signal.SIGINT):
            signal.signal(name, self.stop)
        while not self.stopping:
            self.step()
            time.sleep(0.2)
        self.listener.close()
        for pid in self.active:
            os.kill(pid, signal.SIGTERM)
        # A running request finishes. Its own time limit ends it at the latest.
        deadline = time.monotonic() + self.seconds + RECEIVE_SECONDS
        while self.active and time.monotonic() < deadline:
            self.step()
            time.sleep(0.05)
        for pid in self.active:
            os.kill(pid, signal.SIGKILL)


def listen(address, port):
    listener = socket.create_server((address, port), backlog=128)
    listener.set_inheritable(False)
    return listener
