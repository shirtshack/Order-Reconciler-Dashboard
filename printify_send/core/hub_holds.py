"""Orders the Support Hub says must not go to production yet.

The hub lists them at GET <base_url>/api/worker/changes-in-progress (bearer token):
a ticket's hold on an order, and address or size changes still being made. The
dashboard leaves every one of them out of the safe list on load, and asks again at
the moment of sending, because a hold can be placed after the page was loaded.

If the hub can't be reached the list is "not ok": the dashboard shows a red banner
and only sends behind a second tick (override). It never treats a failed fetch as
"nothing is held".
"""
from dataclasses import dataclass, field

import httpx

DEFAULT_REASONS = {
    "address": "address change in progress",
    "size": "size change in progress",
}
KINDS = ("hold", "address", "size")


@dataclass
class HoldList:
    ok: bool
    error: str | None
    holds: dict = field(default_factory=dict)   # (store, order_id_str) -> {reason, ticket_number, url}


def _client(timeout):
    return httpx.Client(timeout=timeout, follow_redirects=True)


def _short(text, cap=120):
    text = " ".join(str(text).split())
    return text if len(text) <= cap else text[: cap - 3] + "..."


def fetch_holds(base_url, token, timeout=8) -> HoldList:
    url = base_url.rstrip("/") + "/api/worker/changes-in-progress"
    try:
        with _client(timeout) as c:
            r = c.get(url, headers={"Authorization": f"Bearer {token}"})
    except Exception as e:  # network boundary: any failure means "can't check"
        return HoldList(False, _short(f"{type(e).__name__}: {e}"))
    if r.status_code != 200:
        return HoldList(False, f"hub answered {r.status_code}")
    try:
        entries = r.json()
    except ValueError:
        return HoldList(False, "hub answered with something that is not JSON")
    if not isinstance(entries, list):
        return HoldList(False, "hub answered with an unexpected shape")
    holds = {}
    for e in entries:
        if not isinstance(e, dict) or e.get("kind") not in KINDS:
            continue
        store, order_id = e.get("brand_slug"), e.get("shopify_order_id")
        if not store or order_id in (None, ""):
            continue
        key = (str(store), str(order_id))
        if key in holds and e.get("kind") != "hold":
            continue   # a ticket's own hold reason wins over a change in progress
        holds[key] = {
            "reason": e.get("reason") or DEFAULT_REASONS.get(e.get("kind"), "held"),
            "ticket_number": e.get("ticket_number") or "",
            "url": e.get("url") or "",
        }
    return HoldList(True, None, holds)


def load(settings) -> HoldList:
    """settings is hub_settings(...) output: (base_url, token) or None."""
    if not settings:
        return HoldList(False, "hub not configured")
    return fetch_holds(*settings)


def split(results, store, holdlist: HoldList):
    """(sendable, held): results whose Shopify order the hub holds go to held."""
    sendable, held = [], []
    for r in results:
        (held if (store, str(r.shop_order_id)) in holdlist.holds else sendable).append(r)
    return sendable, held


def final_check(to_send, store, base_url, token, override=False):
    """Ask the hub again right before sending. Returns (send, skipped).
    Hub unreachable: everything is skipped unless override (Mike ticked send anyway)."""
    hl = load((base_url, token) if base_url and token else None)
    if not hl.ok:
        return (list(to_send), []) if override else ([], list(to_send))
    return split(to_send, store, hl)
