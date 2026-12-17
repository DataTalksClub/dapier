"""Regression tests for interrupted Dapier pagination, using synthetic data."""

from http.client import IncompleteRead, RemoteDisconnected
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import pytest

from dapier_cli import api

PAGE = "/api/agent/gmail/messages?page_token=privatecursor"


def request(method="GET"):
    return api._request("https://example.test", method, PAGE, {"token": "secret"}, debug=True)


def response(body):
    result = MagicMock(status=200)
    result.__enter__.return_value = result
    if isinstance(body, Exception):
        result.read.side_effect = body
    else:
        result.read.return_value = body
    return result


@patch("dapier_cli.api.time.sleep")
@patch("dapier_cli.api.urllib.request.urlopen")
def test_retries_exact_page_and_discards_partial_bytes(open_url, sleep, capsys):
    partial = response(IncompleteRead(b'{"messages":['))
    open_url.side_effect = [RemoteDisconnected(), partial, response(b'{"messages":[1]}')]
    assert request() == (200, {"messages": [1]})
    assert [c.args[0].full_url for c in open_url.call_args_list] == ["https://example.test" + PAGE] * 3
    partial.__exit__.assert_called_once()
    assert sleep.call_count == 2
    output = capsys.readouterr().out
    assert "privatecursor" not in output and "secret" not in output


@pytest.mark.parametrize("method,attempts", [("GET", 3), ("POST", 1), ("PATCH", 1), ("DELETE", 1)])
@patch("dapier_cli.api.time.sleep")
@patch("dapier_cli.api.urllib.request.urlopen")
def test_bounded_retries_for_reads_only(open_url, sleep, method, attempts):
    open_url.side_effect = URLError(RemoteDisconnected("secret"))
    with pytest.raises(api.ApiError, match="Connection interrupted") as error:
        request(method)
    assert "secret" not in str(error.value)
    assert open_url.call_count == attempts
    assert sleep.call_count == attempts - 1


@patch("dapier_cli.api.urllib.request.urlopen")
def test_rate_limit_with_broken_body_is_still_rate_limit(open_url):
    stream = MagicMock(closed=False)
    stream.read.side_effect = IncompleteRead(b"partial")
    open_url.side_effect = HTTPError("https://example.test", 429, "slow down", {}, stream)
    assert request() == (429, {})
    open_url.assert_called_once()


@pytest.mark.parametrize("method,attempts", [("GET", 3), ("POST", 1)])
@patch("dapier_cli.api.time.sleep")
@patch("dapier_cli.api.urllib.request.urlopen")
def test_timeout_retries_only_the_same_read(open_url, sleep, method, attempts):
    open_url.side_effect = [
        URLError(TimeoutError("secret")),
        response(TimeoutError("secret")),
        response(b'{"chunked":true}'),
    ]
    path = "/api/agent/gdrive/files/clip/content?offset=3145728"
    args = ("https://example.test", method, path, {"token": "secret"})
    if method == "GET":
        assert api._request(*args) == (200, {"chunked": True})
    else:
        with pytest.raises(api.ApiError, match="timed out") as error:
            api._request(*args)
        assert "secret" not in str(error.value)
    assert [call.args[0].full_url for call in open_url.call_args_list] == [
        "https://example.test" + path
    ] * attempts
    assert sleep.call_count == attempts - 1
