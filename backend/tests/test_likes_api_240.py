"""Tests de la integración con la API de Likes 2.4.0 (requests simulado, sin red)."""
import sys
import time
from types import SimpleNamespace as N

import pytest

sys.path.insert(0, "/app/backend")
import likes_client as lc  # noqa: E402


def resp(status=200, body=None, headers=None):
    return N(status_code=status, json=lambda: body, headers=headers or {}, text=str(body)[:200])


@pytest.fixture(autouse=True)
def reset(monkeypatch):
    monkeypatch.setattr(lc, "get_token", lambda: "tok")
    lc._rate_hits.clear(); lc._line_backoff.clear(); lc._cdrs_cache.clear()
    monkeypatch.setattr(lc.time, "sleep", lambda s: None)
    yield


def route(monkeypatch, handler):
    calls = []

    def fake_get(url, params=None, headers=None, timeout=None):
        path = url.replace(lc.LIKES_API_URL, "")
        calls.append((path, dict(params or {})))
        return handler(path, dict(params or {}))
    monkeypatch.setattr(lc.requests, "get", fake_get)
    return calls


def test_subscriptions_v2_paginates_and_normalizes(monkeypatch):
    pages = {
        None: {"items": [{"subscriptionId": "S1", "products": [{
            "productId": "1411", "lineNumber": "600000001", "type": "Main", "family": "Mobile",
            "optionalProducts": [{"productId": "OPT1", "type": "Main"}],
            "promotionProducts": [{"productId": "PRO1"}],
            "historicalProducts": [{"productId": "OLD1", "lineNumber": "600000001"}]}]}], "nextToken": "T2"},
        "T2": {"items": [{"subscriptionId": "S2", "products": [{"productId": "1500", "lineNumber": "910000001", "type": "Main", "family": "Fixed"}]}]},
    }
    calls = route(monkeypatch, lambda p, q: resp(200, pages[q.get("nextToken")]) if p == "/subscriptions-v2" else resp(404))
    subs = lc.get_subscriptions("12345678Z")
    assert [c[0] for c in calls] == ["/subscriptions-v2", "/subscriptions-v2"]
    assert calls[0][1]["limit"] == 100 and calls[1][1]["nextToken"] == "T2"
    assert [s["subscriptionId"] for s in subs] == ["S1", "S2"]
    prods = subs[0]["products"]
    assert [p["productId"] for p in prods] == ["1411", "OPT1"]          # histórico y promo NO se aplanan
    opt = prods[1]
    assert opt["type"] == "Optional" and opt["lineNumber"] == "600000001" and opt["parentLineNumber"] == "600000001"
    assert prods[0]["historicalProducts"][0]["productId"] == "OLD1"


def test_subscriptions_falls_back_to_v1(monkeypatch):
    calls = route(monkeypatch, lambda p, q: resp(200, [{"subscriptionId": "V1"}]) if p == "/subscriptions" else resp(404, {}))
    assert lc.get_subscriptions("X")[0]["subscriptionId"] == "V1"
    assert [c[0] for c in calls] == ["/subscriptions-v2", "/subscriptions"]


def test_gb_429_waits_and_retries(monkeypatch):
    state = {"n": 0}

    def h(p, q):
        state["n"] += 1
        if state["n"] == 1:
            return resp(429, {"retryAfterSec": 3}, {"Retry-After": "3"})
        return resp(200, {"usedGB": 2, "fromCache": True, "cachedAt": "2026-12-20T10:00:00Z", "stale": True})
    route(monkeypatch, h)
    gb = lc.get_line_gb("600000001")
    assert gb["stale"] is True and gb["cachedAt"] and state["n"] == 2


def test_429_long_retry_backs_off_line(monkeypatch):
    calls = route(monkeypatch, lambda p, q: resp(429, {"retryAfterSec": 120}, {"Retry-After": "120"}))
    assert lc.get_line_svas("600000002") is None or lc.get_line_svas("600000002") == []
    n = len(calls)
    lc.get_line_svas("600000002")
    assert len(calls) == n  # en backoff: no vuelve a llamar


def test_cdrs_503_backoff_and_12h_cache(monkeypatch):
    calls = route(monkeypatch, lambda p, q: resp(503, {"message": "CONSUMPTION_TEMPORARILY_UNAVAILABLE"}, {"Retry-After": "600"}))
    assert lc.get_line_cdrs("600000003") == []
    assert lc.get_line_cdrs("600000003") == []
    assert len([c for c in calls if c[0] == "/line/cdrs"]) == 1
    lc._line_backoff.clear()
    calls2 = route(monkeypatch, lambda p, q: resp(200, [{"type": "VOICE", "price": 1.5, "destinationCountry": "ESPAÑA"}]))
    first = lc.get_line_cdrs("910000001", "2026-11")
    again = lc.get_line_cdrs("910000001", "2026-11")
    assert first == again and len(calls2) == 1
    assert calls2[0][1] == {"lineNumber": "910000001", "yearMonth": "2026-11"}


def test_rate_limiter_spaces_calls(monkeypatch):
    route(monkeypatch, lambda p, q: resp(200, {}))
    waits = []
    monkeypatch.setattr(lc.time, "sleep", lambda s: waits.append(s) or lc._rate_hits.clear())
    for i in range(lc.RATE_MAX + 3):
        lc._live_get("/line/svas", {"lineNumber": str(i)})
    assert waits, "debe esperar al superar el límite por ventana"


def test_non_rate_paths_not_limited(monkeypatch):
    route(monkeypatch, lambda p, q: resp(200, []))
    for _ in range(lc.RATE_MAX + 5):
        lc._live_get("/products/brand", {})
    assert not lc._rate_hits


def test_products_cost_price_passthrough(monkeypatch):
    route(monkeypatch, lambda p, q: resp(200, [{"productId": "1", "family": "Mobile", "price": 10, "costPrice": 6.5}]))
    assert lc.get_products("Mobile")[0]["costPrice"] == 6.5
