"""Compare a Printify order's line-item totals against its source Shopify order.

Matching rule: Printify's Shopify integration populates `metadata.shop_order_id` with
the Shopify order's numeric id. If total quantity on the Printify side is less than on
the Shopify side, the missing items are unlinked products that Printify's integration
silently dropped — the order must not be sent until they're linked manually.

Second rule (the double-ship guard): a Shopify line whose `fulfillment_service` is one
we ship ourselves must never be produced by Printify. Printify can still attach one of
its products to such a line (a link to the wrong listing, a shared SKU, or a match it
has stored), and when it does the totals above agree, so the first rule passes it. If
Printify holds more units than the Shopify lines it is meant to make, the surplus is
self-fulfilled stock about to be made twice — block the order.
"""
from dataclasses import dataclass, field
from typing import Callable

# Shopify fulfilment-service handles for stock we ship ourselves. A line carrying one
# of these belongs to our own warehouse; Printify must not produce it.
SELF_FULFILLED_SERVICES = frozenset({"merchpanda-warehouse"})

# Bump when app.py starts relying on something new here. app.py reloads this module
# if the copy in memory is older (Streamlit Cloud can keep a pre-deploy copy loaded).
VERSION = 2


@dataclass
class ReconcileResult:
    printify_order_id: str
    shop_order_id: str | None
    shop_order_label: str
    shopify_found: bool
    shopify_total_qty: int
    printify_total_qty: int
    unlinked_qty: int
    is_safe_to_send: bool
    shopify_items: list[dict] = field(default_factory=list)
    printify_items: list[dict] = field(default_factory=list)
    error: str | None = None
    # Units on the Shopify order that we ship ourselves, and how many of them Printify
    # is also holding. double_ship_qty > 0 always means is_safe_to_send is False.
    self_fulfilled_qty: int = 0
    double_ship_qty: int = 0
    # What Printify will charge to produce this order, in US cents: its own
    # total_price + total_shipping + total_tax from the on-hold order.
    printify_cost_cents: int = 0


def _live_qty(line_item: dict) -> int:
    """Quantity still on the Shopify order. An order edit (size swap, removed line) keeps the
    old line with `current_quantity` 0; counting `quantity` would read the order as having
    unlinked items and hold it forever."""
    if line_item.get("current_quantity") is not None:
        return int(line_item["current_quantity"])
    return int(line_item.get("quantity", 0))


def reconcile(
    printify_order: dict,
    get_shopify_order: Callable[[str], dict | None],
) -> ReconcileResult:
    """Reconcile one Printify order against Shopify.

    `get_shopify_order` is a callable taking a Shopify order id (string) and returning
    the order dict or None if not found. Pass either `ShopifyClient.get_order` for
    on-demand single fetches, or a closure over a prefetched dict for bulk scenarios.
    """
    meta = printify_order.get("metadata") or {}
    shop_order_id = meta.get("shop_order_id")
    shop_order_label = meta.get("shop_order_label", "")
    printify_items = printify_order.get("line_items") or []
    printify_total = sum(int(li.get("quantity", 0)) for li in printify_items)
    printify_order_id = str(printify_order.get("id", ""))

    if not shop_order_id:
        return ReconcileResult(
            printify_order_id=printify_order_id,
            shop_order_id=None,
            shop_order_label=shop_order_label,
            shopify_found=False,
            shopify_total_qty=0,
            printify_total_qty=printify_total,
            unlinked_qty=0,
            is_safe_to_send=False,
            printify_items=printify_items,
            error="No shop_order_id in Printify metadata",
        )

    shopify_order = get_shopify_order(str(shop_order_id))
    if shopify_order is None:
        return ReconcileResult(
            printify_order_id=printify_order_id,
            shop_order_id=shop_order_id,
            shop_order_label=shop_order_label,
            shopify_found=False,
            shopify_total_qty=0,
            printify_total_qty=printify_total,
            unlinked_qty=0,
            is_safe_to_send=False,
            printify_items=printify_items,
            error=f"Shopify order {shop_order_id} not found",
        )

    shopify_items = shopify_order.get("line_items") or []
    shopify_total = sum(_live_qty(li) for li in shopify_items)
    diff = shopify_total - printify_total
    self_fulfilled = sum(
        _live_qty(li)
        for li in shopify_items
        if li.get("fulfillment_service") in SELF_FULFILLED_SERVICES
    )
    double_ship = max(0, printify_total - (shopify_total - self_fulfilled))

    return ReconcileResult(
        printify_order_id=printify_order_id,
        shop_order_id=shop_order_id,
        shop_order_label=shop_order_label,
        shopify_found=True,
        shopify_total_qty=shopify_total,
        printify_total_qty=printify_total,
        unlinked_qty=max(0, diff),
        is_safe_to_send=(diff == 0 and double_ship == 0),
        shopify_items=shopify_items,
        printify_items=printify_items,
        self_fulfilled_qty=self_fulfilled,
        double_ship_qty=double_ship,
        printify_cost_cents=sum(
            int(printify_order.get(k) or 0)
            for k in ("total_price", "total_shipping", "total_tax")
        ),
    )
