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
# SETTINGS (0% EBAY FEES, £30 MIN PROFIT)
# ==========================================
MIN_NET_PROFIT = 30.00       # Minimum £30 net profit required
EBAY_FEE_RATE = 0.00         # 0% eBay UK private seller fees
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
    """Cross-references live eBay UK Sold/Completed listings."""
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
    """Scrapes all pages, capturing full-HD photo URLs AND lot titles."""
    lots = []
    seen_lots = set()
    domain = "https://easyliveauction.com"
    
    resp = cffi_requests.get(base_url, impersonate="chrome124", timeout=25)
    soup = BeautifulSoup(resp.text, "html.parser")
    
    title_tag = soup.find(["h4", "h1"])
    auction_name = title_tag.get_text(strip=True) if title_tag else "Warrington & Northwich"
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
                full_res_src = re.sub(r'_(PREVIEW|THUMB|LIVE)\.JPG$', '.JPG', src, flags=re.IGNORECASE)
                
                # Grab surrounding card text (lot title/description)
                card = img.find_parent("div", class_=re.compile(r"lot|item|col", re.IGNORECASE)) or img.find_parent("div")
                lot_title = card.get_text(" ", strip=True)[:140] if card else lot_num
                link_tag = card.find("a", href=True) if card else None
                lot_url = domain + link_tag["href"] if link_tag and link_tag["href"].startswith("/") else current_url
                
                lots.append({
                    "auction_name": auction_name[:50],
                    "lot_number": lot_num,
                    "lot_title": lot_title,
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

def download_highres_for_grid(lot):
    """Downloads full-res image (650px) so consoles & handhelds are crystal clear even in Stage 1."""
    for url in (lot["full_res_url"], lot["thumb_url"]):
        try:
            resp = cffi_requests.get(url, impersonate="chrome124", timeout=10)
            if resp.status_code == 200 and len(resp.content) > 2000:
                img = Image.open(BytesIO(resp.content)).convert("RGB")
                img.thumbnail((650, 650))
                return lot, img
        except Exception:
            continue
    return lot, None

def build_2x2_grid(batch):
    """Stitches only 4 large 650px photos per grid (2x2) so consoles & handhelds are never blurred out."""
    cols, rows = 2, 2
    cell_w, cell_h = 670, 710
    sheet = Image.new("RGB", (cols * cell_w, rows * cell_h), (255, 255, 255))
    draw = ImageDraw.Draw(sheet)
    for idx, (lot, img) in enumerate(batch):
        r, c = idx // cols, idx % cols
        x, y = c * cell_w + 10, r * cell_h + 50
        draw.rectangle([c * cell_w, r * cell_h, (c + 1) * cell_w, r * cell_h + 45], fill=(0, 0, 0))
        header_txt = f"{lot['lot_number']} | {lot['lot_title'][:55]}"
        draw.text((x, r * cell_h + 14), header_txt, fill=(255, 255, 0))
        if img:
            sheet.paste(img, (x, y))
    return sheet

def call_gemini_json(contents_list):
    """Uses full gemini-2.5-flash vision first (much sharper on consoles), with lite fallback."""
    models = ["gemini-2.5-flash", "gemini-2.5-flash", "gemini-3.5-flash-lite"]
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

def triage_2x2_grid(sheet_img):
    """Stage 1: High-res 2x2 triage specifically tuned NOT to miss consoles, handhelds, games, cameras & box lots."""
    prompt = """
    You are a sharp UK eBay reseller inspecting a 4-lot auction grid (2x2). Each square has a yellow header with the Lot Number and Title.
    Flag EVERY lot that contains ANY of the following:
    1. GAMES CONSOLES & HANDHELDS (HIGHEST PRIORITY): Any PlayStation (PS1, PS2, PS3, PS4, PS5, PSP, PS Vita), Xbox (Original, 360, One, Series), Nintendo (Switch, Wii, Wii U, GameCube, N64, SNES, NES, DS, 3DS, Game Boy), Sega, Atari, or retro plug-and-play consoles—including boxed consoles, loose consoles, power bricks, or controllers.
    2. VIDEO GAMES & BUNDLES: Any PSP, PS1, PS2, PS3, PS4, Xbox, Nintendo, or PC game cases/discs/cartridges (even partially visible inside boxes or bags).
    3. CAMERAS & LENSES: Any camera bodies (35mm film SLRs, compact point-and-shoots, DSLRs, camcorders) or actual camera lenses.
    4. HIGH-VALUE COLLECTABLES & MYSTERY BOXES: Sylvanian Families, Lego, vintage Star Wars/Transformers/Action Man, Walkmans/iPods, or ambiguous mixed boxes/tubs of electronics/toys/records.
    
    ONLY skip obvious low-value single items (e.g., single teddy bear, modern board game, single doll, empty silicone case, modern cast-iron pig, or accessory-only lens hood tubs).
    When in doubt on consoles, games, or mixed boxes, ALWAYS FLAG IT!

    Return strictly a JSON list of matching lot numbers, e.g. ["Lot 12", "Lot 45"] (or [] if none).
    """
    res = call_gemini_json([sheet_img, prompt])
    return res if isinstance(res, list) else []

def deep_inspect_single_lot(lot, hd_img):
    """Stage 2: Forensic item-by-item inspection on full-res image + title, with live eBay UK pricing & justification."""
    if not hd_img:
        return None
        
    prompt = f"""
    You are an expert UK eBay reseller doing a forensic item-by-item inspection of this auction lot.
    Auction Lot Title: "{lot['lot_title']}"
    
    Inspect the full-resolution image carefully and use your head to identify EVERY SINGLE ITEM inside:
    - Look closely for games consoles (PS1/PS2/PS3/PS4/PSP/Vita, Xbox, Nintendo Switch/Wii/GameCube/N64/DS/Game Boy, Sega), controllers, power supplies, video game cases/spines, camera bodies/lenses, Sylvanian Families, Lego, or vintage toys.
    - ANTI-FALSE-ALARM RULES:
      1. NEVER value an empty console box or silicone protector sleeve as a real console.
      2. NEVER value a tub of plastic lens hoods or empty Nikon hood boxes (HB-5/HB-32) as actual lenses.
      3. Discount loose/incomplete modern Star Wars ships/figures where weapons/parts are missing.
      4. Ignore modern cast-iron novelty reproductions.
    
    Break down each identifiable item separately with a clean eBay UK search query and realistic UK eBay sold price in GBP.
    Also write a concise 1-2 sentence "justification" explaining WHY this lot is desirable for resale (e.g. which specific console/games hold the value, boxed vs loose condition, ease of posting).
    
    If the lot is genuinely low-value junk, set "worth_bidding": false.
    Otherwise respond strictly in valid JSON:
    {{
      "worth_bidding": true,
      "lot_type": "Consoles / Retro Gaming / Cameras / Toys / Mixed Box",
      "summary": "Brief list of main items seen",
      "justification": "1-2 sentences explaining why this lot makes money on eBay UK",
      "items": [
        {{"name": "Exact item 1", "ebay_query": "eBay UK search terms", "ai_est_gbp": 45.0}}
      ],
      "confidence": "High/Medium/Low"
    }}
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
            
    net_after_ebay = total_ebay_sold * (1.0 - EBAY_FEE_RATE)
    max_hammer_bid = (net_after_ebay - lot["postage_cost"] - MIN_NET_PROFIT) / (1.0 + lot["buyers_premium"])
    
    print(f"  [DEEP SCAN] {lot['lot_number']}: {data.get('summary')} -> Est eBay Sold: £{total_ebay_sold:.2f} | Max Bid: £{max_hammer_bid:.2f}")
    
    if max_hammer_bid >= 3.0:
        return {
            "Auction": lot["auction_name"],
            "Lot": lot["lot_number"],
            "Category": data.get("lot_type"),
            "Summary": data.get("summary"),
            "Justification (Why It's Desirable)": data.get("justification"),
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
        print(f"Total lots collected: {len(lots)}. Downloading 650px HD images...")
        with ThreadPoolExecutor(max_workers=15) as executor:
            downloaded = list(executor.map(download_highres_for_grid, lots))
            
        batch_size = 4
        total_sheets = math.ceil(len(downloaded) / batch_size)
        lots_to_zoom = []
        downloaded_lookup = {l["lot_number"]: (l, img) for l, img in downloaded}
        
        for i in range(0, len(downloaded), batch_size):
            batch = downloaded[i:i + batch_size]
            sheet_img = build_2x2_grid(batch)
            print(f"Triaging 2x2 grid {(i // batch_size) + 1}/{total_sheets}...")
            flagged = triage_2x2_grid(sheet_img)
            for lot_num in flagged:
                clean_num = lot_num.strip()
                if clean_num in downloaded_lookup:
                    lots_to_zoom.append(downloaded_lookup[clean_num])
            time.sleep(4.2)
            
        print(f"Stage 2: Forensic inspection on {len(lots_to_zoom)} flagged lots...")
        for idx, (lot, hd_img) in enumerate(lots_to_zoom, start=1):
            print(f"Inspecting {idx}/{len(lots_to_zoom)}: {lot['lot_number']}...")
            winner = deep_inspect_single_lot(lot, hd_img)
            if winner:
                all_winners.append(winner)
            time.sleep(4.2)
            
    df = pd.DataFrame(all_winners)
    if not df.empty:
        df = df.sort_values(by="MAX HAMMER BID (£)", ascending=False)
    df.to_csv("shortlist.csv", index=False)
    print(f"Done! Found {len(all_winners)} profitable lots. Saved to shortlist.csv.")
