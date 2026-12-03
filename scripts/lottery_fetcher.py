import os
import json
import requests
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
from datetime import datetime

import io
import fitz  # PyMuPDF
import re
from datetime import datetime, timedelta, timezone

# URL of your deployed Google Apps Script Web App
GAS_WEBHOOK_URL = os.environ.get("GAS_WEBHOOK_URL")

def send_to_gas(tab_name, data_dict):
    """
    Sends the data to Google Apps Script.
    The Apps script will automatically create the tab and any missing columns.
    """
    payload = {
        "action": "insert",
        "tab_name": tab_name,
        "data": data_dict
    }
    
    print(f"Sending data to tab: {tab_name}...")
    headers = {"Content-Type": "application/json"}
    
    try:
        response = requests.post(GAS_WEBHOOK_URL, json=payload, headers=headers)
        print(f"Response: {response.status_code} - {response.text}")
    except Exception as e:
        print(f"Error sending data to GAS: {e}")


def fetch_rf_hashes():
    """Fetch dynamic filename hashes from lottery.sambad.com."""
    try:
        r = requests.get('https://lottery.sambad.com/', headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}, timeout=10, verify=False)
        m = re.search(r'var rfHash\s*=\s*(\{.*?\});', r.text)
        if m:
            return json.loads(m.group(1))
    except Exception as e:
        print(f"Warning: Could not fetch rfHash: {e}")
    return {}

def process_lottery_image(url):
    """
    Downloads the PDF and extracts prize data using PyMuPDF's native text extraction.
    This is FAR more accurate than OCR for structured PDFs like lottery results.
    
    The Lottery Sambad PDF structure (verified by analysis) is:
    - Lines 0-99:    5th Prize   (100 x 4-digit numbers, one per line)
    - Lines 100-101: 2nd Prize   (5 x 5-digit numbers per line = 10 total)
    - Lines 102-103: 3rd Prize   (5 x 4-digit numbers per line = 10 total)
    - [TDS notice / seller info lines in between]
    - Lines 110-111: 4th Prize   (5 x 4-digit numbers per line = 10 total)
    - Line ~112:     1st Prize   (format: "XXH NNNNN" e.g., "85H 56406")
    
    Returns a dict with prizes or None if the PDF is not available yet.
    """
    try:
        response = requests.get(url, stream=True, timeout=15, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}, verify=False)
        if response.status_code != 200 or response.content[:4] != b"%PDF":
            print(f"File not available yet (HTTP {response.status_code}): {url}")
            return None
            
        print(f"Extracting prizes from PDF: {url}")
        
        doc = fitz.open(stream=response.content, filetype="pdf")
        page = doc.load_page(0)
        raw_text = page.get_text()
        
        # Split into non-empty lines
        lines = [l.strip() for l in raw_text.split("\n") if l.strip()]
        
        # --- Extract 1st Prize ---
        # Format is always: [digits][LETTER] [5-digit number]
        # e.g. "85H 56406", "82E 01723", "88L 50029", "35K 64588", "80A 92718"
        # The series letter is NEVER just H — it changes every draw!
        first_prize = "N/A"
        first_prize_number = ""
        # Pattern: digits followed by ONE uppercase letter, then a 5-digit number
        fp_pattern = re.compile(r'\b(\d{1,3}[A-Z])\s+(\d{5})\b')
        NOISE_LINES = {"Prize", "Amount", "TDS", "Lottery", "Sold", "DEAR", "SPARK", "WEEKLY", "Seller"}
        for line in lines:
            if any(word in line for word in NOISE_LINES):
                continue
            m = fp_pattern.search(line)
            if m:
                first_prize_number = m.group(2)
                first_prize = f"{m.group(1)} {m.group(2)}"
                break
        # Fallback: standalone 5-digit number near the bottom
        if first_prize == "N/A":
            for line in reversed(lines[-20:]):
                m = re.search(r'^\d{5}$', line)
                if m:
                    first_prize = line
                    first_prize_number = line
                    break
        
        # --- Extract 2nd Prize (5-digit numbers, NOT including the 1st prize number) ---
        five_digit_blocks = []
        for line in lines:
            nums = re.findall(r'\b\d{5}\b', line)
            if nums:
                # Exclude the line that contains the first prize series (e.g. "85H 56406")
                if not fp_pattern.search(line):
                    five_digit_blocks.extend(nums)
        second_prize = ", ".join(five_digit_blocks[:10]) if five_digit_blocks else "N/A"
        
        # --- Extract 4-digit number blocks ---
        # PDF structure: lines 0-99 are the 5th Prize (one 4-digit number per line)
        # After 5-digit blocks appear: 3rd prize rows, then 4th prize rows
        four_digit_single_lines = []  # Lines with exactly ONE 4-digit number (5th prize rows)
        four_digit_group_lines = []   # Lines with MULTIPLE 4-digit numbers (3rd/4th prize rows)
        
        for line in lines:
            # Skip lines with 5-digit numbers (those are 2nd/1st prize)
            if re.search(r'\b\d{5}\b', line):
                continue
            # Skip noisy text lines (TDS notice, dates with slashes, etc.)
            if '/' in line or any(word in line.upper() for word in ['TDS', 'PRIZE', 'AMOUNT', 'DEDUCTED', 'SELLER', 'SOLD', 'SECTION', 'ACT', 'LOTTERY', 'WEEKLY', 'SPARK', 'DEAR', 'SHINE', 'STAR', 'RISE', 'WISH', 'VISION', 'VICTORY', 'W.E.F']):
                continue
            
            nums = re.findall(r'\b\d{4}\b', line)
            if not nums:
                continue
                
            # Exclude year-like numbers that are not prize numbers
            nums = [n for n in nums if n not in ('2025', '2026', '2024', '2023')]
            if not nums:
                continue
            
            if len(nums) == 1:
                four_digit_single_lines.append(nums[0])
            else:
                four_digit_group_lines.extend(nums)
        
        # The 5th prize is the large block of single 4-digit numbers (100 numbers)
        # Take first 100 from the single lines
        fifth_prize_list = four_digit_single_lines[:100]
        fifth_prize = ", ".join(fifth_prize_list) if fifth_prize_list else "N/A"
        
        # The group lines contain: 3rd prize (10 numbers) then 4th prize (10 numbers)
        third_prize = ", ".join(four_digit_group_lines[:10]) if len(four_digit_group_lines) >= 10 else ", ".join(four_digit_group_lines)
        fourth_prize = ", ".join(four_digit_group_lines[10:20]) if len(four_digit_group_lines) >= 20 else "N/A"
        
        # --- Extract Lottery Name ---
        # PDF structure: Lottery name appears as 2 consecutive lines near the bottom
        # e.g. "SHINE TUESDAY" then "WEEKLY LOTTERY" -> "SHINE TUESDAY WEEKLY LOTTERY"
        lottery_name = "DEAR"
        for i, line in enumerate(lines):
            if "WEEKLY LOTTERY" in line:
                name_part = lines[i-1].strip() if i > 0 else ""
                if name_part and not re.search(r'\d', name_part):
                    lottery_name = f"{name_part} {line.strip()}"
                else:
                    lottery_name = line.strip()
                break
        
        # --- Extract Draw No ---
        # PDF structure: Draw No is near the very last line (e.g. "46"), usually before the watermark
        draw_no = "Live"
        for line in reversed(lines):
            last_line = line.strip()
            if re.match(r'^\d{2,3}$', last_line):
                draw_no = last_line
                break
        
        print(f"  1st: {first_prize}")
        print(f"  2nd: {len(five_digit_blocks)} numbers")
        print(f"  3rd: {len(four_digit_group_lines[:10])} numbers")
        print(f"  4th: {len(four_digit_group_lines[10:20])} numbers")
        print(f"  5th: {len(fifth_prize_list)} numbers")
        print(f"  Name: {lottery_name}")
        print(f"  Draw No: {draw_no}")
        
        return {
            "Lottery Name": lottery_name,
            "Draw No": draw_no,
            "1st Prize": first_prize,
            "2nd Prize": second_prize,
            "3rd Prize": third_prize if third_prize else "N/A",
            "4th Prize": fourth_prize,
            "5th Prize": fifth_prize
        }
    except Exception as e:
        print(f"Exception for {url}: {e}")
        import traceback
        traceback.print_exc()
        return None



def set_github_output(name, value):
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        try:
            with open(gh_out, "a", encoding="utf-8") as f:
                f.write(f"{name}={value}\n")
        except Exception as e:
            print(f"Warning: Could not write GITHUB_OUTPUT: {e}")


def fetch_saved_dates_by_tab(webhook_url, tab_names):
    """Checks Google Sheet (fast ?mode=status first, fallback to full JSON) for already-saved dates."""
    result = {t: set() for t in tab_names}
    try:
        sep = "&" if "?" in webhook_url else "?"
        status_url = f"{webhook_url}{sep}mode=status"
        resp = requests.get(status_url, headers={"User-Agent": "LottoZen-Fetcher/2.0"}, timeout=25)
        resp.raise_for_status()
        data = resp.json()

        if data.get("mode") == "status":
            latest_map = data.get("latest", {})
            for t in tab_names:
                val = str(latest_map.get(t, "") or "")[:10]
                if val:
                    result[t] = {val}
            return result

        dd = data.get("dynamic_data", {})
        for t in tab_names:
            rows = dd.get(t, [])
            result[t] = {str(r.get("date") or r.get("Date") or "")[:10] for r in rows if (r.get("date") or r.get("Date"))}
    except Exception as e:
        print(f"Warning: Sheet pre-check skipped ({e}); proceeding with fetch.")
    return result


def main():
    if not GAS_WEBHOOK_URL:
        print("Error: GAS_WEBHOOK_URL environment variable is not set!")
        return
    
    ist = timezone(timedelta(hours=5, minutes=30))
    today_date = datetime.now(ist)
    current_hour = today_date.hour

    event_name = os.environ.get("EVENT_NAME", "workflow_dispatch")
    schedule_cron = os.environ.get("SCHEDULE_CRON", "")
    target_slot = os.environ.get("TARGET_SLOT", "all")
    auto_skip_enabled = (event_name == "schedule" or target_slot not in ("all", ""))

    # If the job was scheduled for today but got delayed in the GitHub Actions queue past midnight,
    # the hour will be early morning (e.g., 0-7 AM). No draws happen then, so it MUST be a delayed run for yesterday!
    if current_hour < 8:
        print(f"Delayed cron detected at {current_hour}:00 IST! Shifting date to yesterday.")
        today_date = today_date - timedelta(days=1)
    
    # Save into Google Sheets as the REAL current date (e.g. 2026)
    date_str_sheets = today_date.strftime("%Y-%m-%d")
    date_str_url = today_date.strftime("%d-%m-%Y")
    day_str = today_date.strftime("%A").upper()

    draws = [
        {"time": "1:00 PM", "name": "DEAR MORNING", "url_part": "1pm", "pfx": "MN", "hour": 13},
        {"time": "6:00 PM", "name": "DEAR DAY",     "url_part": "6pm", "pfx": "DN", "hour": 18},
        {"time": "8:00 PM", "name": "DEAR NIGHT",   "url_part": "8pm", "pfx": "EN", "hour": 20}
    ]

    target_draws = []

    if event_name == "schedule" and schedule_cron:
        if "7" in schedule_cron:
            target_draws = [draws[0]]  # 1 PM
        elif "12" in schedule_cron:
            target_draws = [draws[1]]  # 6 PM
        elif "14" in schedule_cron:
            target_draws = [draws[2]]  # 8 PM

    if not target_draws:
        # Fallback for manual trigger: process ALL draws that should have occurred by now
        valid_draws = [d for d in draws if d["hour"] <= current_hour]
        if not valid_draws:
            print(f"No draws have occurred yet at current hour {current_hour}:00 IST.")
            print("Fallback: Processing ALL draws for YESTERDAY.")
            # Set today to yesterday!
            today_date = today_date - timedelta(days=1)
            date_str_sheets = today_date.strftime("%Y-%m-%d")
            date_str_url = today_date.strftime("%d-%m-%Y")
            day_str = today_date.strftime("%A").upper()
            target_draws = draws
        else:
            target_draws = valid_draws
            print(f"Manual Run: Processing {len(target_draws)} draws...")

    # Pre-check Google Sheet before hitting lottery websites so retry passes skip cleanly if already saved
    remaining_draws = []
    skipped_already_saved = 0
    if auto_skip_enabled and target_draws:
        saved_map = fetch_saved_dates_by_tab(GAS_WEBHOOK_URL, [f"Results {d['time']}" for d in target_draws])
        for d in target_draws:
            tab_name = f"Results {d['time']}"
            if date_str_sheets in saved_map.get(tab_name, set()):
                print(f"Skipping {d['time']} ({date_str_sheets}): Already saved in '{tab_name}'.")
                skipped_already_saved += 1
            else:
                remaining_draws.append(d)
        if skipped_already_saved == len(target_draws):
            print("All targeted Dear results are already saved in Sheet. Skipping web scrape & predictor.")
            set_github_output("skip_predictor", "true")
            return
    else:
        remaining_draws = list(target_draws)

    rf_hashes = fetch_rf_hashes()
    date_str_short = today_date.strftime("%d%m%y")
    for draw in draws:
        if draw not in remaining_draws:
            if draw not in target_draws:
                print(f"Skipping {draw['time']}: Not targeted for this run.")
            continue

        slot = draw["url_part"]
        pfx = draw["pfx"]
        h = rf_hashes.get(date_str_url, {}).get(slot)
        hash_suffix = f"-{h}" if h else ""
        
        # 1. Watermark-Free Clean URL (fetchtoday.php for today, lotteryoldresultsdown.php for past)
        is_today_run = (today_date.date() == datetime.now(ist).date())
        clean_url = (
            f"https://www.lotterysambad.com/fetchtoday.php?filename={pfx}{date_str_short}.PDF"
            if is_today_run else
            f"https://www.lotterysambad.com/lotteryoldresultsdown.php?filename={pfx}{date_str_short}.PDF"
        )
        # 2. Official Sambad portal with dynamic hash (fallback)
        hashed_url = f"https://lottery.sambad.com/pdf/lottery-sambad-{slot}-{date_str_url}{hash_suffix}.pdf"
        # 3. Old results script backup
        backup_url = f"https://www.lotterysambad.com/lotteryoldresultsdown.php?filename={pfx}{date_str_short}.PDF"

        ocr_prizes = process_lottery_image(clean_url)
        used_url = clean_url
        if not ocr_prizes:
            print(f"Clean URL failed for {draw['time']}. Attempting Official Hashed URL: {hashed_url}")
            ocr_prizes = process_lottery_image(hashed_url)
            used_url = hashed_url
        if not ocr_prizes and clean_url != backup_url:
            print(f"Hashed URL failed for {draw['time']}. Attempting Backup URL: {backup_url}")
            ocr_prizes = process_lottery_image(backup_url)
            used_url = backup_url

        if ocr_prizes:
            data = {
                "Date": date_str_sheets,
                # Prepend a single quote to force Google Sheets to treat this as plain text,
                # otherwise it auto-converts "1:00 PM" into 24-hour format (13:00)
                "Time": f"'{draw['time']}",
                "Day": day_str,
                "Draw No": ocr_prizes.get("Draw No", "Live"),
                "Lottery Name": ocr_prizes.get("Lottery Name", draw["name"])
            }
            # Merge the extracted prizes into our payload
            data.update(ocr_prizes)
            # Add Source URL at the end so it appears as the last column in the sheet
            data["source_url"] = used_url
            send_to_gas(f"Results {draw['time']}", data)
        else:
            print(f"Skipping {draw['time']}: Both Primary and Backup PDFs not available yet.")

if __name__ == "__main__":
    main()
