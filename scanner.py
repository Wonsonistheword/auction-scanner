import os
import re
import time
import json
import math
import statistics
import urllib.parse
import pandas as pd
import requests
from bs4 import BeautifulSoup
from concurrent.futures import ThreadPoolExecutor
from google import genai
from google.genai import types
from PIL import Image, ImageDraw
from io import BytesIO

# ==========================================
# 1. YOUR SETTINGS & TARGET AUCTIONS
# ==========================================
# Built cleanly with join() so the URL never breaks when copied:
MORGAN_EVANS_TEST_URL = "/".join([
    "https://www.easyliveauction.com",
    "catalogue",
    "5c77ea9d0d953e9daba3fd207ab0974b",
    "0af8d24542e81eb9357e7ef448a6646f",
    "antique-vintage-general-auction/"
])

TARGET_SOURCES = [
    MORGAN_EVANS_TEST_URL
]

MIN_NET_PROFIT = 30.00       # Minimum £30 net profit required
EBAY_FEE_RATE = 0.13         # ~13% eBay UK final value + payment fee
LOCAL_POSTCODE_PREFIXES = ("CH", "LL", "WA", "CW", "SY", "L", "M", "ST", "SK")
DEFAULT_POSTAGE_COST = 25.0  # Deducted if auction house requires courier/packing

client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
ebay_price_cache = {}

def discover_catalogues(sources):
    """Automatically finds all live/upcoming catalogue URLs from your saved auctioneer pages."""
    catalogue_urls = set()
    for src in sources:
        if "/catalogue/" in src:
            catalogue_urls.add(src.split("?")[0].rstrip("/") + "/")
            continue
        try:
            resp = requests.get(src, headers=HEADERS, timeout=20)
            soup = BeautifulSoup(resp.text, "html.parser")
            for a in soup.find_all("a", href=re.compile(r"/catalogue/[a-zA-Z0-9]+/[a-zA-Z0-9]+/")):
                href = a["href"].split("?")[0]
                full_url = "https://www.easyliveauction.com" + href if href.startswith("/") else href
                catalogue_urls.add(full_url.rstrip("/") + "/")
        except Exception as e:
            print(f"Could not check auctioneer page {src}: {e}")
    return list(catalogue_urls)

def get_ebay_uk_sold_price(search_query):
    """Cross-references actual eBay UK Sold/Completed listings for an identified item."""
    clean_query = search_query.strip().lower()
    if clean_query in ebay_price_cache:
        return ebay_price_cache[clean_query]
    try:
        encoded = urllib.parse.quote_plus(search_query)
        ebay_base = "/".join(["https://ebay.co.uk", "sch", "i.html"])
        url = f"{ebay_base}?_nkw={encoded}&LH_Sold=1&LH_Complete=1&_sop=13"
        resp = requests.get(url, headers=HEADERS, timeout=10)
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

def get_auction_metadata(soup):
    """Extracts auction title, buyer's premium % and postcode."""
    title_tag = soup.find(["h1", "h4"])
    auction_name = title_tag.get_text(strip=True) if title_tag else "Morgan Evans & Co"
    text = soup.get_text(" ", strip=True)
    fee_matches = re.findall(r'(\d{2}(?:\.\d+)?)\s*%\s*inc\s*VAT', text, re.IGNORECASE)
    buyers_premium = float(min(fee_matches)) / 100.0 if fee_matches else 0.276
    postcode_match = re.search(r'\b([A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})\b', text)
    postcode = postcode_match.group(1) if postcode_match else "UNKNOWN"
    is_local = postcode.startswith(LOCAL_POSTCODE_PREFIXES)
    postage_cost = 0.0 if is_local else DEFAULT_POSTAGE_COST
    return auction_name, buyers_premium, postcode, postage_cost

def scrape_all_lots(base_url):
    """Loops through all pages of an Easy Live Auction catalogue."""
    first_page = requests.get(base_url, headers=HEADERS, timeout=20)
    soup = BeautifulSoup(first_page.text, "html.parser")
    auction_name, buyers_premium, postcode, postage_cost = get_auction_metadata(soup)
    print(f"Auction: {auction_name} | Postcode: {postcode} | Premium: {buyers_premium*100:.1f}% | Postage: £{postage_cost}")
    
    page_links = [a.get_text(strip=True) for a in soup.select("ul.pagination li a") if a.get_text(strip=True).isdigit()]
    max_pages = max([int(p) for p in page_links]) if page_links else 1
    print(f"Total pages detected: {max_pages}")
    
    lots = []
    seen_lots = set()
    for page in range(1, max_pages + 1):
        url = base_url.rstrip("/") + f"/?page={page}"
        resp = requests.get(url, headers=HEADERS, timeout=20)
        page_soup = BeautifulSoup(resp.text, "html.parser")
        for img in page_soup.find_all("img", alt=re.compile(r"^Lot \d+", re.IGNORECASE)):
            lot_num = img["alt"].strip()
            if lot_num in seen_lots:
                continue
            seen_lots.add(lot_num)
            img_url = img.get("src", "")
            parent = img.find_parent("div")
            link_tag = parent.find("a", href=True) if parent else None
            lot_url = "https://www.easyliveauction.com" + link_tag["href"] if link_tag and link_tag["href"].startswith("/") else base_url
            lots.append({
                "auction_name": auction_name,
                "lot_number": lot_num,
                "image_url": img_url,
                "lot_url": lot_url,
                "buyers_premium": buyers_premium,
                "postage_cost": postage_cost
            })
        time.sleep(0.3)
    return lots

def download_thumb(lot):
    try:
        resp = requests.get(lot["image_url"], headers=HEADERS, timeout=10)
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
    try:
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[sheet_img, prompt],
            config=types.GenerateContentConfig(response_mime_type="application/json")
        )
        matches = json.loads(response.text)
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
    except Exception as e:
        print(f"Sheet scan error: {e}")
        return []

if __name__ == "__main__":
    active_catalogues = discover_catalogues(TARGET_SOURCES)
    print(f"Discovered {len(active_catalogues)} active catalogues to scan.")
    
    all_winners = []
    for url in active_catalogues:
        lots = scrape_all_lots(url)
        print(f"Found {len(lots)} lots. Downloading thumbnails...")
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
