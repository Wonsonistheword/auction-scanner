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

# ==========================================
# YOUR EXACT SETTINGS (0% EBAY FEES, £30 MIN PROFIT)
# ==========================================
MIN_NET_PROFIT = 30.00       # Minimum £30 net profit required
EBAY_FEE_RATE = 0.00         # 0% eBay UK private seller fees
LOCAL_POSTCODE_PREFIXES = ("CH", "LL", "WA", "CW", "SY", "L", "M", "ST", "SK")
LOCAL_AUCTIONEERS = ("morgan evans", "north wales", "warrington", "whittaker", "south cheshire", "tower")
DEFAULT_POSTAGE_COST = 25.0  # Deducted only if outside your local driving corridor

client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))
ebay_price_cache = {}

def load_target_urls():
    if os.path.exists("auctions.txt"):
        with open("auctions.txt", "r") as f:
            return [line.strip() for line in f if line.strip() and not line.startswith("#")]
    return []

def get_ebay_uk_sold_price(search_query):
    """Cross-references live eBay UK Sold/Completed listings for an individual item."""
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
    """Scrapes all pages of the Easy Live Auction catalogue and upgrades image URLs to full HD."""
    lots = []
    seen_lots = set()
    domain = "https://easyliveauction.com"
    
    resp = cffi_requests.get(base_url, impersonate="chrome124", timeout=25)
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
    
    page_nums = [int(a.get_text(strip=True)) for a in soup.find_all("a") if a.get_text(strip=True).isdigit()]
    max_pages = max([p for p in page_nums if p <= 50]) if page_nums else 10
    print(f"Auction: {auction_name} | Postcode: {postcode} | Local Collect: {is_local} | Pages: {max_pages}")
    
    for page_num in range(1, max_pages + 1):
        if page_num == 1:
            page_soup = soup
            current_url = base_url
        else:
            sep = "&" if "?" in base_url else "?"
            current_url = f"{base_url.rstrip('/')}/{sep}page={page_num}"
            resp = cffi_requests.get(current_url, impersonate="chrome124", timeout=25)
            page_soup = BeautifulSoup(resp.text, "html.parser")
            
        new_count = 0
        for img in page_soup.find_all("img"):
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
                # Upgrade _PREVIEW.JPG to full-res .JPG
                full_res_src = re.sub(r'_(PREVIEW|THUMB|LIVE)\.JPG$', '.JPG', src, flags=re.IGNORECASE)
                parent = img.find_parent("a", href=True) or (img.find_parent("div").find("a", href=True) if img.find_parent("div") else None)
                lot_url = domain + parent["href"] if parent and parent["href"].startswith("/") else current_url
                lots.append({
                    "auction_name": auction_name[:50],
                    "lot_number": lot_num,
                    "thumb_url": src,
                    "full_res_url": full_res_src,
                    "lot_url": lot_url,
                    "buyers_premium": buyers_premium,
                    "postage_cost": postage_cost
                })
        print(f"Page {page_num}: grabbed {new_count} lots (Total: {len(lots)})")
        if new_count == 0 and page_num > 1:
            break
        time.sleep(0.3)
    return lots

def download_thumb(lot):
    try:
        resp = cffi_requests.get(lot["thumb_url"], impersonate="chrome124", timeout=10)
        img = Image.open(BytesIO(resp.content)).convert("RGB")
        img.thumbnail((420, 420))
        return lot, img
    except Exception:
        return lot, None

def download_full_res(lot):
    """Fetches full-resolution original image for deep item-by-item analysis."""
    for url in (lot["full_res_url"], lot["thumb_url"]):
        try:
            resp = cffi_requests.get(url, impersonate="chrome124", timeout=12)
            if resp.status_code == 200 and len(resp.content) > 2000:
                return Image.open(BytesIO(resp.content)).convert("RGB")
        except Exception:
            continue
    return None

def build_contact_sheet(batch):
    cols, rows = 3, 3
    cell_w, cell_h = 440, 460
    sheet = Image.new("RGB", (cols * cell_w, rows * cell_h), (255, 255, 255))
    draw = ImageDraw.Draw(sheet)
    for idx, (lot, img) in enumerate(batch):
        r, c = idx // cols, idx % cols
        x, y = c * cell_w + 10, r * cell_h + 35
        draw.rectangle([c * cell_w, r * cell_h, (c + 1) * cell_w, r * cell_h + 30], fill=(0, 0, 0))
        draw.text((x, r * cell_h + 10), lot["lot_number"], fill=(255, 255, 0))
        if img:
            sheet.paste(img, (x, y))
    return sheet

def call_gemini_json(contents_list):
    models = ["gemini-3.5-flash-lite", "gemini-3.5-flash-lite", "gemini-2.5-flash-lite"]
    for attempt, model_name in enumerate(models, start=1):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=contents_list,
                config=types.GenerateContentConfig(response_mime_type="application/json")
            )
            return json.loads(response.text)
        except Exception as e:
            print(f"Attempt {attempt} ({model_name}) busy: {e}. Retrying in 6s...")
            time.sleep(6)
    return None

def triage_sheet_for_ambiguous_and_tech(sheet_img):
    """Stage 1: Flags ALL ambiguous box lots, records/books, cameras, games & tech for full-res zoom."""
    prompt = """
    You are a sharp UK eBay reseller triaging a 9-lot auction grid (each square is labeled "Lot X").
    Your job is to flag EVERY square that could hide resale value—especially AMBIGUOUS MULTI-ITEM LOTS!
    Flag a lot if it shows ANY of the following:
    1. AMBIGUOUS / MIXED BOXES OR CRATES: Cardboard boxes, plastic tubs, bags, or piles containing multiple items (e.g., boxes of vinyl records, books, DVDs/CDs, cables, mixed household tech, collectables, toys, tools, or unsorted job lots).
    2. CAMERAS & OPTICS: Mechanical film cameras, digital cameras, camcorders, lenses, binoculars.
    3. GAMING & ELECTRONICS: Retro/modern consoles, handhelds (PSP, DS, Game Boy), controllers, game cases/spines, Walkmans, iPods, audio gear, boxed gadgets.
    
    ONLY skip obvious single low-value decorative items (e.g., a single ceramic mug, single glass vase, single painting, single wooden chair, or heavy CRT TV/office printer).
    When in doubt, FLAG IT so we can zoom in at full resolution!

    Return strictly a JSON list of lot numbers to zoom in on, e.g. ["Lot 12", "Lot 53", "Lot 121"] (or [] if none).
    """
    res = call_gemini_json([sheet_img, prompt])
    return res if isinstance(res, list) else []

def deep_inspect_single_lot(lot):
    """Stage 2: Downloads full-HD photo, identifies EVERY individual item inside, and checks eBay UK sold prices."""
    hd_img = download_full_res(lot)
    if not hd_img:
        return None
        
    prompt = """
    You are an expert UK eBay reseller doing a deep, forensic inspection of this full-resolution auction photo.
    Use your head and look closely at EVERY SINGLE ITEM visible in this lot (especially inside boxes, crates, or piles—read visible spines, labels, sleeves, brand logos, and model numbers).
    
    Break down the lot item-by-item:
    - Identify every distinct item or identifiable sub-group (e.g., specific vinyl records/artists, specific book titles/sets, specific PS2/PSP/Nintendo games, specific camera models, consoles, or branded gadgets).
    - Do NOT lump everything into one vague guess if you can identify individual pieces.
    - Give a clean, realistic eBay UK search query for each individual item so we can look up live sold prices, plus your conservative UK eBay sold estimate in GBP.
    
    If the lot genuinely contains only worthless junk (e.g., common Reader's Digest books, James Last records, broken unbranded plastic), set "worth_bidding": false.
    Otherwise, respond strictly in valid JSON:
    {
      "worth_bidding": true,
      "lot_type": "Ambiguous Box Lot / Cameras / Gaming / Mixed Tech",
      "summary": "Concise overview of what is inside the lot",
      "items": [
        {"name": "Specific item 1 identified", "ebay_query": "exact eBay UK search terms", "ai_est_gbp": 25.0},
        {"name": "Specific item 2 identified", "ebay_query": "exact eBay UK search terms", "ai_est_gbp": 18.0}
      ],
      "confidence": "High/Medium/Low"
    }
    """
    data = call_gemini_json([hd_img, prompt])
    if not data or not data.get("worth_bidding"):
        return None
        
    total_ebay_sold = 0.0
    pricing_notes = []
    for item in data.get("items", []):
        live_sold = get_ebay_uk_sold_price(item.get("ebay_query", item.get("name", "")))
        if live_sold:
            total_ebay_sold += live_sold
            pricing_notes.append(f"{item['name']} (£{live_sold:.0f} eBay sold)")
        else:
            fallback = float(item.get("ai_est_gbp", 0))
            total_ebay_sold += fallback
            pricing_notes.append(f"{item['name']} (~£{fallback:.0f} est)")
            
    # 0% eBay fees!
    net_after_ebay = total_ebay_sold * (1.0 - EBAY_FEE_RATE)
    max_hammer_bid = (net_after_ebay - lot["postage_cost"] - MIN_NET_PROFIT) / (1.0 + lot["buyers_premium"])
    
    print(f"  [DEEP SCAN] {lot['lot_number']}: {data.get('summary')} -> Est eBay Sold: £{total_ebay_sold:.2f} | Max Bid: £{max_hammer_bid:.2f}")
    
    if max_hammer_bid >= 3.0:
        return {
            "Auction": lot["auction_name"],
            "Lot": lot["lot_number"],
            "Category": data.get("lot_type"),
            "Summary": data.get("summary"),
            "Item-by-Item eBay UK Comps": " | ".join(pricing_notes),
            "Confidence": data.get("confidence"),
            "Total Est. eBay UK Sold (£)": round(total_ebay_sold, 2),
            "Postage/Collection (£)": lot["postage_cost"],
            "MAX HAMMER BID (£)": round(max_hammer_bid, 2),
            "Direct Link": lot["lot_url"]
        }
    return None

if __name__ == "__main__":
    urls = load_target_urls()
    print(f"Loaded {len(urls)} URL(s) from auctions.txt")
    all_winners = []
    
    for url in urls:
        lots = scrape_catalogue(url)
        print(f"Total lots collected: {len(lots)}. Stage 1: Triaging for ambiguous boxes, cameras & tech...")
        with ThreadPoolExecutor(max_workers=15) as executor:
            downloaded = list(executor.map(download_thumb, lots))
            
        batch_size = 9
        total_sheets = math.ceil(len(downloaded) / batch_size)
        lots_to_zoom = []
        lot_lookup = {l["lot_number"]: l for l in lots}
        
        for i in range(0, len(downloaded), batch_size):
            batch = downloaded[i:i + batch_size]
            sheet_img = build_contact_sheet(batch)
            print(f"Triaging grid {(i // batch_size) + 1}/{total_sheets}...")
            flagged = triage_sheet_for_ambiguous_and_tech(sheet_img)
            for lot_num in flagged:
                if lot_num.strip() in lot_lookup:
                    lots_to_zoom.append(lot_lookup[lot_num.strip()])
            time.sleep(4.2)
            
        print(f"Stage 2: Deep full-HD inspection on {len(lots_to_zoom)} ambiguous/tech lots...")
        for idx, lot in enumerate(lots_to_zoom, start=1):
            print(f"Inspecting {idx}/{len(lots_to_zoom)}: {lot['lot_number']}...")
            winner = deep_inspect_single_lot(lot)
            if winner:
                all_winners.append(winner)
            time.sleep(4.2)
            
    df = pd.DataFrame(all_winners)
    if not df.empty:
        df = df.sort_values(by="MAX HAMMER BID (£)", ascending=False)
    df.to_csv("shortlist.csv", index=False)
    print(f"Done! Found {len(all_winners)} profitable lots. Saved to shortlist.csv.")
