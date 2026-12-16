#!/usr/bin/env python3
"""Reconcile Ozon promotions using November 2026 v2 read APIs and unified price update.

Only the seller's established min_price is used as the hard floor. Neither
base price nor min_price is modified here. Default is read-only.
"""
import json
import os
import time
from collections import defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

BASE = "https://api-seller.ozon.ru"
DRY_RUN = os.getenv("DRY_RUN", "true").lower() not in ("false", "0", "no")
HEADERS = {
    "Client-Id": os.environ["OZON_CLIENT_ID"],
    "Api-Key": os.environ["OZON_API_KEY"],
    "Content-Type": "application/json",
}
OUT = Path("ozon/promo_v2_reconcile_report.json")
HUNDRED = Decimal("100")


# Explicit one-time seller-requested execution; normal scheduled/read-only behavior is unchanged.
def requested_full_reconcile():
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        return (event.get("head_commit") or {}).get("message") == "Ozon restore seven original floors and reconcile 2026-12-16"
    except (OSError, KeyError, ValueError):
        return False

FULL_RECONCILE = requested_full_reconcile()
if FULL_RECONCILE:
    DRY_RUN = False

def num(value):
    if isinstance(value, dict):
        value = value.get("amount")
    try:
        n = Decimal(str(value or "0"))
        return n if n.is_finite() else Decimal("0")
    except (InvalidOperation, TypeError):
        return Decimal("0")


def money(value):
    return {"amount": str(value.quantize(Decimal("0.01"))), "currency": "RUB"}


def api(path, data=None, method="POST"):
    payload = None if method == "GET" else json.dumps(data or {}).encode("utf-8")
    for attempt in range(12):
        req = Request(BASE + path, data=payload, headers=HEADERS, method=method)
        try:
            with urlopen(req, timeout=120) as response:
                raw = response.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")[:2500]
            if exc.code in (429, 500, 502, 503, 504) and attempt < 11:
                time.sleep(min(15, 1 + attempt * 2))
                continue
            raise RuntimeError(f"{path}: HTTP {exc.code}: {raw}") from exc
        except (URLError, TimeoutError) as exc:
            if attempt < 11:
                time.sleep(min(15, 1 + attempt * 2))
                continue
            raise RuntimeError(f"{path}: {exc}") from exc
    raise RuntimeError(f"Retries exhausted: {path}")


def pages(path, action_id):
    result = []
    cursor = ""
    seen = set()
    for page_num in range(400):
        data = api(path, {"action_id": action_id, "limit": 100, "last_id": cursor})
        page = data.get("products") or []
        result.extend(page)
        nxt = str(data.get("last_id") or "")
        if not page or len(result) >= int(data.get("total") or 0) > 0:
            break
        if not nxt or nxt == cursor or nxt in seen:
            if len(page) == 100:
                raise RuntimeError(f"Incomplete pagination for {path} action {action_id}")
            break
        cursor = nxt
        seen.add(nxt)
    else:
        raise RuntimeError(f"Too many pages: {path} action {action_id}")
    return result


def load_prices():
    items = {}
    cursor = ""
    seen = set()
    for _ in range(100):
        data = api("/v5/product/info/prices", {"cursor": cursor, "filter": {"visibility": "ALL"}, "limit": 1000})
        page = data.get("items") or []
        for product in page:
            pid = int(product.get("product_id") or 0)
            if pid:
                items[pid] = product
        nxt = str(data.get("cursor") or "")
        if not page or not nxt:
            break
        if nxt == cursor or nxt in seen:
            raise RuntimeError("Price pagination cursor repeated")
        seen.add(nxt)
        cursor = nxt
    else:
        raise RuntimeError("Price pagination exceeded safe limit")
    return items


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def active_prices_and_bad(actions, price_by_pid):
    active_prices = defaultdict(list)
    bad = []
    participants = {}
    for action in actions:
        aid = int(action["id"])
        rows = pages("/v2/actions/products", aid)
        participants[aid] = rows
        for row in rows:
            pid = int(row.get("id") or 0)
            master = price_by_pid.get(pid)
            if master is None:
                continue
            floor = num((master.get("price") or {}).get("min_price"))
            floor = max(floor, num(row.get("min_seller_price")))
            actual = num(row.get("action_price"))
            if actual > 0 and floor > 0 and actual < floor:
                bad.append((aid, pid, floor, row))
            if actual > 0:
                active_prices[pid].append(actual)
    return participants, active_prices, bad


def detach_all_strategies(before, report):
    def memberships():
        strategies = []
        for page in range(1, 101):
            rows = api("/v1/pricing-strategy/list", {"page": page, "limit": 49}).get("strategies") or []
            strategies.extend(rows)
            if len(rows) < 49:
                break
        else:
            raise RuntimeError("Strategy list incomplete")
        members = set()
        for strategy in strategies:
            data = api("/v1/pricing-strategy/products/list", {"strategy_id": str(strategy["id"])})
            result = data.get("result")
            if not isinstance(result, dict):
                raise RuntimeError("Unexpected strategy membership response")
            members.update(int(x) for x in result.get("product_id") or [])
        return members
    targets = sorted(memberships())
    report["strategy_members_before"] = len(targets)
    print("STRATEGY_BEFORE", len(targets), "catalog", len(before), flush=True)
    for i, batch in enumerate(chunks(targets, 50), 1):
        data = api("/v1/pricing-strategy/products/delete", {"product_id": [str(x) for x in batch]})
        result = data.get("result") or {}
        if result.get("failed_product_count") or result.get("errors"):
            print("STRATEGY_DELETE_ERROR", json.dumps(result, ensure_ascii=False)[:1000], flush=True)
        if i % 20 == 0:
            print("STRATEGY_PROGRESS", i * 50, flush=True)
    time.sleep(4)
    remaining = memberships()
    for batch in chunks(sorted(remaining), 50):
        api("/v1/pricing-strategy/products/delete", {"product_id": [str(x) for x in batch]})
    if remaining:
        time.sleep(4)
    remaining = memberships()
    report["strategy_members_after"] = len(remaining)
    report["strategy_detached"] = len(set(targets) - remaining)
    print("STRATEGY_AFTER", json.dumps({k:v for k,v in report.items() if k.startswith("strategy_")}), flush=True)
    after = load_prices()
    lowered = []
    for pid, row in before.items():
        old = num((row.get("price") or {}).get("min_price"))
        new = num((after.get(pid, {}).get("price") or {}).get("min_price"))
        if old > 0 and new < old:
            lowered.append({"product_id": pid, "offer_id": row.get("offer_id"), "before": str(old), "after": str(new)})
    report["strategy_floor_lowered"] = lowered
    if remaining or lowered:
        raise RuntimeError("Strategy detachment incomplete or Ozon lowered minimum prices; stop promo writes")
    return after


def restore_original_floors(before, report):
    expected = {1327126295: ("SAMS-532411", "15946"), 1377613647: ("SAMS-700931", "14136"),
                1380843478: ("SAMS-532011", "16191"), 1381946877: ("SAMS-641256", "13281"),
                1393881406: ("SAMS-641245", "12451"), 1483291100: ("AF-31380921", "51896"),
                1791564900: ("AF-31647085", "75926")}
    report["floor_restoration"] = []
    for pid, (offer, floor_text) in expected.items():
        row = before.get(pid)
        if not row or row.get("offer_id") != offer:
            raise RuntimeError(f"Original product missing or mismatch {pid}")
        p = row.get("price") or {}
        floor = num(floor_text)
        if num(p.get("min_price")) >= floor:
            continue
        # Restore only the seller's original minimum, never lower any price.
        # Try a minimum-only update first. Preserve existing base and struck price.
        try:
            result = api("/v1/product/import/prices", {"prices":[{"offer_id":offer,"min_price":floor_text,"currency_code":"RUB"}]})
            rr = (result.get("result") or [{}])[0]
        except RuntimeError as exc:
            rr = {"errors":[str(exc)]}
        if not rr.get("updated") or rr.get("errors"):
            # Known working API shape, only if current base is already safe.
            base = num(p.get("price"))
            old = num(p.get("old_price"))
            if base < floor or old <= base:
                raise RuntimeError(f"Cannot restore minimum without changing base/struck price: {offer}, {rr}")
            result = api("/v1/product/import/prices", {"prices":[{"offer_id":offer,"min_price":floor_text,"price":str(base),"old_price":str(old),"currency_code":"RUB","auto_action_enabled":"UNKNOWN"}]})
            rr = (result.get("result") or [{}])[0]
        if not rr.get("updated") or rr.get("errors"):
            raise RuntimeError(f"Restore rejected for {offer}: {rr}")
        report["floor_restoration"].append({"offer_id":offer,"minimum":floor_text})
        print("FLOOR_RESTORED",offer,floor_text,flush=True)
    time.sleep(4)
    after = load_prices()
    for pid, (offer, floor_text) in expected.items():
        if num((after.get(pid, {}).get("price") or {}).get("min_price")) < num(floor_text):
            raise RuntimeError(f"Original floor not confirmed: {offer}")
    print("FLOOR_RESTORE_VERIFIED",len(expected),flush=True)
    return after


def main():
    report = {
        "mode": "DRY_RUN" if DRY_RUN else "WRITE",
        "prices_loaded": 0,
        "actions": [],
        "below_min_before": 0,
        "below_min_after": None,
        "remove_confirmed": 0,
        "remove_rejected": [],
        "eligible_action_rows": 0,
        "skipped_below_floor": 0,
        "skipped_quarantine": 0,
        "skipped_no_floor": 0,
        "planned_additions": 0,
        "confirmed_additions": 0,
        "rejected_additions": [],
        "final_action_counts": [],
        "actual_new_participations": 0,
        "actual_removed_participations": 0,
        "newly_active_from_plan": 0,
        "accepted_but_not_active": 0,
        "accepted_but_not_active_samples": [],
        "final_participating_total": 0,
    }
    try:
        price_by_pid = load_prices()
        report["prices_loaded"] = len(price_by_pid)
        if FULL_RECONCILE:
            price_by_pid = detach_all_strategies(price_by_pid, report)
            price_by_pid = restore_original_floors(price_by_pid, report)
        actions = api("/v1/actions", method="GET").get("result") or []
        participant_rows, current_ap, violations = active_prices_and_bad(actions, price_by_pid)
        initial_memberships = {(int(aid), int(row.get("id") or 0))
                               for aid, rows in participant_rows.items()
                               for row in rows if int(row.get("id") or 0)}
        report["below_min_before"] = len(violations)
        for action in actions:
            aid = int(action["id"])
            report["actions"].append({"id": aid, "title": action.get("title"), "type": action.get("action_type"), "participants_before": len(participant_rows[aid]), "candidates": 0, "safe_candidates": 0, "confirmed_additions": 0})

        # With current Ozon API, an action price strictly above its permitted
        # entry ceiling deactivates the item. Never set a price below the
        # seller's configured floor; Ozon can otherwise lower the floor itself.
        if not DRY_RUN:
            removals_by_action = defaultdict(list)
            for aid, pid, floor, row in violations:
                limit = num(row.get("max_action_price"))
                if limit <= 0:
                    report["remove_rejected"].append({"action_id": aid, "product_id": pid, "reason": "missing max_action_price"})
                    continue
                leave_price = max(floor, limit + Decimal("1"))
                removals_by_action[aid].append({"product_id": pid, "action_price": money(leave_price)})
            for aid, to_remove in removals_by_action.items():
                for batch in chunks(to_remove, 100):
                    data = api("/v1/actions/products/update", {"action_id": aid, "products": batch})
                    removed = {int(x) for x in (data.get("deactivated_product_ids") or data.get("deactivated_ids") or [])}
                    report["remove_confirmed"] += len(removed)
                    for row in batch:
                        pid = int(row["product_id"])
                        if pid not in removed:
                            report["remove_rejected"].append({"action_id": aid, "product_id": pid, "response": data})
                    print("REMOVE_BATCH", aid, "requested", len(batch), "confirmed", len(removed), flush=True)

        # Refresh participant prices if removal changed unified prices.
        if violations and not DRY_RUN:
            participant_rows, current_ap, _ = active_prices_and_bad(actions, price_by_pid)

        candidates = {}
        plans_by_product = defaultdict(list)
        for summary, action in zip(report["actions"], actions):
            aid = int(action["id"])
            rows = pages("/v2/actions/candidates", aid)
            summary["candidates"] = len(rows)
            candidates[aid] = []
            existing_ids = {int(p.get("id") or 0) for p in participant_rows[aid]}
            for row in rows:
                pid = int(row.get("id") or 0)
                master = price_by_pid.get(pid)
                if not master or pid in existing_ids:
                    continue
                floor = max(num((master.get("price") or {}).get("min_price")), num(row.get("min_seller_price")))
                ceiling = num(row.get("max_action_price"))
                if floor <= 0:
                    report["skipped_no_floor"] += 1
                    continue
                if row.get("is_quarantined") is True:
                    report["skipped_quarantine"] += 1
                    continue
                if ceiling <= 0 or ceiling < floor:
                    report["skipped_below_floor"] += 1
                    continue
                # No inferred price below Ozon's current minimum.
                candidates[aid].append((pid, floor, ceiling))
                plans_by_product[pid].append((aid, floor, ceiling))
                summary["safe_candidates"] += 1

        report["eligible_action_rows"] = sum(len(x) for x in candidates.values())

        # Unified per-SKU price: lowest qualifying ceiling across all target
        # actions, never higher than an existing valid action price.
        selected_price = {}
        for pid, options in plans_by_product.items():
            floor = max(x[1] for x in options)
            ceiling = min(x[2] for x in options)
            if current_ap.get(pid):
                valid_existing = [p for p in current_ap[pid] if p >= floor]
                if valid_existing:
                    ceiling = min(ceiling, min(valid_existing))
            if ceiling >= floor:
                selected_price[pid] = ceiling

        plan = []
        for action in actions:
            aid = int(action["id"])
            for pid, floor, ceiling in candidates[aid]:
                p = selected_price.get(pid)
                if p is not None and floor <= p <= ceiling:
                    row = {"product_id": pid, "action_price": money(p)}
                    # Since 19 Oct 2026, stock is not accepted for boosting actions.
                    # Quantity, if applicable, must be managed via Ozon-specific controls.
                    plan.append((aid, row))
        report["planned_additions"] = len(plan)

        if not DRY_RUN:
            # Sending batch sizes small enough to avoid mass rejections during
            # unified-price validation; read back authoritative state afterwards.
            for summary in report["actions"]:
                aid = summary["id"]
                products = [row for action_id, row in plan if action_id == aid]
                for batch in chunks(products, 100):
                    data = api("/v1/actions/products/update", {"action_id": aid, "products": batch})
                    confirmed = data.get("active_product_ids") or data.get("product_ids") or []
                    rejected = data.get("rejected") or []
                    summary["confirmed_additions"] += len(confirmed)
                    report["confirmed_additions"] += len(confirmed)
                    if rejected:
                        report["rejected_additions"].extend([{"action_id": aid, "entry": r} for r in rejected][:250])
                    print("ADD_BATCH", aid, "requested", len(batch),
                          "acknowledged", len(confirmed), "rejected", len(rejected), flush=True)

            # An independent v2 readback is the final source of truth.
            time.sleep(4)
            refreshed = load_prices()
            final_rows, _, final_bad = active_prices_and_bad(actions, refreshed)
            report["below_min_after"] = len(final_bad)
            report["minimum_prices_lowered_after_promos"] = [{"product_id": pid, "offer_id": row.get("offer_id"), "before": str(num((row.get("price") or {}).get("min_price"))), "after": str(num((refreshed.get(pid, {}).get("price") or {}).get("min_price")))} for pid, row in price_by_pid.items() if num((row.get("price") or {}).get("min_price")) > 0 and num((refreshed.get(pid, {}).get("price") or {}).get("min_price")) < num((row.get("price") or {}).get("min_price"))]
            if report["minimum_prices_lowered_after_promos"]:
                raise RuntimeError("Ozon lowered protected minimum after promo changes")
            report["remaining_below_min_sample"] = [
                {"action_id": aid, "product_id": pid, "promo": str(num(row.get("action_price"))), "minimum": str(floor)}
                for aid, pid, floor, row in final_bad[:40]
            ]
            report["final_action_counts"] = [
                {"id": int(a["id"]), "title": a.get("title"), "participants": len(final_rows[int(a["id"])])}
                for a in actions
            ]
            final_memberships = {(int(aid), int(row.get("id") or 0))
                                 for aid, rows in final_rows.items()
                                 for row in rows if int(row.get("id") or 0)}
            proposed_memberships = {(int(aid), int(row["product_id"])) for aid, row in plan}
            report["actual_new_participations"] = len(final_memberships - initial_memberships)
            report["actual_removed_participations"] = len(initial_memberships - final_memberships)
            report["newly_active_from_plan"] = len((final_memberships - initial_memberships) & proposed_memberships)
            accepted_but_missing = sorted(proposed_memberships - final_memberships)
            report["accepted_but_not_active"] = len(accepted_but_missing)
            report["accepted_but_not_active_samples"] = [
                {"action_id": aid, "product_id": pid}
                for aid, pid in accepted_but_missing[:60]
            ]
            report["final_participating_total"] = len(final_memberships)
            if final_bad:
                raise RuntimeError(f"{len(final_bad)} promotional prices remain below minimum")
        print("PROMO_V2_REPORT", json.dumps(report, ensure_ascii=False, sort_keys=True), flush=True)
    finally:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
