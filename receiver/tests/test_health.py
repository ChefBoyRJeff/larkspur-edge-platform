"""The hourly poison-queue check: what it asks Azure for, and what it tells healthchecks.io."""

from io import BytesIO
from typing import Self
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from larkspur_receiver.health import check, queue_length, report

SERVICE = "https://example.queue.core.windows.net/"
PING = "https://hc-ping.com/00000000-0000-4000-8000-000000000000"
QUEUES = ["larkspur-events-dev-poison", "larkspur-events-prod-poison"]


class Reply:
    def __init__(self, headers: dict[str, str] | None = None) -> None:
        self.headers = headers or {}

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class FakeWeb:
    """Answers queue metadata requests from `counts`; records every request."""

    def __init__(self, counts: dict[str, int | None], fail_queue: str | None = None) -> None:
        self.counts = counts
        self.fail_queue = fail_queue
        self.requests: list[Request] = []

    def __call__(self, request: Request, timeout: float) -> Reply:
        self.requests.append(request)
        url = request.full_url
        if url.startswith(PING):
            return Reply()
        queue = url.removeprefix(SERVICE).split("?")[0]
        if queue == self.fail_queue:
            raise HTTPError(url, 403, "Forbidden", {}, BytesIO(b"no"))  # type: ignore[arg-type]
        count = self.counts[queue]
        return Reply({} if count is None else {"x-ms-approximate-messages-count": str(count)})

    def pings(self) -> list[tuple[str, str]]:
        return [
            (r.full_url, (r.data or b"").decode())
            for r in self.requests
            if r.full_url.startswith(PING)
        ]


def test_the_count_comes_from_queue_metadata_with_the_token() -> None:
    web = FakeWeb({QUEUES[0]: 3})
    assert queue_length(SERVICE, QUEUES[0], "token-1", web) == 3
    request = web.requests[0]
    assert request.full_url == f"{SERVICE}{QUEUES[0]}?comp=metadata"
    assert request.get_method() == "GET"
    assert request.get_header("Authorization") == "Bearer token-1"
    assert request.get_header("X-ms-version")


def test_a_missing_count_is_an_error() -> None:
    with pytest.raises(ValueError, match="no message count"):
        queue_length(SERVICE, QUEUES[0], "t", FakeWeb({QUEUES[0]: None}))


def test_only_https_is_used() -> None:
    with pytest.raises(ValueError, match="https"):
        queue_length("http://example.queue.core.windows.net/", QUEUES[0], "t", FakeWeb({}))
    with pytest.raises(ValueError, match="https"):
        report("http://hc-ping.com/x", {QUEUES[0]: 0}, FakeWeb({}))


def test_empty_queues_ping_success() -> None:
    web = FakeWeb({QUEUES[0]: 0, QUEUES[1]: 0})
    assert check(SERVICE, QUEUES, "t", PING, web) == {QUEUES[0]: 0, QUEUES[1]: 0}
    assert web.pings() == [
        (PING, "poison queues: larkspur-events-dev-poison 0, larkspur-events-prod-poison 0")
    ]


def test_any_poison_message_reports_a_failure() -> None:
    web = FakeWeb({QUEUES[0]: 0, QUEUES[1]: 2})
    check(SERVICE, QUEUES, "t", PING, web)
    assert web.pings() == [
        (
            f"{PING}/fail",
            "poison queues: larkspur-events-dev-poison 0, larkspur-events-prod-poison 2",
        )
    ]


def test_a_failed_count_reports_a_failure_and_raises() -> None:
    web = FakeWeb({QUEUES[0]: 0, QUEUES[1]: 0}, fail_queue=QUEUES[1])
    with pytest.raises(HTTPError):
        check(SERVICE, QUEUES, "t", PING, web)
    assert web.pings() == [(f"{PING}/fail", "poison check failed: HTTPError")]
