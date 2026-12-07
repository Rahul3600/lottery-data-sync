# -*- coding: utf-8 -*-
"""
Midnight & Maintenance Source URL Updater for Dear Lottery Results
==================================================================
Why this exists:
  `lotterysambad.com/fetchtoday.php?filename=MN051226.PDF` ONLY serves
  today's PDF until 12:00 AM IST. Once midnight passes, that endpoint returns
  "File Not Uploaded" and `lotteryoldresultsdown.php?filename=MN051226.PDF`
  takes over permanently as the clean, watermark-free archive link.

What this script does safely:
  1. Fetches existing rows from Google Sheets (`Results 1:00 PM`, `6:00 PM`, `8:00 PM`).
  2. Finds any row whose `Date` is strictly BEFORE today's IST date (`date < today_ist`)
     AND whose `source_url` still points to `fetchtoday.php`.
  3. Verifies via HTTP GET (reading first bytes == `%PDF`) that the corresponding
     `lotteryoldresultsdown.php` URL actually serves a valid PDF (falling back to
     live `lottery.sambad.com` hashed URL only if `lotteryoldresultsdown.php` isn't
     ready yet).
  4. Sends a clean surgical batch update via `action: "update_source_urls"` to GAS.
     If an older GAS deployment replies `"Invalid action."`, falls back cleanly to
     mapped `"insert"` upsert per row so it works even without immediate GAS redeploy!
"""

import argparse
import json
import os
import re
from datetime import datetime, timedelta, timezone
import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

DEFAULT_LOCAL_GAS_URL = (
    "https://script.google.com/macros/s/"
    "AKfycbx29_J_I_71EwcHXJyHjeHO9l7PI8HEMsn58dGwlEpaRSyX_SDN2CD1ZkEHbnvEuj5KSA/exec"
)
DEAR_RESULT_TABS = ["Results 1:00 PM", "Results 6:00 PM", "Results 8:00 PM"]
TAB_SLOT_MAP = {
    "Results 1:00 PM": ("1pm", "MN", "1:00 PM"),
    "Results 6:00 PM": ("6pm", "DN", "6:00 PM"),
    "Results 8:00 PM": ("8pm", "EN", "8:00 PM"),
}
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def is_valid_pdf_url(url, timeout=14):
    """Verify URL actually serves a real PDF (`%PDF`), not 'File Not Uploaded' HTML."""
    for _attempt in range(2):
        try:
            r = requests.get(url, stream=True, timeout=timeout, headers=HEADERS, verify=False)
            if r.status_code != 200:
                r.close()
                return False
            chunk = next(r.iter_content(chunk_size=16), b"")
            r.close()
            return chunk.startswith(b"%PDF")
        except Exception:
            continue
    return False


def fetch_rf_hashes():
    try:
        r = requests.get("https://lottery.sambad.com/", headers=HEADERS, timeout=10, verify=False)
        m = re.search(r"var rfHash\s*=\s*(\{.*?\});", r.text)
        if m:
            return json.loads(m.group(1))
    except Exception as e:
        print(f"Warning: Could not fetch rfHash: {e}")
    return {}


def build_archive_candidate(date_str, tab_name, current_url, rf_hashes=None):
    """Build verified past-date PDF URL (`lotteryoldresultsdown.php` preferred, hashed fallback)."""
    old_url = ""
    if "fetchtoday.php" in current_url:
        old_url = current_url.replace("fetchtoday.php", "lotteryoldresultsdown.php")
    else:
        _, pfx, _ = TAB_SLOT_MAP[tab_name]
        try:
            dt = datetime.strptime(date_str, "%Y-%m-%d")
            old_url = f"https://www.lotterysambad.com/lotteryoldresultsdown.php?filename={pfx}{dt.strftime('%d%m%y')}.PDF"
        except ValueError:
            pass

    if old_url and is_valid_pdf_url(old_url):
        return old_url

    # Optional fallback to lottery.sambad.com hashed archive (last ~7 days)
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        slot, _, _ = TAB_SLOT_MAP[tab_name]
        d_dmy = dt.strftime("%d-%m-%Y")
        if rf_hashes is None:
            rf_hashes = fetch_rf_hashes()
        h = (rf_hashes or {}).get(d_dmy, {}).get(slot)
        if h:
            hashed = f"https://lottery.sambad.com/pdf/lottery-sambad-{slot}-{d_dmy}-{h}.pdf"
            if is_valid_pdf_url(hashed):
                return hashed
    except Exception:
        pass
    return None


def map_row_for_insert_fallback(tab_name, row, new_url):
    """Map lowercased GAS doGet keys back to exact Sheet columns for zero-break fallback upsert."""
    _, _, default_time = TAB_SLOT_MAP[tab_name]
    raw_time = str(row.get("time") or row.get("Time") or default_time).lstrip("'").strip()
    date_val = str(row.get("date") or row.get("Date") or "").strip()[:10]
    mapped = {
        "Date": date_val,
        "Time": f"'{raw_time}",
        "Day": str(row.get("day") or row.get("Day") or ""),
        "Draw No": str(row.get("draw_no") or row.get("Draw No") or "Live"),
        "Lottery Name": str(row.get("lottery_name") or row.get("Lottery Name") or "DEAR"),
        "1st Prize": str(row.get("first_prize") or row.get("1st Prize") or ""),
        "2nd Prize": str(row.get("second_prize") or row.get("2nd Prize") or ""),
        "3rd Prize": str(row.get("third_prize") or row.get("3rd Prize") or ""),
        "4th Prize": str(row.get("fourth_prize") or row.get("4th Prize") or ""),
        "5th Prize": str(row.get("fifth_prize") or row.get("5th Prize") or ""),
        "source_url": new_url,
    }
    return mapped


def migrate_stale_urls(webhook_url, dry_run=False, today_ist_str=None):
    if not webhook_url:
        print("Error: GAS_WEBHOOK_URL is not set.")
        return {"checked": 0, "migrated": 0}

    ist = timezone(timedelta(hours=5, minutes=30))
    if not today_ist_str:
        today_ist_str = datetime.now(ist).strftime("%Y-%m-%d")

    print(f"Checking Google Sheets for past Dear rows (Date < {today_ist_str}) still using fetchtoday.php...")
    resp = requests.get(webhook_url, headers={"User-Agent": "LotteryResult-Migrator/1.0"}, timeout=30)
    resp.raise_for_status()
    dynamic_data = resp.json().get("dynamic_data", {})

    pending_updates = []
    skipped_items = []
    rf_hashes_cache = None

    for tab_name in DEAR_RESULT_TABS:
        rows = dynamic_data.get(tab_name, [])
        for row in rows:
            date_val = str(row.get("date") or row.get("Date") or "").strip()[:10]
            src_url = str(row.get("source_url") or row.get("Source URL") or "").strip()
            if not date_val or len(date_val) != 10:
                continue
            if date_val >= today_ist_str:
                continue
            if "fetchtoday.php" not in src_url:
                continue

            new_url = build_archive_candidate(date_val, tab_name, src_url, rf_hashes=rf_hashes_cache)
            if not new_url and rf_hashes_cache is None:
                rf_hashes_cache = fetch_rf_hashes()
                new_url = build_archive_candidate(date_val, tab_name, src_url, rf_hashes=rf_hashes_cache)
            if not new_url:
                print(f"  [SKIP] {tab_name} {date_val}: archive PDF not ready yet ({src_url}).")
                skipped_items.append({"tab_name": tab_name, "date": date_val, "source_url": src_url})
                continue

            time_val = str(row.get("time") or row.get("Time") or TAB_SLOT_MAP[tab_name][2]).lstrip("'").strip()
            pending_updates.append({
                "tab_name": tab_name,
                "date": date_val,
                "time": time_val,
                "old_url": src_url,
                "source_url": new_url,
                "row": row,
            })

    if not pending_updates:
        print("All past Dear Result URLs are already in archive format. Nothing to update.")
        return {
            "checked": len(DEAR_RESULT_TABS),
            "found": len(skipped_items),
            "migrated": 0,
            "skipped": skipped_items,
            "updates": [],
        }

    print(f"Found {len(pending_updates)} past row(s) with stale fetchtoday.php URL(s):")
    for item in pending_updates:
        print(f"  -> {item['tab_name']} | {item['date']} | {item['old_url']}  ==>  {item['source_url']}")

    preview_updates = [
        {"tab_name": u["tab_name"], "date": u["date"], "old_url": u["old_url"], "source_url": u["source_url"]}
        for u in pending_updates
    ]

    if dry_run:
        print("[DRY-RUN] Skipping GAS write.")
        return {
            "checked": len(DEAR_RESULT_TABS),
            "found": len(pending_updates) + len(skipped_items),
            "migrated": len(pending_updates),
            "dry_run": True,
            "skipped": skipped_items,
            "updates": preview_updates,
        }

    # 1. Preferred path: surgical cell-only batch update via gas_backend.js `update_source_urls`
    batch_payload = {
        "action": "update_source_urls",
        "updates": [
            {
                "tab_name": u["tab_name"],
                "date": u["date"],
                "time": u["time"],
                "source_url": u["source_url"],
            }
            for u in pending_updates
        ],
    }
    post_resp = requests.post(webhook_url, json=batch_payload, headers={"Content-Type": "application/json"}, timeout=30)
    ok_batch = False
    try:
        res_json = post_resp.json()
        if post_resp.status_code == 200 and res_json.get("status") == "success":
            print(f"Batch source_url update succeeded: {res_json}")
            ok_batch = True
    except Exception:
        pass

    if ok_batch:
        return {
            "checked": len(DEAR_RESULT_TABS),
            "found": len(pending_updates) + len(skipped_items),
            "migrated": len(pending_updates),
            "skipped": skipped_items,
            "updates": preview_updates,
        }

    # 2. Backwards-compatible fallback: upsert each row via existing `action: "insert"`
    print("Note: Older GAS deployment detected (update_source_urls unavailable); using compatible row upsert...")
    migrated = 0
    for u in pending_updates:
        row_data = map_row_for_insert_fallback(u["tab_name"], u["row"], u["source_url"])
        fb_resp = requests.post(
            webhook_url,
            json={"action": "insert", "tab_name": u["tab_name"], "data": row_data},
            headers={"Content-Type": "application/json"},
            timeout=25,
        )
        print(f"  Fallback update {u['tab_name']} {u['date']}: {fb_resp.status_code} {fb_resp.text}")
        if fb_resp.status_code == 200:
            migrated += 1
    return {
        "checked": len(DEAR_RESULT_TABS),
        "found": len(pending_updates) + len(skipped_items),
        "migrated": migrated,
        "skipped": skipped_items,
        "updates": preview_updates,
    }


def resolve_webhook_url(cli_url=""):
    """Resolve GAS_WEBHOOK_URL cleanly across GitHub Actions, .env, admin config, or local default."""
    if cli_url and cli_url.strip():
        return cli_url.strip()

    env_url = os.environ.get("GAS_WEBHOOK_URL", "").strip()
    if env_url:
        return env_url

    # On GitHub Actions, strictly require secrets.GAS_WEBHOOK_URL so forks never hit someone else's Sheet
    if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
        return ""

    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    dotenv_path = os.path.join(repo_root, "tools", "local_runner", ".env")
    if os.path.exists(dotenv_path):
        try:
            with open(dotenv_path, "r", encoding="utf-8") as f:
                for line in f:
                    s = line.strip()
                    if s and not s.startswith("#") and "=" in s:
                        k, v = s.split("=", 1)
                        if k.strip() == "GAS_WEBHOOK_URL" and v.strip():
                            return v.strip()
        except Exception:
            pass

    cfg_path = os.path.join(repo_root, "tools", "admin_app", "config.json")
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg_url = str(json.load(f).get("gas_url", "") or "").strip()
                if cfg_url:
                    return cfg_url
        except Exception:
            pass

    return DEFAULT_LOCAL_GAS_URL


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Convert expired fetchtoday.php source_url rows to lotteryoldresultsdown.php"
    )
    parser.add_argument("--apply", action="store_true", help="Write verified updates to Google Sheets")
    parser.add_argument("--dry-run", action="store_true", help="Preview only (default when run locally)")
    parser.add_argument("--url", default="", help="Override GAS Web App URL")
    args = parser.parse_args()

    is_ci = os.environ.get("GITHUB_ACTIONS", "").lower() == "true"
    dry_run = True if args.dry_run else (not args.apply and not is_ci)
    if dry_run and not args.dry_run:
        print("Local safe preview mode (--dry-run). Pass --apply to write changes to Google Sheets.")

    url = resolve_webhook_url(args.url)
    migrate_stale_urls(url, dry_run=dry_run)
