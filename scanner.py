import os
import re
import time
import json
import math
import statistics
import urllib.parse
import pandas as pd
from curl_cffi import requests as cffi_requests
from bs4 import BeautifulSoup
from concurrent.futures import ThreadPoolExecutor
from google import genai
from google.genai import types
from PIL import Image, ImageDraw
from io import BytesIO

MIN_NET_PROFIT = 20.00       # Shows lots with £20+ net profit (change to 30.00 anytime)
EBAY_FEE_RATE = 0.13         # ~13% eBay UK final value + payment fee
LOCAL_POSTCODE_PREFIXES = ("CH", "LL", "WA", "CW", "SY", "L", "M", "ST", "SK")
LOCAL_AUCTIONEERS = ("morgan evans", "north wales", "warrington", "whittaker", "south cheshire", "tower")
DEFAULT_POSTAGE_COST = 25.0

client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))
ebay_price_cache = {}

def load_target_urls():
    if os.path.exists("auctions.txt"):
        with open("auctions.txt", "r") as f:
            return [line.strip() for line in f if line.strip() and not line.startswith("#")]
    return []

def get_ebay_uk_sold_price(search_query):
    clean_query = search_query.strip().lower()
    if clean_query in ebay_price_cache:
        return ebay_price_cache[clean_query]
    try:
        encoded = urllib.parse.quote_plus(search_query)
        url = "https://ebay.co.uk" + "/sch/i.html?_nkw=" + encoded + "&LH_Sold=1&LH_Complete=1&_sop=13"
        resp = cffi_requests.get(url, impersonate="chrome124", timeout=12)
        soup = BeautifulSoup(resp.text, "html.parser")
        prices = []
        for span in soup.select(".s-item__price"):
            txt = span.get_text(strip=True)
            if "to" in txt.lower():
                continue
            match = re.search(r'£(\d+(?:,\d{3})*(?:\.\d{2})?)', txt)
            if match:
                val = float(match.group(1).replace(",", ""))
                if 2.0 <= val <= 1500.0:
                    prices.append(val)
            if len(prices) >= 8:
                break
        if len(prices) >= 2:
            median_price = round(statistics.median(prices), 2)
            ebay_price_cache[clean_query] = median_price
            return median_price
    except Exception:
        pass
    ebay_price_cache[clean_query] = None
    return None

def scrape_catalogue(base_url):
    lots = []
    seen_lots = set()
    domain = "https://easyliveauction.com"
    
    # Request 120 lots per page if supported, and harvest all pagination links
    sep = "&" if "?" in base_url else "?"
    start_url = f"{base_url.rstrip('/')}/{sep}PerPage=120"
    resp = cffi_requests.get(start_url, impersonate="chrome124", timeout=25)
    soup = BeautifulSoup(resp.text, "html.parser")
    
    title_tag = soup.find(["h4", "h1"])
    auction_name = title_tag.get_text(strip=True) if title_tag else "Morgan Evans & Co"
    text = soup.get_text(" ", strip=True)
    
    fee_matches = re.findall(r'(\d{2}(?:\.\d+)?)\s*%\s*inc\s*VAT', text, re.IGNORECASE)
    buyers_premium = float(min(fee_matches)) / 100.0 if fee_matches else 0.24
    
    postcode_match = re.search(r'\b([A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})\b', text)
    postcode = postcode_match.group(1) if postcode_match else "UNKNOWN"
    is_local = postcode.startswith(LOCAL_POSTCODE_PREFIXES) or any(k in (auction_name + " " + text).lower() for k in LOCAL_AUCTIONEERS)
    postage_cost = 0.0 if is_local else DEFAULT_POSTAGE_COST
    
    print(f"Auction: {auction_name} | Postcode: {postcode} | Local Collect: {is_local} | Postage: £{postage_cost}")
    
    # Collect all pagination URLs present on Page 1
    page_urls = [start_url]
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if ("page=" in href or "/page-" in href) and a.get_text(strip=True).isdigit():
            full_p = domain + href if href.startswith("/") else href
            if full_p not in page_urls:
                page_urls.append(full_p)
                
    print(f"Found {len(page_urls)} catalogue page link(s) to scan.")
    
    for idx, p_url in enumerate(page_urls, start=1):
        if idx > 1:
            resp = cffi_requests.get(p_url, impersonate="chrome124", timeout=25)
            soup = BeautifulSoup(resp.text, "html.parser")
            
        new_count = 0
        for img in soup.find_all("img"):
            src = img.get("src", "") or img.get("data-src", "")
            alt = img.get("alt", "").strip()
            if "images_lots" in src or re.match(r"^Lot\s+\d+", alt, re.IGNORECASE):
                lot_num = alt if alt else f"Lot_{len(lots)+1}"
                if lot_num in seen_lots:
                    continue
                seen_lots.add(lot_num)
                new_count += 1
                if src.startswith("//"):
                    src = "https:" + src
                elif src.startswith("/"):
                    src = domain + src
                parent = img.find_parent("a", href=True) or (img.find_parent("div").find("a", href=True) if img.find_parent("div") else None)
                lot_url = domain + parent["href"] if parent and parent["href"].startswith("/") else p_url
                lots.append({
                    "auction_name": auction_name[:50],
                    "lot_number": lot_num,
                    "image_url": src,
                    "lot_url": lot_url,
                    "buyers_premium": buyers_premium,
                    "postage_cost": postage_cost
                })
        print(f"Page {idx}: grabbed {new_count} lots (Total: {len(lots)})")
        time.sleep(0.4)
    return lots

def download_thumb(lot):
    try:
        resp = cffi_requests.get(lot["image_url"], impersonate="chrome124", timeout=10)
        img = Image.open(BytesIO(resp.content)).convert("RGB")
        img.thumbnail((320, 320))
        return lot, img
    except Exception:
        return lot, None

def build_contact_sheet(batch):
    cols, rows = 4, 5
    cell_w, cell_h = 340, 360
    sheet = Image.new("RGB", (cols * cell_w, rows * cell_h), (255, 255, 255))
    draw = ImageDraw.Draw(sheet)
    for idx, (lot, img) in enumerate(batch):
        r, c = idx // cols, idx % cols
        x, y = c * cell_w + 10, r * cell_h + 30
        draw.rectangle([c * cell_w, r * cell_h, (c + 1) * cell_w, r * cell_h + 28], fill=(0, 0, 0))
        draw.text((x, r * cell_h + 8), lot["lot_number"], fill=(255, 255, 0))
        if img:
            sheet.paste(img, (x, y))
    return sheet

def call_gemini_with_retry(sheet_img, prompt):
    """Retries automatically if Google's server is temporarily busy (503)."""
    models_to_try = ["gemini-3.5-flash-lite", "gemini-3.5-flash-lite", "gemini-2.5-flash-lite"]
    for attempt, model_name in enumerate(models_to_try, start=1):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=[sheet_img, prompt],
                config=types.GenerateContentConfig(response_mime_type="application/json")
            )
            return json.loads(response.text)
        except Exception as e:
            print(f"Attempt {attempt} ({model_name}) busy/error: {e}. Retrying in 6s...")
            time.sleep(6)
    return []

def scan_contact_sheet(sheet_img, batch_lots_dict):
    prompt = """
    You are an expert UK eBay reseller scanning a 20-lot auction contact sheet. Each square has a yellow label at the top (e.g., "Lot 12").
    Inspect EVERY square carefully for SMALL, POSTABLE items with strong eBay UK resale value:
    - PRIORITY TARGETS: Mechanical film cameras (Canon, Nikon, Olympus, Pentax, Minolta, Leica), digital cameras, camera lenses, retro consoles & handhelds (PSP, PS1, PS2, PS3, Nintendo DS, Game Boy, Wii, Xbox), video game cases/spines (especially PSP, PS2, Nintendo games buried in mixed boxes), Walkmans/iPods, smart tech, and quality branded small electronics.
    - STRICTLY IGNORE / REJECT: Antiques, pottery, glass, furniture, paintings, heavy CRT TVs, old office printers/scanners, large stereo speakers, and heavy industrial equipment.

    Return a JSON list of ONLY the lots in this grid that contain priority cameras, games, consoles, or postable tech. If none qualify, return [].
    Format strictly as valid JSON:
    [
      {
        "lot_number": "Lot 53",
        "summary": "Four vintage mechanical/film cameras",
        "items": [
          {"name": "4x Vintage film cameras bundle", "ebay_query": "vintage film camera job lot", "ai_est_gbp": 65.0}
        ],
        "confidence": "High"
      }
    ]
    """
    matches = call_gemini_with_retry(sheet_img, prompt)
    winners = []
    for m in matches:
        lot_num = m.get("lot_number", "").strip()
        lot = batch_lots_dict.get(lot_num)
        if not lot:
            continue
        total_ebay_sold = 0.0
        pricing_notes = []
        for item in m.get("items", []):
            live_sold = get_ebay_uk_sold_price(item.get("ebay_query", item.get("name", "")))
            if live_sold:
                total_ebay_sold += live_sold
                pricing_notes.append(f"{item['name']} (£{live_sold:.0f} eBay sold)")
            else:
                fallback = float(item.get("ai_est_gbp", 0))
                total_ebay_sold += fallback
                pricing_notes.append(f"{item['name']} (~£{fallback:.0f} est)")
        net_after_ebay = total_ebay_sold * (1 - EBAY_FEE_RATE)
        max_hammer_bid = (net_after_ebay - lot["postage_cost"] - MIN_NET_PROFIT) / (1 + lot["buyers_premium"])
        if max_hammer_bid >= 5.0:
            winners.append({
                "Auction": lot["auction_name"],
                "Lot": lot_num,
                "Summary": m.get("summary"),
                "eBay UK Comps Breakdown": " | ".join(pricing_notes),
                "Confidence": m.get("confidence"),
                "Total Est. eBay UK Sold (£)": round(total_ebay_sold, 2),
                "Postage/Collection (£)": lot["postage_cost"],
                "MAX HAMMER BID (£)": round(max_hammer_bid, 2),
                "Direct Link": lot["lot_url"]
            })
    return winners

if __name__ == "__main__":
    urls = load_target_urls()
    print(f"Loaded {len(urls)} URL(s) from auctions.txt")
    all_winners = []
    for url in urls:
        lots = scrape_catalogue(url)
        print(f"Total lots collected: {len(lots)}. Downloading thumbnails...")
        with ThreadPoolExecutor(max_workers=15) as executor:
            downloaded = list(executor.map(download_thumb, lots))
        batch_size = 20
        total_sheets = math.ceil(len(downloaded) / batch_size)
        for i in range(0, len(downloaded), batch_size):
            batch = downloaded[i:i + batch_size]
            batch_dict = {lot["lot_number"]: lot for lot, _ in batch}
            sheet_img = build_contact_sheet(batch)
            print(f"Scanning sheet {(i // batch_size) + 1}/{total_sheets}...")
            all_winners.extend(scan_contact_sheet(sheet_img, batch_dict))
            time.sleep(4.5)
            
    df = pd.DataFrame(all_winners)
    if not df.empty:
        df = df.sort_values(by="MAX HAMMER BID (£)", ascending=False)
    df.to_csv("shortlist.csv", index=False)
    print(f"Done! Found {len(all_winners)} profitable lots. Saved to shortlist.csv.")
