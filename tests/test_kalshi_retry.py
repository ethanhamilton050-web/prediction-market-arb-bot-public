"""_request's 429 backoff-retry (R53): bounded, jittered retry on 429 READS only; everything
else surfaces. Pins the load-bearing details (re-sign per attempt, bounded awaited backoff,
429-only predicate) so a refactor can't quietly break them."""
import httpx
import pytest

import kalshi_api


class SeqClient:
    """Fake httpx client returning a preset sequence of responses, one per request."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = 0

    async def request(self, method, endpoint, *, params=None, json=None, headers=None):
        self.calls += 1
        return self._responses.pop(0)


def _resp(status, payload=None):
    req = httpx.Request("GET", "https://x/trade-api/v2/events")
    if payload is not None:
        return httpx.Response(status, json=payload, request=req)
    return httpx.Response(status, request=req)


def _client(monkeypatch, responses):
    """Build a KalshiClient wired to `responses`, with signing + real sleeps stubbed. Returns
    (client, spy) where spy records auth_headers calls and the backoff sleep durations."""
    spy = {"auth": 0, "sleeps": []}

    def _auth(*_a, **_k):
        spy["auth"] += 1
        return {}

    async def _sleep(delay, *_a, **_k):
        spy["sleeps"].append(delay)

    monkeypatch.setattr(kalshi_api, "auth_headers", _auth)
    monkeypatch.setattr(kalshi_api.asyncio, "sleep", _sleep)
    c = kalshi_api.KalshiClient(key_id="k", env="prod")
    c._pk = object()  # dummy so `self.private_key` doesn't try to load a PEM
    c._client = SeqClient(responses)
    # Huge buckets so take() never sleeps -> spy["sleeps"] captures ONLY backoff sleeps.
    c.read_bucket = kalshi_api.TokenBucket(1e9, 1e9)
    c.write_bucket = kalshi_api.TokenBucket(1e9, 1e9)
    return c, spy


async def test_request_retries_on_429_then_succeeds(monkeypatch):
    c, spy = _client(monkeypatch, [_resp(429), _resp(429), _resp(200, {"ok": True})])
    out = await c._request("GET", "/events")
    assert out == {"ok": True}
    assert c._client.calls == 3          # two retries, then the 200
    assert spy["auth"] == 3              # re-signed once PER attempt (not hoisted out of the loop)
    # two bounded, jittered backoff sleeps between the three attempts
    assert len(spy["sleeps"]) == 2
    assert 0 <= spy["sleeps"][0] <= kalshi_api.RETRY_429_BASE                       # attempt 0: [0, 0.5]
    assert 0 <= spy["sleeps"][1] <= min(kalshi_api.RETRY_429_CAP,
                                        kalshi_api.RETRY_429_BASE * 2)              # attempt 1: [0, 1.0]


async def test_request_gives_up_after_bounded_429s(monkeypatch):
    c, spy = _client(monkeypatch, [_resp(429)] * (kalshi_api.RETRY_429_MAX + 1))
    with pytest.raises(httpx.HTTPStatusError):
        await c._request("GET", "/events")
    assert c._client.calls == kalshi_api.RETRY_429_MAX + 1                          # bounded, not infinite
    assert len(spy["sleeps"]) == kalshi_api.RETRY_429_MAX                           # one sleep between each try
    assert all(0 <= s <= kalshi_api.RETRY_429_CAP for s in spy["sleeps"])          # every sleep capped


async def test_request_does_not_retry_non_429(monkeypatch):
    c, spy = _client(monkeypatch, [_resp(400), _resp(200, {"ok": True})])
    with pytest.raises(httpx.HTTPStatusError):
        await c._request("GET", "/events")
    assert c._client.calls == 1          # a 400 surfaces immediately, no retry
    assert spy["sleeps"] == []


async def test_request_retries_429_but_not_a_following_5xx(monkeypatch):
    # Predicate must be status == 429, not >= 429 / is_error: a 5xx after a 429 surfaces.
    c, _ = _client(monkeypatch, [_resp(429), _resp(500)])
    with pytest.raises(httpx.HTTPStatusError):
        await c._request("GET", "/events")
    assert c._client.calls == 2          # 429 retried once, then the 500 surfaces (not retried)


async def test_request_does_not_retry_writes(monkeypatch):
    # A 429 on order placement must NOT auto-retry (double-submit risk); executor owns that.
    c, spy = _client(monkeypatch, [_resp(429), _resp(200, {"ok": True})])
    with pytest.raises(httpx.HTTPStatusError):
        await c._request("POST", "/portfolio/orders", write=True, json_body={"x": 1})
    assert c._client.calls == 1          # write 429 surfaces immediately, no retry
    assert spy["sleeps"] == []
