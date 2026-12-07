"""Streamlit dashboard for Shopify -> Printify order reconciliation.

    streamlit run app.py
"""
import hmac
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import streamlit as st

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from printify_send.clients.printify import PrintifyClient
from printify_send.clients.shopify import ShopifyClient
import importlib

import printify_send.config as _config

# Same stale-module problem as the reconciler below: Streamlit Cloud can run this file
# against a config module loaded before the pull, which has no hub_settings yet.
if not hasattr(_config, "hub_settings"):
    _config = importlib.reload(_config)

from printify_send.config import EXCLUDED_STORES, all_stores, hub_settings, load_cfg, load_secrets
from printify_send.core import hub_holds

import printify_send.core.reconciler as _reconciler

# Streamlit Cloud pulls new code without always restarting the process, so this file
# can run against a reconciler module loaded before the pull. Reload it when it is
# visibly older than the code here, instead of crashing until someone reboots the app.
if getattr(_reconciler, "VERSION", 0) < 2:
    _reconciler = importlib.reload(_reconciler)

from printify_send.core.reconciler import SELF_FULFILLED_SERVICES, ReconcileResult, reconcile

st.set_page_config(page_title="Order Reconciler", layout="wide")


def check_password() -> None:
    if st.session_state.get("authed"):
        return
    st.title("Order Reconciler")
    expected = st.secrets.get("auth", {}).get("password", "")
    with st.form("login"):
        pw = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Enter")
    if submitted:
        if expected and hmac.compare_digest(pw, expected):
            st.session_state["authed"] = True
            st.rerun()
        st.error("Wrong password")
    st.stop()


check_password()


# Store credentials come from dev/api-credentials/secrets.toml via config.load_cfg.
# st.secrets is passed only as the fallback for Streamlit Community Cloud, where that
# path doesn't exist; it isn't parsed when the central file is reachable. The [auth]
# password in check_password() above is separate and always reads st.secrets.
cfg = load_cfg(fallback=st.secrets)
ALL_STORES = all_stores(cfg)
# The Support Hub's held-orders list: [support_hub] base_url + worker_token.
HUB = hub_settings(load_secrets(fallback=st.secrets))


@st.cache_data(ttl=60, show_spinner=False)
def hub_hold_list() -> hub_holds.HoldList:
    return hub_holds.load(HUB)


def final_check(to_send, store, override):
    base, token = HUB or (None, None)
    return hub_holds.final_check(to_send, store, base, token, override=override)


@st.cache_data(ttl=60, show_spinner=False)
def reconcile_store(store_key: str, days: int) -> tuple[list[ReconcileResult], datetime]:
    sh = ShopifyClient(cfg["shopify"][store_key])
    pr = PrintifyClient(cfg["printify"][store_key])
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)

    # 1. Collect all Printify on-hold orders within the window
    printify_orders: list[dict] = []
    for po in pr.iter_orders(status="on-hold"):
        created_str = po.get("created_at")
        if isinstance(created_str, str):
            created = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
        else:
            created = created_str
        if created and created < cutoff:
            break
        printify_orders.append(po)

    # 2. Bulk-fetch the matching Shopify orders in one (or few) calls
    shop_ids = [
        str((po.get("metadata") or {}).get("shop_order_id"))
        for po in printify_orders
        if (po.get("metadata") or {}).get("shop_order_id")
    ]
    shopify_by_id = sh.get_orders(shop_ids) if shop_ids else {}

    # 3. Reconcile with prefetched lookup
    results = [reconcile(po, shopify_by_id.get) for po in printify_orders]
    return results, datetime.now(timezone.utc)


FALLBACK_USD_TO_GBP = 0.77


@st.cache_data(ttl=12 * 3600, show_spinner=False)
def usd_to_gbp() -> float:
    """Today's USD->GBP rate for the cost figures. Printify charges in dollars.

    Display only, so it must never take the dashboard down: any failure falls back
    to a fixed rate.
    """
    try:
        import httpx

        r = httpx.get(
            "https://api.frankfurter.dev/v1/latest",
            params={"base": "USD", "symbols": "GBP"},
            timeout=3,
            follow_redirects=True,
        )
        rate = float(r.json()["rates"]["GBP"])
        return rate if 0.4 < rate < 1.5 else FALLBACK_USD_TO_GBP
    except Exception:
        return FALLBACK_USD_TO_GBP


def pounds(cents: int) -> str:
    """US cents -> whole pounds, rounded up (it's a 'have at least this much' figure)."""
    return f"£{math.ceil(cents / 100 * usd_to_gbp()):,}"


with st.sidebar:
    st.subheader("Filters")
    days = st.slider("Days to look back", 1, 14, 3)
    # The multiselect's selection persists for the life of the browser session, so a
    # `default` only bites on the first render — a store credentialed afterwards stays
    # unticked and reads as "missing" from the dashboard, with nothing to flag it.
    # Tick any newly discovered store BEFORE the widget is instantiated, which is the
    # only legal point to write a widget's session_state key.
    if "store_pick" not in st.session_state:
        st.session_state.store_pick = ALL_STORES
        st.session_state.stores_seen = set(ALL_STORES)
    else:
        fresh = set(ALL_STORES) - st.session_state.get("stores_seen", set())
        if fresh:
            picked = set(st.session_state.store_pick) | fresh
            st.session_state.store_pick = [s for s in ALL_STORES if s in picked]
            st.session_state.stores_seen = set(ALL_STORES)

    selected_stores = st.multiselect("Stores", ALL_STORES, key="store_pick")

    # A store needs BOTH a [shopify.*] and a [printify.*] section to be reconcilable.
    # With only one it silently vanishes from the list above — the exact way a brand
    # goes unprocessed unnoticed. Say so out loud instead.
    # Name the side that's absent: the fix is to paste that one section, and pasting a
    # section that already exists is a duplicate TOML key that breaks the whole app.
    needs_printify = sorted(set(cfg["shopify"]) - set(cfg["printify"]) - EXCLUDED_STORES)
    needs_shopify = sorted(set(cfg["printify"]) - set(cfg["shopify"]) - EXCLUDED_STORES)
    gaps = []
    if needs_printify:
        gaps.append("add `[printify.<key>]` for: " + ", ".join(needs_printify))
    if needs_shopify:
        gaps.append("add `[shopify.<key>]` for: " + ", ".join(needs_shopify))
    if gaps:
        st.warning("Not reconcilable until credentialed on both APIs — " + "; ".join(gaps))
    st.caption(f"{len(ALL_STORES)} store(s) credentialed")
    st.divider()
    if st.button("Refresh (clear cache)", use_container_width=True):
        reconcile_store.clear()
        hub_hold_list.clear()
        st.rerun()

st.title("Order reconciler")
st.caption("Shopify -> Printify pre-send verification")

holdlist = hub_hold_list()
if not holdlist.ok:
    st.error(
        f"Support Hub can't be reached: {holdlist.error}. Held orders can't be checked. "
        "Every send now needs the extra tick \"Send anyway\"."
    )

totals_slot = st.empty()
grand_orders = 0
grand_items = 0
grand_safe_cents = 0
# store -> its safe orders, collected in the loop below for the send-all control.
safe_by_store: dict[str, list[ReconcileResult]] = {}

# Carry-over from a send-all on the previous run. Reset its checkbox here, before the
# widget is instantiated at the bottom of the script (same rule as the per-store ones).
SEND_ALL_CONFIRM_KEY = "confirm_send_all"
SEND_ALL_OVERRIDE_KEY = "override_send_all"
if "last_send_all" in st.session_state:
    last_all = st.session_state.pop("last_send_all")
    st.session_state[SEND_ALL_CONFIRM_KEY] = False
    st.session_state[SEND_ALL_OVERRIDE_KEY] = False
    if last_all["sent"]:
        st.success(
            f"Sent {last_all['sent']} order(s) to production across "
            f"{last_all['stores']} store(s). Details are under each store below."
        )
    if last_all["failed"]:
        st.error(
            f"{last_all['failed']} order(s) failed to send. See the red lines under each store."
        )
    if last_all.get("held"):
        st.warning(
            f"{last_all['held']} order(s) were not sent: held by the Support Hub at the moment "
            "of sending. See each store below."
        )

if not selected_stores:
    st.info("Pick at least one store in the sidebar.")
    st.stop()


def order_sort_key(r: ReconcileResult) -> tuple:
    try:
        n = int(r.shop_order_label.lstrip("#") or 0)
    except ValueError:
        n = 0
    return (r.is_safe_to_send, -n)


for store in selected_stores:
    st.divider()
    st.subheader(store)

    # Carry-over results from a send that happened on the previous run.
    # Read/reset these BEFORE the checkbox widget is instantiated below, so it's legal
    # to touch session_state for the checkbox key here.
    last_send_key = f"last_send_{store}"
    checkbox_key = f"confirm_send_{store}"
    override_key = f"override_send_{store}"
    if last_send_key in st.session_state:
        last = st.session_state.pop(last_send_key)
        st.session_state[checkbox_key] = False  # uncheck for next click
        st.session_state[override_key] = False
        for label in last.get("successes", []):
            st.success(f"Sent {label} to production")
        for label, err in last.get("failures", []):
            st.error(f"{label} failed - {err}")
        for label in last.get("skipped", []):
            st.warning(f"{label} not sent - held by the Support Hub (or the hub could not be checked)")

    try:
        with st.spinner(f"Loading {store}..."):
            results, loaded_at = reconcile_store(store, days)
    except Exception as e:  # API boundary — any failure should show inline, not crash
        st.error(f"Failed to load {store}: {type(e).__name__}: {e}")
        continue

    grand_orders += len(results)
    grand_items += sum(r.printify_total_qty for r in results)

    st.caption(
        f"Loaded at {loaded_at.strftime('%H:%M:%S UTC')} - window: last {days} days"
    )

    if not results:
        st.success(f"No on-hold orders in the last {days} days.")
        continue

    # Orders the Support Hub holds never count as safe, whatever the reconcile says.
    sendable, held = hub_holds.split(results, store, holdlist)
    held_ids = {id(r) for r in held}
    safe = [r for r in sendable if r.is_safe_to_send]
    unsafe = [r for r in sendable if not r.is_safe_to_send and not r.error]
    errors = [r for r in sendable if r.error]

    safe_cents = sum(r.printify_cost_cents for r in safe)
    grand_safe_cents += safe_cents
    if safe:
        safe_by_store[store] = safe

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("On-hold", len(results))
    m2.metric("Safe to send", len(safe),
              help=f"{len(held)} held by the Support Hub" if held else None)
    m3.metric(
        "Needs attention",
        len(unsafe) + len(errors),
        delta="blocked" if (unsafe or errors) else None,
        delta_color="inverse",
    )
    m4.metric(
        "Cost to send",
        pounds(safe_cents) if safe else "£0",
        help=(
            f"Printify's own price + shipping + tax for the {len(safe)} safe order(s): "
            f"${safe_cents / 100:,.2f}, converted at {usd_to_gbp():.3f} and rounded up."
        ),
    )

    if safe:
        conf_col, btn_col = st.columns([3, 1])
        confirm = conf_col.checkbox(
            f"Confirm: send {len(safe)} OK order(s) for {store} to production",
            key=checkbox_key,
        )
        override = True
        if not holdlist.ok:
            override = conf_col.checkbox(
                "Send anyway: held orders may go out (Support Hub can't be checked)",
                key=override_key,
            )
        if btn_col.button(
            f"Send {len(safe)} to production",
            type="primary",
            disabled=not (confirm and override),
            key=f"send_btn_{store}",
            use_container_width=True,
        ) and confirm and override:
            # Ask the hub again now: a hold placed since the page loaded still counts.
            to_send, skipped = final_check(safe, store, override=not holdlist.ok)
            pr = PrintifyClient(cfg["printify"][store])
            successes: list[str] = []
            failures: list[tuple[str, str]] = []
            progress = st.progress(0.0, text=f"Sending 0/{len(to_send)}...")
            for i, r in enumerate(to_send, start=1):
                try:
                    pr.send_to_production(r.printify_order_id)
                    successes.append(r.shop_order_label)
                except Exception as e:  # API boundary
                    failures.append((r.shop_order_label, f"{type(e).__name__}: {e}"))
                progress.progress(i / len(to_send), text=f"Sending {i}/{len(to_send)}...")
            progress.empty()
            # Stash results for display after the rerun — on the next run we'll pop these
            # from session_state and render them, then the checkbox reset happens legally
            # (before the widget is re-instantiated).
            st.session_state[last_send_key] = {"successes": successes, "failures": failures,
                                               "skipped": [r.shop_order_label for r in skipped]}
            reconcile_store.clear()
            st.rerun()

    for r in sorted(results, key=order_sort_key):
        hold = holdlist.holds.get((store, str(r.shop_order_id))) if id(r) in held_ids else None
        if hold:
            ticket = f" ({hold['ticket_number']})" if hold["ticket_number"] else ""
            with st.expander(
                f":blue[HELD by Support Hub]  {r.shop_order_label}  -  {hold['reason']}{ticket}",
                expanded=False,
            ):
                st.markdown(f"Not sent while the hub holds it. Reason: {hold['reason']}")
                if hold["url"]:
                    st.markdown(f"[Open the ticket{ticket}]({hold['url']})")
            continue
        if r.error:
            header = f":orange[ERROR]  {r.shop_order_label or '(no label)'}  -  {r.error}"
        elif r.is_safe_to_send:
            header = (
                f":green[OK]  {r.shop_order_label}  -  "
                f"{r.shopify_total_qty} item(s) ready"
            )
        elif r.double_ship_qty:
            header = (
                f":red[DOUBLE SHIP]  {r.shop_order_label}  -  "
                f"**{r.double_ship_qty} item(s) we ship ourselves are also on Printify**  -  "
                f"cancel the Printify order, do not send"
            )
        else:
            header = (
                f":red[UNLINKED]  {r.shop_order_label}  -  "
                f"Shopify {r.shopify_total_qty} / Printify {r.printify_total_qty}  -  "
                f"**{r.unlinked_qty} missing**"
            )

        with st.expander(header, expanded=False):
            if r.error:
                st.warning(r.error)
                continue
            col_s, col_p = st.columns(2)
            with col_s:
                st.markdown(
                    f"**Shopify** - {len(r.shopify_items)} line(s), "
                    f"total qty {r.shopify_total_qty}"
                )
                for li in r.shopify_items:
                    ours = li.get("fulfillment_service") in SELF_FULFILLED_SERVICES
                    st.markdown(
                        f"- {li.get('name', '')}  \n"
                        f"  qty {li.get('quantity')} - SKU `{li.get('sku', '')}`"
                        + ("  \n  :red[shipped by us - must not go to Printify]" if ours else "")
                    )
            with col_p:
                st.markdown(
                    f"**Printify** - {len(r.printify_items)} line(s), "
                    f"total qty {r.printify_total_qty}"
                )
                for li in r.printify_items:
                    meta = li.get("metadata") or {}
                    title = (meta.get("title") or "").strip()
                    variant = meta.get("variant_label", "")
                    st.markdown(
                        f"- {title} - {variant}  \n"
                        f"  qty {li.get('quantity')}"
                    )

with totals_slot.container():
    t1, t2, t3 = st.columns(3)
    t1.metric("On-hold orders (all stores)", grand_orders)
    t2.metric("Items in those orders", grand_items)
    t3.metric("Cost to send all safe orders", pounds(grand_safe_cents))

    # Send-all: every safe order in every store shown below, in one sweep. Uses the
    # same safe lists and the same send call as the per-store buttons, so anything a
    # store's own button would hold back (UNLINKED, DOUBLE SHIP, errors) is held back
    # here too. Results are stashed under each store's own last_send key so they
    # render in the usual place after the rerun.
    total_safe = sum(len(v) for v in safe_by_store.values())
    if total_safe:
        all_conf_col, all_btn_col = st.columns([3, 1])
        confirm_all = all_conf_col.checkbox(
            f"Confirm: send ALL {total_safe} OK order(s) across "
            f"{len(safe_by_store)} store(s) to production "
            f"(about {pounds(grand_safe_cents)})",
            key=SEND_ALL_CONFIRM_KEY,
        )
        override_all = True
        if not holdlist.ok:
            override_all = all_conf_col.checkbox(
                "Send anyway: held orders may go out (Support Hub can't be checked)",
                key=SEND_ALL_OVERRIDE_KEY,
            )
        if all_btn_col.button(
            f"Send all {total_safe} to production",
            type="primary",
            disabled=not (confirm_all and override_all),
            key="send_all_btn",
            use_container_width=True,
        ) and confirm_all and override_all:  # never send on a click that arrives without the ticks
            sent = failed = done = held_n = 0
            progress = st.progress(0.0, text=f"Sending 0/{total_safe}...")
            for s_key, s_safe in safe_by_store.items():
                # Ask the hub again per store, right before its orders go.
                s_send, s_skipped = final_check(s_safe, s_key, override=not holdlist.ok)
                held_n += len(s_skipped)
                done += len(s_skipped)
                pr = PrintifyClient(cfg["printify"][s_key])
                s_ok: list[str] = []
                s_bad: list[tuple[str, str]] = []
                for r in s_send:
                    try:
                        pr.send_to_production(r.printify_order_id)
                        s_ok.append(r.shop_order_label)
                    except Exception as e:  # API boundary
                        s_bad.append((r.shop_order_label, f"{type(e).__name__}: {e}"))
                    done += 1
                    progress.progress(
                        done / total_safe, text=f"Sending {done}/{total_safe} ({s_key})..."
                    )
                sent += len(s_ok)
                failed += len(s_bad)
                st.session_state[f"last_send_{s_key}"] = {
                    "successes": s_ok, "failures": s_bad,
                    "skipped": [r.shop_order_label for r in s_skipped],
                }
            progress.empty()
            st.session_state["last_send_all"] = {
                "sent": sent,
                "failed": failed,
                "held": held_n,
                "stores": len(safe_by_store),
            }
            reconcile_store.clear()
            st.rerun()
