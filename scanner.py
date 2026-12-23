import os
import re
import time
import json
import statistics
import urllib.parse
import pandas as pd
import requests
from bs4 import BeautifulSoup
from concurrent.futures import ThreadPoolExecutor
from google import genai
from google.genai import types
from PIL import Image
from io import BytesIO

# ==========================================
# 1. YOUR SETTINGS & TARGET AUCTIONS
# ==========================================
AUCTION_URLS = [
    "https://www.easyliveauction.com/catalogue/5c77ea9d0d953e9daba3fd207ab0974b/0af8d24542e81eb9357e7ef448a6646f/antique-vintage-general-auction/?utm_source=chatgpt.com"
]

MIN_NET_PROFIT = 30.00       # Minimum £30 net profit required
EBAY_FEE_RATE = 0.13         # ~13% eBay UK final value + payment fee
# Free collection across Chester, North Wales (A55 corridor), Merseyside, Manchester, Shropshire & Staffs
LOCAL_POSTCODE_PREFIXES = ("CH", "LL", "WA", "CW", "SY", "L", "M", "ST", "SK")
DEFAULT_POSTAGE_COST = 25.0  # Deducted if auction house requires courier/packing

client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

ebay_price_cache = {}

def get_ebay_uk_sold_price(search_query):
    """Cross-references actual eBay UK Sold/Completed listings for an identified item."""
    clean_query = search_query.strip().lower()
    if clean_query in ebay_price_cache:
        return ebay_price_cache[clean_query]
        
    try:
        encoded = urllib.parse.quote_plus(search_query)
        url = f"https://ebay.co.uk{encoded}&LH_Sold=1&LH_Complete=1&_sop=13"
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
    """Extracts buyer's premium % and postcode from the catalogue header."""
    text = soup.get_text(" ", strip=True)
    fee_matches = re.findall(r'(\d{2}(?:\.\d+)?)\s*%\s*inc\s*VAT', text, re.IGNORECASE)
    buyers_premium = float(min(fee_matches)) / 100.0 if fee_matches else 0.276
    
    postcode_match = re.search(r'\b([A-Z]{1,2}\d[A-Z\d]?\s*\d[A-Z]{2})\b', text)
    postcode = postcode_match.group(1) if postcode_match else "UNKNOWN"
    is_local = postcode.startswith(LOCAL_POSTCODE_PREFIXES)
    postage_cost = 0.0 if is_local else DEFAULT_POSTAGE_COST
    
    return buyers_premium, postcode, postage_cost

def scrape_all_lots(base_url):
    """Loops through all pages of an Easy Live Auction catalogue."""
    first_page = requests.get(base_url, headers=HEADERS, timeout=20)
    soup = BeautifulSoup(first_page.text, "html.parser")
    
    buyers_premium, postcode, postage_cost = get_auction_metadata(soup)
    print(f"Auction Postcode: {postcode} | Premium: {buyers_premium*100:.1f}% | Postage Deducted: £{postage_cost}")
    
    page_links = [a.get_text(strip=True) for a in soup.select("ul.pagination li a") if a.get_text(strip=True).isdigit()]
    max_pages = max([int(p) for p in page_links]) if page_links else 1
    
    lots = []
    for page in range(1, max_pages + 1):
        url = f"{base_url.rstrip('/')}/?page={page}"
        resp = requests.get(url, headers=HEADERS, timeout=20)
        page_soup = BeautifulSoup(resp.text, "html.parser")
        
        for img in page_soup.find_all("img", alt=re.compile(r"^Lot \d+", re.IGNORECASE)):
            lot_num = img["alt"].strip()
            img_url = img.get("src", "")
            parent = img.find_parent("div")
            link_tag = parent.find("a", href=True) if parent else None
            lot_url = "https://easyliveauction.com" + link_tag["href"] if link_tag and link_tag["href"].startswith("/") else base_url
            
            lots.append({
                "lot_number": lot_num,
                "image_url": img_url,
                "lot_url": lot_url,
                "buyers_premium": buyers_premium,
                "postage_cost": postage_cost
            })
        time.sleep(0.4)
    return lots

def analyze_lot_image(lot):
    """Uses Gemini Vision to spot hidden games, cameras & postable tech, then cross-references eBay UK sold prices."""
    try:
        img_resp = requests.get(lot["image_url"], timeout=10)
        img = Image.open(BytesIO(img_resp.content))
        
        prompt = """
        You are an expert UK eBay reseller hunting for hidden profit in auction box lots.
        Inspect this image ONLY (ignore text titles). Look closely inside boxes, bags, and tangled cables for SMALL, POSTABLE items with strong eBay UK resale value:
        - PRIORITY TARGETS: Mechanical film cameras (Canon, Nikon, Olympus, Pentax, Minolta, Leica), digital compact/DSLR cameras, camera lenses, retro consoles & handhelds (PSP, PS1, PS2, PS3, Nintendo DS, Game Boy, Wii, Xbox), video game cases/spines (especially PSP, PS2, Nintendo games buried in boxes), Walkmans/iPods, smart tech, and quality branded small electronics.
        - STRICTLY IGNORE / REJECT: Antiques, pottery, glass, furniture, paintings, heavy CRT TVs, old office printers/scanners, large stereo speakers, and heavy industrial equipment.
        
        If the lot contains NO priority postable tech/cameras/games/consoles, respond strictly with:
        {"relevant": false}
        
        If you spot priority items, list each distinct item with an eBay search query (Brand + Model/Type) and your backup estimate of its eBay UK sold price in GBP.
        Respond strictly in valid JSON:
        {
          "relevant": true,
          "summary": "e.g., Mixed electrical box with 6x PS2 games, PSP console, and Olympus Trip 35 camera",
          "items": [
            {"name": "Olympus Trip 35 camera", "ebay_query": "Olympus Trip 35 film camera", "ai_est_gbp": 45.0},
            {"name": "Sony PSP console", "ebay_query": "Sony PSP console", "ai_est_gbp": 40.0},
            {"name": "Bundle of 6 PS2 games", "ebay_query": "PS2 game bundle job lot", "ai_est_gbp": 18.0}
          ],
          "confidence": "High/Medium/Low"
        }
        """
        
        response = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[img, prompt],
            config=types.GenerateContentConfig(response_mime_type="application/json")
        )
        
        data = json.loads(response.text)
        if not data.get("relevant"):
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
                
        net_after_ebay = total_ebay_sold * (1 - EBAY_FEE_RATE)
        max_hammer_bid = (net_after_ebay - lot["postage_cost"] - MIN_NET_PROFIT) / (1 + lot["buyers_premium"])
        
        if max_hammer_bid >= 5.0:
            return {
                "Lot": lot["lot_number"],
                "Summary": data.get("summary"),
                "eBay UK Comps Breakdown": " | ".join(pricing_notes),
                "Confidence": data.get("confidence"),
                "Total Est. eBay UK Sold (£)": round(total_ebay_sold, 2),
                "Postage/Collection (£)": lot["postage_cost"],
                "MAX HAMMER BID (£)": round(max_hammer_bid, 2),
                "Direct Link": lot["lot_url"]
            }
    except Exception:
        pass
    return None

if __name__ == "__main__":
    all_winners = []
    for url in AUCTION_URLS:
        print(f"Scanning catalogue: {url}")
        lots = scrape_all_lots(url)
        print(f"Found {len(lots)} lots. Scanning images with Gemini Vision & eBay UK...")
        
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(analyze_lot_image, lots))
            
        winners = [r for r in results if r is not None]
        all_winners.extend(winners)
        
    df = pd.DataFrame(all_winners)
    if not df.empty:
        df = df.sort_values(by="MAX HAMMER BID (£)", ascending=False)
    df.to_csv("shortlist.csv", index=False)
    print(f"Done! Found {len(all_winners)} profitable lots. Saved to shortlist.csv.")
