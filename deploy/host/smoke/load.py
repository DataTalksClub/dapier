"""Requests through the proxy until /out/stop-NAME exists. Exit 1 if one was not answered as expected."""
from collections import Counter
import http.client
import json
from pathlib import Path
import ssl
import sys
import threading
import time

name, stop = sys.argv[1], Path(f"/out/stop-{sys.argv[1]}")
tokens = json.loads(Path("/out/tokens.json").read_text())
context = ssl._create_unverified_context()  # A made-up certificate.
session, body = {"Authorization": f"Bearer {tokens['session']}"}, json.dumps({"order": 3})
CALLS = [("GET", "/health", None, {}, 200), ("GET", "/api/agent/overview?section=activity", None, session, 200),
         ("POST", "/hooks/webhook/shop", body, {"Content-Type": "application/json", "Authorization": f"Bearer {tokens['hook']}"}, 202)]
answers, slowest = Counter(), Counter()


def client(number):
    count = number
    while not stop.exists():
        method, path, data, headers, expected = CALLS[count % 3]
        count += 1
        started = time.monotonic()
        try:
            connection = http.client.HTTPSConnection("dapier.dtcdev.click", timeout=40, context=context)
            connection.request(method, path, data, headers)
            response = connection.getresponse()
            response.read()
            connection.close()
            result = "ok" if response.status == expected else response.status
        except OSError as error:
            result = type(error).__name__
        answers[method, path, result] += 1
        slowest[path] = max(slowest[path], round(time.monotonic() - started, 1))
        time.sleep(0.05)


threads = [threading.Thread(target=client, args=(number,)) for number in range(6)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
print(name, dict(answers), "slowest", dict(slowest), flush=True)
sys.exit(any(result != "ok" for _, _, result in answers))
