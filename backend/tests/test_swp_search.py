"""The trip-list search: first page, then the other pages at the same time, in page order, with the network faked."""
import threading
import time

import pytest

from app.services.swp import client, progress


class FakeSearch:
    """Stands in for client._trip_call: serves `total` trips 50 a page and records how the calls overlapped."""

    def __init__(self, total, delay=0.0, fail_on=None):
        self.total, self.delay, self.fail_on = total, delay, fail_on
        self.pages, self.running, self.max_running = [], 0, 0
        self.lock = threading.Lock()

    def __call__(self, method, path, token, **kwargs):
        page = kwargs["json"]["from"]
        with self.lock:
            self.pages.append(page)
            self.running += 1
            self.max_running = max(self.max_running, self.running)
        try:
            time.sleep(self.delay)
            if page == self.fail_on:
                raise client.SwpError("boom")
            first, last = page * 50, min((page + 1) * 50, self.total)
            return {"overallTotal": self.total, "records": [{"tripID": f"t{n}"} for n in range(first, last)]}
        finally:
            with self.lock:
                self.running -= 1


@pytest.fixture
def two_keys(monkeypatch):
    monkeypatch.setattr(client, "trip_keys", lambda: ["key-1", "key-2"])
    monkeypatch.setattr(client.config, "SWP_PAGES_IN_FLIGHT", 4)
    monkeypatch.setattr(client.config, "SWP_PROGRAM_ID", "4521")


def test_every_page_is_fetched_and_the_records_come_back_in_page_order(monkeypatch, two_keys):
    fake = FakeSearch(total=230)   # 5 pages: 4 x 50 and 30
    monkeypatch.setattr(client, "_trip_call", fake)
    trips = client.search_trips("token", "Arrived")
    assert [t["tripID"] for t in trips] == [f"t{n}" for n in range(230)]
    assert sorted(fake.pages) == [0, 1, 2, 3, 4]


def test_the_first_page_is_fetched_alone_and_first(monkeypatch, two_keys):
    fake = FakeSearch(total=500, delay=0.02)
    monkeypatch.setattr(client, "_trip_call", fake)
    client.search_trips("token", "Arrived")
    assert fake.pages[0] == 0


def test_the_other_pages_are_in_flight_at_the_same_time(monkeypatch, two_keys):
    fake = FakeSearch(total=50 * 9, delay=0.05)   # 9 pages
    monkeypatch.setattr(client, "_trip_call", fake)
    started = time.monotonic()
    client.search_trips("token", "Arrived")
    elapsed = time.monotonic() - started
    assert fake.max_running > 1
    assert fake.max_running <= client.pages_in_flight() == 8
    assert elapsed < 9 * 0.05    # one at a time would take 9 x 0.05 s


def test_one_page_in_flight_per_key_can_be_asked_for(monkeypatch, two_keys):
    monkeypatch.setattr(client.config, "SWP_PAGES_IN_FLIGHT", 1)
    assert client.pages_in_flight() == 2
    monkeypatch.setattr(client.config, "SWP_PAGES_IN_FLIGHT", 0)
    assert client.pages_in_flight() == 2   # never fewer than one per key


class Answer:
    def __init__(self, status, body=None, text=""):
        self.status_code, self._body, self.text = status, body or {}, text

    def json(self):
        return self._body


@pytest.fixture
def scripted_swp(monkeypatch):
    """client._send replaced by a list of answers; sleeping is skipped. Returns the list of calls made."""
    for name in ("SWP_BASE_URL", "SWP_SECURITY_KEY", "SWP_TRIP_KEY", "SWP_USER", "SWP_PASS"):
        monkeypatch.setattr(client.config, name, "x")
    monkeypatch.setattr(client.config, "SWP_TRIP_KEY_2", "")
    monkeypatch.setattr(client.time, "sleep", lambda s: None)
    state = {"answers": [], "calls": []}

    def send(method, path, key, token, **kwargs):
        state["calls"].append(path)
        answer = state["answers"].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(client, "_send", send)
    return state


def test_a_gateway_timeout_is_tried_again(scripted_swp):
    scripted_swp["answers"] = [Answer(504, text="<html>gateway timeout</html>"), Answer(200, {"records": [{"tripID": "t1"}]})]
    assert client._trip_call("POST", "/x", "token") == {"records": [{"tripID": "t1"}]}
    assert len(scripted_swp["calls"]) == 2


def test_a_dropped_request_is_tried_again(scripted_swp):
    scripted_swp["answers"] = [client.SwpError("Could not reach the SWP API: timed out"), Answer(200, {"ok": True})]
    assert client._trip_call("POST", "/x", "token") == {"ok": True}


def test_a_gateway_error_that_keeps_coming_is_reported_after_four_tries(scripted_swp):
    scripted_swp["answers"] = [Answer(504, text="gateway timeout")] * 4
    with pytest.raises(client.SwpError, match="504"):
        client._trip_call("POST", "/x", "token")
    assert len(scripted_swp["calls"]) == 4


def test_an_ordinary_error_is_not_tried_again(scripted_swp):
    scripted_swp["answers"] = [Answer(400, text="bad request")]
    with pytest.raises(client.SwpError, match="400"):
        client._trip_call("POST", "/x", "token")
    assert len(scripted_swp["calls"]) == 1


def test_a_status_with_no_trips_is_one_call(monkeypatch, two_keys):
    fake = FakeSearch(total=0)
    monkeypatch.setattr(client, "_trip_call", fake)
    assert client.search_trips("token", "Draft") == [] and fake.pages == [0]


def test_a_single_page_is_one_call(monkeypatch, two_keys):
    fake = FakeSearch(total=12)
    monkeypatch.setattr(client, "_trip_call", fake)
    assert len(client.search_trips("token", "InTransit")) == 12 and fake.pages == [0]


def test_a_failed_page_raises(monkeypatch, two_keys):
    monkeypatch.setattr(client, "_trip_call", FakeSearch(total=50 * 6, delay=0.01, fail_on=3))
    with pytest.raises(client.SwpError, match="boom"):
        client.search_trips("token", "Arrived")


def test_the_progress_total_counts_the_pages_still_to_come(monkeypatch, two_keys):
    monkeypatch.setattr(client, "_trip_call", FakeSearch(total=50 * 6))
    tracked = progress.start("search-test", total=1)   # one call (the first page's) was already expected
    client.search_trips("token", "Arrived")
    assert tracked.total == 1 + 5
