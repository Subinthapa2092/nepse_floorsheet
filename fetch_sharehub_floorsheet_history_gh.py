"""
Same job as fetch_sharehub_floorsheet_history.py (fill the real-intraday-data
gap from ShareHub Nepal's public floorsheet API), but built to run inside a
scheduled GitHub Actions workflow instead of on your own computer:

  - writes straight to Supabase (public.sharehub_floorsheet_raw /
    public.sharehub_floorsheet_days_done) instead of a local SQLite file,
    so progress survives between separate workflow runs
  - stops itself cleanly after a time budget (default 5 hours) well before
    GitHub's own hard timeout, so it never gets killed mid-request
  - safe to run again and again on a schedule: each run picks straight back
    up from the first day that isn't fully saved yet, same resumable idea
    as the local version

Run sql/sharehub_floorsheet_raw.sql in Supabase once before the first run.

Needs: pip install requests supabase
Reads SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY from the environment
(GitHub Actions secrets when run there, or a local .env for testing).
"""

import argparse
import os
import sys
import time
from datetime import date, timedelta

import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

BASE = "https://sharehubnepal.com/live/api/v2/floorsheet"
DEFAULT_START = "2025-12-13"
# Was a fixed date (2026-12-09) left over from the first one-time backfill --
# every scheduled run kept re-checking the same already-finished range and
# never moved forward. "Yesterday" means each run's default end date keeps
# advancing on its own, so this never goes stale again the same way.
DEFAULT_END = (date.today() - timedelta(days=1)).isoformat()
PAGE_SIZE = 100
HEADERS = {
    "User-Agent": "Arthotix-research/1.0 (+https://arthotix.com; gentle sequential fetch, own use)",
    "Accept": "application/json",
}
UPSERT_BATCH = 200


def get_supabase():
    from supabase import create_client
    url = os.environ.get("SUPABASE_URL")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        sys.exit("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must be set")
    return create_client(url, key)


def is_trading_day(d: date) -> bool:
    return d.weekday() != 5  # NEPSE trades Sun-Fri; closed only Saturday


def fetch_page(session, day_str, page):
    r = session.get(BASE, params={"Size": PAGE_SIZE, "currentPage": page, "page": page, "date": day_str},
                     headers=HEADERS, timeout=30)
    if r.status_code in (401, 403, 429):
        raise PermissionError(f"HTTP {r.status_code} on {day_str} page {page}")
    r.raise_for_status()
    return r.json()


def day_already_done(sb, day_str, expect_total):
    res = (sb.table("sharehub_floorsheet_days_done")
           .select("total_items").eq("business_date", day_str).limit(1).execute())
    rows = res.data or []
    return bool(rows) and int(rows[0]["total_items"]) == expect_total


def remote_count(sb, day_str):
    res = (sb.table("sharehub_floorsheet_raw")
           .select("contract_id", count="exact").eq("business_date", day_str).limit(1).execute())
    return res.count or 0


def rows_from_payload(payload, day_str):
    content = ((payload or {}).get("data") or {}).get("content") or []
    out = []
    for r in content:
        out.append({
            "symbol": r.get("symbol"), "name": r.get("name"),
            "buyer_member_id": str(r.get("buyerMemberId")), "buyer_broker_name": r.get("buyerBrokerName"),
            "seller_member_id": str(r.get("sellerMemberId")), "seller_broker_name": r.get("sellerBrokerName"),
            "contract_id": str(r.get("contractId")),
            "quantity": r.get("contractQuantity"), "rate": r.get("contractRate"), "amount": r.get("contractAmount"),
            "business_date": day_str,  # normalized plain YYYY-MM-DD, not the API's own ISO-with-time string
            "trade_time": r.get("tradeTime"),
        })
    return out


def mark_day_done(sb, day_str, total_items):
    sb.table("sharehub_floorsheet_days_done").upsert(
        {"business_date": day_str, "total_items": total_items}, on_conflict="business_date"
    ).execute()


def fetch_day(sb, session, day_str):
    j = fetch_page(session, day_str, 1)
    data = (j or {}).get("data") or {}
    total_items = int(data.get("totalItems") or 0)
    total_pages = int(data.get("totalPages") or (1 if total_items else 0))

    if total_items == 0:
        mark_day_done(sb, day_str, 0)
        print(f"  {day_str}: no trades (holiday or no data), marked done")
        return

    if day_already_done(sb, day_str, total_items):
        print(f"  {day_str}: already complete ({total_items} trades), skipping")
        return

    buf = rows_from_payload(j, day_str)

    def flush():
        if buf:
            sb.table("sharehub_floorsheet_raw").upsert(buf, on_conflict="symbol,business_date,contract_id").execute()
            buf.clear()

    for page in range(2, total_pages + 1):
        time.sleep(0.4)
        j = fetch_page(session, day_str, page)
        buf.extend(rows_from_payload(j, day_str))
        if len(buf) >= UPSERT_BATCH:
            flush()
        if page % 50 == 0:
            print(f"    {day_str}: page {page}/{total_pages}")
    flush()

    have = remote_count(sb, day_str)
    ok = have == total_items
    mark_day_done(sb, day_str, total_items)
    print(f"  {day_str}: saved {have} of {total_items} trades -> {'OK' if ok else 'MISMATCH, will retry next run'}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default=DEFAULT_START)
    ap.add_argument("--end", default=DEFAULT_END)
    ap.add_argument("--budget-hours", type=float, default=5.0,
                     help="stop cleanly after this many hours, so the next scheduled run can continue")
    args = ap.parse_args()

    start = date.fromisoformat(args.start)
    end = date.fromisoformat(args.end)
    if start > end:
        sys.exit("--start must be before --end")

    sb = get_supabase()
    session = requests.Session()
    budget_s = args.budget_hours * 3600
    t0 = time.time()

    d = start
    backed_off_once = False
    while d <= end:
        if time.time() - t0 > budget_s:
            print(f"Time budget of {args.budget_hours}h reached at {d.isoformat()}. "
                  f"Stopping cleanly -- the next scheduled run will continue from here.")
            return
        if is_trading_day(d):
            day_str = d.isoformat()
            try:
                fetch_day(sb, session, day_str)
            except PermissionError as e:
                if backed_off_once:
                    print(f"Got blocked again ({e}). Stopping this run entirely, as planned.")
                    return
                print(f"Got {e}. Backing off for 5 minutes, then will try once more before stopping for good.")
                backed_off_once = True
                time.sleep(300)
                continue
            except requests.RequestException as e:
                print(f"Network error on {day_str}: {e}. Waiting 30s and moving on.")
                time.sleep(30)
            else:
                backed_off_once = False
        time.sleep(0.4)
        d += timedelta(days=1)

    print("Done with the requested range.")


if __name__ == "__main__":
    main()
