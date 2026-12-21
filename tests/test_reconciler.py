"""Reconciler rules. Run: python -m pytest tests  (or python tests/test_reconciler.py)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from printify_send.core.reconciler import reconcile


def _po(*qtys):
    return {
        "id": "p1",
        "metadata": {"shop_order_id": "1", "shop_order_label": "#1"},
        "line_items": [{"quantity": q} for q in qtys],
    }


def _so(*lines):
    return lambda _id: {"line_items": [{"quantity": q, "fulfillment_service": s} for q, s in lines]}


def test_printify_only_order_is_safe():
    r = reconcile(_po(1, 2), _so((1, "printify"), (2, "printify")))
    assert r.is_safe_to_send and r.double_ship_qty == 0


def test_unlinked_item_blocks():
    r = reconcile(_po(1), _so((1, "printify"), (1, "manual")))
    assert not r.is_safe_to_send and r.unlinked_qty == 1 and r.double_ship_qty == 0


def test_self_fulfilled_line_on_printify_blocks_even_when_totals_agree():
    r = reconcile(_po(1), _so((1, "merchpanda-warehouse"),))
    assert not r.is_safe_to_send and r.double_ship_qty == 1 and r.unlinked_qty == 0


def test_mixed_order_with_self_fulfilled_line_also_on_printify_blocks():
    r = reconcile(_po(1, 1), _so((1, "printify"), (1, "merchpanda-warehouse")))
    assert not r.is_safe_to_send and r.double_ship_qty == 1


def test_mixed_order_where_printify_holds_only_its_own_line_is_not_a_double():
    r = reconcile(_po(1), _so((1, "printify"), (1, "merchpanda-warehouse")))
    assert r.double_ship_qty == 0 and r.self_fulfilled_qty == 1


def _so_edited(*lines):
    """Shopify order after an order edit: (quantity, current_quantity, service)."""
    return lambda _id: {"line_items": [
        {"quantity": q, "current_quantity": c, "fulfillment_service": s} for q, c, s in lines]}


def test_lines_removed_by_an_order_edit_do_not_count():
    # Two XL lines swapped for L by an order edit; Printify holds the 3 live tees.
    r = reconcile(_po(2, 1), _so_edited((1, 1, "printify"), (1, 0, "printify"), (1, 0, "printify"),
                                        (1, 1, "printify"), (1, 1, "printify")))
    assert r.is_safe_to_send and r.unlinked_qty == 0 and r.shopify_total_qty == 3


def test_removed_line_still_on_printify_blocks():
    # A line taken off the Shopify order but still on the Printify order would ship extra.
    r = reconcile(_po(1, 1), _so_edited((1, 1, "printify"), (1, 0, "printify")))
    assert not r.is_safe_to_send and r.double_ship_qty == 1


def test_removed_self_fulfilled_line_is_not_counted_as_self_fulfilled():
    r = reconcile(_po(1), _so_edited((1, 1, "printify"), (1, 0, "merchpanda-warehouse")))
    assert r.is_safe_to_send and r.self_fulfilled_qty == 0


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
