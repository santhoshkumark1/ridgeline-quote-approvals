import httpx
import pytest

from app.config import StockApiSettings
from app.stock import StockClient

SETTINGS = StockApiSettings(base_url="http://stock.test", timeout_seconds=1, max_retries=3,
                            backoff_base_seconds=0.5, backoff_max_seconds=4)


def item(part, dal=5, phx=0, atl=0, as_of="2026-10-12T08:00:00-05:00"):
    return {"part_number": part, "warehouses": {"DAL": dal, "PHX": phx, "ATL": atl}, "as_of": as_of}


def ok_handler(request):
    parts = request.url.params["part_numbers"].split(",")
    known = [p for p in parts if p != "MISSING"]
    return httpx.Response(200, json={"items": [item(p) for p in known],
                                     "not_found": [p for p in parts if p == "MISSING"]})


def client(responses, sleeps, settings=SETTINGS):
    """responses: list of callables or Responses served in turn; the last one repeats."""
    calls = []

    def handler(request):
        calls.append(request)
        step = responses[min(len(calls) - 1, len(responses) - 1)]
        return step(request) if callable(step) else step

    c = StockClient(settings, transport=httpx.MockTransport(handler), sleep=sleeps.append)
    return c, calls


def unavailable_503(retry_after=2):
    return httpx.Response(503, json={"error": "service_unavailable", "retry_after_seconds": retry_after})


def test_uses_batch_endpoint_and_splits_found_and_not_found():
    sleeps = []
    c, calls = client([ok_handler], sleeps)
    lookup = c.get_stock(["P1", "MISSING", "P1"])
    assert calls[0].url.path == "/v1/stock"
    assert calls[0].url.params["part_numbers"] == "P1,MISSING"  # de-duplicated
    assert lookup.readings["P1"].warehouses == {"DAL": 5, "PHX": 0, "ATL": 0}
    assert lookup.not_found == {"MISSING"}
    assert lookup.unavailable == {} and sleeps == []


def test_requests_at_most_50_parts_per_call():
    sleeps = []
    c, calls = client([ok_handler], sleeps)
    lookup = c.get_stock([f"P{i}" for i in range(120)])
    assert [len(r.url.params["part_numbers"].split(",")) for r in calls] == [50, 50, 20]
    assert len(lookup.readings) == 120


def test_retries_503_honouring_retry_after_then_succeeds():
    sleeps = []
    c, calls = client([unavailable_503(2), unavailable_503(0), ok_handler], sleeps)
    lookup = c.get_stock(["P1"])
    assert len(calls) == 3
    assert sleeps == [2, 1.0]  # max(backoff 0.5, retry_after 2); then backoff 0.5*2 = 1.0
    assert "P1" in lookup.readings


def test_retry_after_and_backoff_are_capped():
    sleeps = []
    c, _ = client([unavailable_503(600)], sleeps)
    c.get_stock(["P1"])
    assert sleeps == [4, 4, 4]


def test_exponential_backoff_on_timeouts_then_marks_unavailable():
    sleeps = []

    def timeout(request):
        raise httpx.ReadTimeout("slow", request=request)

    c, calls = client([timeout], sleeps, StockApiSettings(base_url="http://stock.test", max_retries=3,
                                                          backoff_base_seconds=0.5, backoff_max_seconds=10))
    lookup = c.get_stock(["P1", "P2"])
    assert len(calls) == 4
    assert sleeps == [0.5, 1.0, 2.0]
    assert lookup.readings == {}
    assert set(lookup.unavailable) == {"P1", "P2"}
    assert "timeout" in lookup.unavailable["P1"] and "4 attempt" in lookup.unavailable["P1"]


def test_connection_errors_are_retried():
    sleeps = []

    def refused(request):
        raise httpx.ConnectError("refused", request=request)

    c, calls = client([refused, ok_handler], sleeps)
    assert "P1" in c.get_stock(["P1"]).readings
    assert len(calls) == 2


@pytest.mark.parametrize("response", [
    httpx.Response(500, json={}),
    httpx.Response(400, json={"error": "bad"}),
    httpx.Response(200, text="not json"),
    httpx.Response(200, json={"unexpected": True}),
])
def test_other_failures_are_not_retried_and_mark_unavailable(response):
    sleeps = []
    c, calls = client([response], sleeps)
    lookup = c.get_stock(["P1"])
    assert len(calls) == 1 and sleeps == []
    assert "P1" in lookup.unavailable


def test_bad_or_missing_items_are_unavailable_not_guessed():
    sleeps = []
    body = {"items": [{"part_number": "P1", "warehouses": {"DAL": -1}, "as_of": "2026-10-12T08:00:00-05:00"}],
            "not_found": []}
    c, _ = client([httpx.Response(200, json=body)], sleeps)
    lookup = c.get_stock(["P1", "P2"])
    assert lookup.readings == {}
    assert "unreadable" in lookup.unavailable["P1"]
    assert "missing from stock API response" in lookup.unavailable["P2"]


def test_attempt_count_is_what_was_actually_sent():
    sleeps = []
    c, calls = client([unavailable_503(0)], sleeps)
    reason = c.get_stock(["P1"]).unavailable["P1"]
    assert len(calls) == 4 and "gave up after 4 attempt(s)" in reason


def test_no_retries_configured_means_one_attempt():
    sleeps = []
    c, calls = client([unavailable_503(0)], sleeps,
                      StockApiSettings(base_url="http://stock.test", max_retries=0))
    assert "gave up after 1 attempt(s)" in c.get_stock(["P1"]).unavailable["P1"]
    assert len(calls) == 1 and sleeps == []


def test_fatal_error_after_retries_reports_which_attempt():
    sleeps = []
    c, calls = client([unavailable_503(0), httpx.Response(500, json={})], sleeps)
    reason = c.get_stock(["P1"]).unavailable["P1"]
    assert len(calls) == 2 and reason == "HTTP 500; not retried (attempt 2 of 4)"


@pytest.mark.parametrize("response", [
    httpx.Response(503, json=["not", "an", "object"]),                     # 503 with odd body
    httpx.Response(200, json={"items": [], "not_found": [["P1"]]}),         # unhashable not_found
    httpx.Response(200, json={"items": [{"part_number": ["P1"]}], "not_found": []}),
    httpx.Response(200, json={"items": [{"part_number": "P1", "warehouses": {}, "as_of": 5}],
                              "not_found": []}),
])
def test_malformed_replies_mark_unavailable_instead_of_crashing(response):
    c, _ = client([response], [])
    lookup = c.get_stock(["P1"])
    assert lookup.readings == {} and "P1" in lookup.unavailable
