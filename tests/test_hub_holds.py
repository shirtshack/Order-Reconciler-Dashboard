"""Orders the Support Hub holds are left out of every send."""
from types import SimpleNamespace as NS

import httpx
import pytest

from printify_send.config import hub_settings
from printify_send.core import hub_holds as hh

BASE, TOKEN = "https://hub.test", "t" * 40


def _transport(status=200, body=None, text=None, calls=None):
    def handler(request):
        if calls is not None:
            calls.append(str(request.url))
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        if text is not None:
            return httpx.Response(status, text=text)
        return httpx.Response(status, json=body if body is not None else [])
    return httpx.MockTransport(handler)


def _entry(order_id, kind="hold", store="store_a", **kw):
    return {"brand_slug": store, "shopify_order_id": order_id, "shopify_order_name": f"#{order_id}",
            "kind": kind, "since": "2026-12-07T10:00:00+00:00", **kw}


def _result(order_id, safe=True):
    return NS(shop_order_id=str(order_id), shop_order_label=f"#{order_id}", is_safe_to_send=safe,
              printify_order_id=f"p{order_id}")


@pytest.fixture
def mock_http(monkeypatch):
    def use(transport):
        monkeypatch.setattr(hh, "_client", lambda timeout: httpx.Client(transport=transport, timeout=timeout))
    return use


def test_fetch_ok_builds_map_with_str_ids(mock_http):
    mock_http(_transport(body=[_entry(123, reason="waiting for address", ticket_number="T-1", url="u"),
                               _entry("456", kind="address"), _entry("789", kind="size")]))
    hl = hh.fetch_holds(BASE, TOKEN)
    assert hl.ok and hl.error is None
    assert hl.holds[("store_a", "123")] == {"reason": "waiting for address", "ticket_number": "T-1", "url": "u"}
    assert hl.holds[("store_a", "456")]["reason"] == "address change in progress"
    assert hl.holds[("store_a", "789")]["reason"] == "size change in progress"
    sendable, held = hh.split([_result(123), _result(1)], "store_a", hl)
    assert [r.shop_order_id for r in held] == ["123"]


@pytest.mark.parametrize("transport", [
    _transport(status=500, body={"error": "x"}),
    _transport(status=401, body={"error": "x"}),
    _transport(text="<html>"),
])
def test_fetch_non_200_or_bad_json_is_not_ok(mock_http, transport):
    mock_http(transport)
    hl = hh.fetch_holds(BASE, TOKEN)
    assert hl.ok is False and hl.holds == {}
    assert hl.error and len(hl.error) <= 120


def test_fetch_network_error_is_not_ok(mock_http):
    def boom(request):
        raise httpx.ConnectError("refused")
    mock_http(httpx.MockTransport(boom))
    hl = hh.fetch_holds(BASE, TOKEN)
    assert hl.ok is False and "ConnectError" in hl.error


def test_split_moves_held_out_of_sendable():
    hl = hh.HoldList(ok=True, error=None, holds={("store_a", "2"): {"reason": "r", "ticket_number": "T", "url": ""},
                                                 ("store_b", "1"): {"reason": "r", "ticket_number": "T", "url": ""}})
    sendable, held = hh.split([_result(1), _result(2), _result(3)], "store_a", hl)
    assert [r.shop_order_id for r in sendable] == ["1", "3"]
    assert [r.shop_order_id for r in held] == ["2"]


def test_final_check_skips_order_held_since_load(mock_http):
    mock_http(_transport(body=[_entry("2")]))
    loaded = hh.HoldList(ok=True, error=None, holds={})
    to_send, _ = hh.split([_result(1), _result(2), _result(3)], "store_a", loaded)
    send, skipped = hh.final_check(to_send, "store_a", BASE, TOKEN)
    assert [r.shop_order_id for r in send] == ["1", "3"]
    assert [r.shop_order_id for r in skipped] == ["2"]


def test_final_check_unreachable_blocks_without_override(mock_http):
    mock_http(_transport(status=503, body={}))
    send, skipped = hh.final_check([_result(1), _result(2)], "store_a", BASE, TOKEN)
    assert send == [] and [r.shop_order_id for r in skipped] == ["1", "2"]


def test_final_check_unreachable_sends_with_override(mock_http):
    mock_http(_transport(status=503, body={}))
    send, skipped = hh.final_check([_result(1), _result(2)], "store_a", BASE, TOKEN, override=True)
    assert [r.shop_order_id for r in send] == ["1", "2"] and skipped == []


def test_no_hub_settings_means_not_ok(monkeypatch):
    assert hub_settings({}) is None
    assert hub_settings({"support_hub": {"base_url": "https://hub.test"}}) is None
    assert hub_settings({"support_hub": {"base_url": "https://hub.test/", "worker_token": TOKEN}}) \
        == ("https://hub.test", TOKEN)
    called = []
    monkeypatch.setattr(hh, "fetch_holds", lambda *a, **k: called.append(1))
    hl = hh.load(None)
    assert called == [] and hl.ok is False and hl.error == "hub not configured"
    send, skipped = hh.final_check([_result(1)], "store_a", None, None)
    assert send == [] and len(skipped) == 1
