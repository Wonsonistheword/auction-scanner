"""Auction scanner: fail-closed catalogue audit, Gemini photo triage, UK sold comps.

Usage (Windows PowerShell):
    py -m pip install -r requirements_auction_scanner.txt
    $env:GEMINI_API_KEY = 'your-key'
    py auction_scanner_corrected.py --urls auctions.txt --settings scanner_settings.json

Outputs: catalogue_audit.csv, shortlist.csv, pricing_evidence.csv, scan_summary.json.
No automatic bidding; maximum bids are advisory and unavailable without verified fees/comps.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup
from PIL import Image, ImageDraw

try:
    from curl_cffi import requests as http
    CURL = True
except ImportError:
    import requests as http
    CURL = False

ROOT = Path(__file__).resolve().parent
LOT_ID_RE = re.compile(r"\b(?:lot\s*#?\s*)?(\d{1,5}[A-Z]?)\b", re.I)
LOT_LINK_RE = re.compile(r"/(?:lot|lots)/|/lot[-_/]|lotid=|lot_id=", re.I)
PHOTO_RE = re.compile(r"images_lots|/lots?/|lotimages|lot_image", re.I)
SLEEPER = ("job lot", "joblot", "assorted", "mixed", "box of", "boxes of", "house clearance",
           "untested", "electronic", "camera", "camcorder", "console", "retro", "video game",
           "gaming", "bag of", "tub of", "crate of", "miscellaneous", "sundries", "various",
           "handheld", "collection of", "bundle")
LENS_ONLY_RE = re.compile(r"\b(?:lens|lenses|filter|filters)\b", re.I)


@dataclass
class Settings:
    min_net_profit: float = 30.0
    ebay_fee_rate: float = 0.0  # Check actual seller account/category separately
    inbound_cost: float = 25.0  # Conservative placeholder, overridden for each auction
    testing_packing_cost: float = 12.0
    risk_haircut: float = 0.20
    auction_premium_incl_vat: float | None = None  # NO auto-bid without verified fees
    platform_fee_rate: float | None = None  # Must be explicitly confirmed incl VAT, if any
    max_workers: int = 6
    max_catalogue_pages: int = 150
    gemini_model: str = "gemini-3.5-flash-lite"
    min_sold_comps: int = 3
    wait_between_ai_calls: float = 1.5
    auction_overrides: dict[str, dict] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "Settings":
        settings = cls()
        if path.exists():
            payload = json.loads(path.read_text(encoding="utf-8"))
            for key, value in payload.items():
                if not hasattr(settings, key):
                    raise ValueError(f"Unrecognised settings key: {key}")
                setattr(settings, key, value)
        for name in ("risk_haircut", "ebay_fee_rate", "min_net_profit", "testing_packing_cost", "inbound_cost"):
            if getattr(settings, name) < 0:
                raise ValueError(f"{name} cannot be negative")
        if not 0 <= settings.risk_haircut < 1 or settings.ebay_fee_rate >= 1:
            raise ValueError("risk_haircut/ebay_fee_rate out of range")
        return settings


def request(url: str, timeout: int = 20):
    kwargs = {"timeout": timeout, "headers": {"User-Agent": "Mozilla/5.0 (compatible; AuctionAudit/1.0)"}}
    if CURL:
        kwargs["impersonate"] = "chrome"
    response = http.get(url, **kwargs)
    response.raise_for_status()
    return response


def page_url(base_url: str, page: int) -> str:
    """Easy Live Auction uses currentPage; preserve other query params."""
    u = urlparse(base_url)
    q = dict(parse_qsl(u.query, keep_blank_values=True))
    q.pop("page", None)
    q["currentPage"] = str(page)
    return urlunparse(u._replace(query=urlencode(q)))


def canonical_photo(url: str) -> str:
    u = urlparse(url)
    new_path = re.sub(r"_(PREVIEW|THUMB|LIVE)(?=\.[^.\/]+$)", "", u.path, flags=re.I)
    return urlunparse(u._replace(path=new_path))


def clean_lot_number(s: str) -> str | None:
    text = (s or "").strip()
    m = re.search(r"\bLot\s*#?\s*(\d+[A-Z]?)\b", text, re.I)
    if not m:
        m = re.fullmatch(r"\s*(\d+[A-Z]?)\s*", text, re.I)
    return m.group(1).upper() if m else None


def get_lot_id_from_card(node: Any, link: str) -> str | None:
    for tag in [node, node.find(["h2", "h3", "h4", "strong"])]:
        if tag is not None:
            for val in (tag.get("data-lot-number"), tag.get("data-lot"), tag.get_text(" ", strip=True)[:100]):
                n = clean_lot_number(val or "")
                if n:
                    return n
    # Some sites use /lot/123 or /lot-123 as URL suffixes
    match = re.search(r"(?:/lot/|/lot-|lotid=)(\d+[A-Z]?)\b", link, re.I)
    return match.group(1).upper() if match else None



def extract_lots_from_html(html: str, current_url: str, auction_name: str) -> list[dict]:
    """Easy Live detail links only. A numeric pagination button is never a lot."""
    soup = BeautifulSoup(html, "html.parser")
    results: dict[str, dict] = {}
    for a in soup.find_all("a", href=True):
        href = urljoin(current_url, a["href"])
        u = urlparse(href)
        if u.netloc.lower() != urlparse(current_url).netloc.lower():
            continue
        if not re.match(r"^/catalogue/lot/[^/]+/", u.path, re.I):
            continue
        href = urlunparse(u._replace(query="", fragment=""))
        suffix = re.search(r"(?:/lot/|[-/]lot-)(\d+[A-Z]?)/?$", u.path, re.I)
        card = a.find_parent(attrs={"class": re.compile(r"lot|product|item|card", re.I)}) or a.parent
        if card is None:
            continue
        num = (suffix.group(1).upper() if suffix else
               clean_lot_number(a.get_text(" ", strip=True)) or get_lot_id_from_card(card, href))
        if not num:
            continue
        # Find the nearest ancestor with a title for this lot, without merging neighbouring cards.
        title = " ".join(card.get_text(" ", strip=True).split())
        anchor_text = " ".join(a.get_text(" ", strip=True).split())
        if len(anchor_text) > len(title):
            title = anchor_text
        images = [urljoin(current_url, x.get("data-src") or x.get("src") or "")
                  for x in card.find_all("img")]
        images = [x for x in images if urlparse(x).scheme in ("http", "https") and PHOTO_RE.search(x)]
        existing = results.get(num)
        if existing:
            if existing["url"] != href:
                raise ValueError(f"conflicting detail links for lot {num}")
            existing["photo_urls"] = list(dict.fromkeys(existing["photo_urls"] + images))
            if len(title) > len(existing["title"]):
                existing["title"] = title[:250]
        else:
            results[num] = dict(auction=auction_name, lot_number=num, title=title[:250] or f"Lot {num}",
                                url=href, photo_urls=list(dict.fromkeys(images)))
    return list(results.values())


def advertised_count(html: str) -> int | None:
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(" ", strip=True)
    for pattern in (r"(?:total|showing|of)\s+(\d[\d,]*)\s+lots\b",
                    r"\b(\d[\d,]*)\s+lots\b"):
        vals = [int(s.replace(",", "")) for s in re.findall(pattern, text, re.I)]
        if vals:
            return max(vals)
    return None


def maximum_page(html: str) -> int | None:
    soup = BeautifulSoup(html, "html.parser")
    found = []
    for a in soup.find_all("a", href=True):
        u = urlparse(a["href"])
        params = dict(parse_qsl(u.query))
        p = params.get("currentPage")
        if p and p.isdigit():
            found.append(int(p))
    return max(found) if found else None


def scrape_catalogue(url: str, settings: Settings) -> tuple[list[dict], dict]:
    first = request(page_url(url, 1)).text
    soup = BeautifulSoup(first, "html.parser")
    heading = soup.find(["h1", "h2", "h4"])
    name = heading.get_text(" ", strip=True)[:100] if heading else urlparse(url).path
    if name.strip().lower() in ("home", "catalogue", "auction catalogue", ""):
        name = urlparse(url).path.rstrip("/").split("/")[-1].replace("-", " ")
    claimed = advertised_count(first)
    known_last = maximum_page(first)
    all_lots: dict[str, dict] = {}
    seen_signatures: set[tuple[str, ...]] = set()
    errors = []
    pages_read = 0
    for p in range(1, settings.max_catalogue_pages + 1):
        try:
            content = first if p == 1 else request(page_url(url, p)).text
            batch = extract_lots_from_html(content, page_url(url, p), name)
        except Exception as exc:
            errors.append(f"page {p}: {exc}")
            break
        signature = tuple(x["lot_number"] for x in batch)
        if not batch:
            if p == 1:
                errors.append("No lots parsed on page 1: site markup may have changed")
            break
        if signature in seen_signatures:
            # Server returned same page despite changing currentPage: fail coverage audit.
            if known_last and p <= known_last:
                errors.append(f"Repeated page results at page {p} before claimed last page {known_last}")
            break
        seen_signatures.add(signature)
        pages_read += 1
        for lot in batch:
            if lot["lot_number"] in all_lots and all_lots[lot["lot_number"]]["url"] != lot["url"]:
                errors.append(f"conflicting URL for lot {lot['lot_number']}")
            all_lots.setdefault(lot["lot_number"], lot)
        print(f"{name}: page {p}, {len(batch)} found, {len(all_lots)} unique")
        if claimed is not None and len(all_lots) >= claimed and (known_last is None or p >= known_last):
            break
        if claimed is None and known_last and p >= known_last:
            break
        time.sleep(.15)
    else:
        errors.append("Page safety limit reached")
    if claimed is not None and claimed != len(all_lots):
        errors.append(f"Advertised {claimed}, retrieved {len(all_lots)} unique lots")
    if known_last and pages_read < known_last:
        errors.append(f"Read {pages_read} pages, expected {known_last}")
    if not all_lots:
        errors.append("No lots recovered")
    meta = dict(auction=name, url=url, advertised_lots=claimed, captured_lots=len(all_lots),
                pages_read=pages_read, advertised_pages=known_last, errors=errors,
                coverage_status="REVIEW" if errors or claimed is None or claimed != len(all_lots) else "COMPLETE")
    return list(all_lots.values()), meta


def image_from_url(url: str, max_dimension=1100) -> Image.Image | None:
    if not url:
        return None
    try:
        r = request(canonical_photo(url), timeout=18)
        if not r.headers.get("Content-Type", "").lower().startswith("image/") and len(r.content) < 2000:
            return None
        img = Image.open(BytesIO(r.content)).convert("RGB")
        img.thumbnail((max_dimension, max_dimension))
        return img
    except Exception:
        return None


def first_photo(lot: dict) -> Image.Image | None:
    for url in lot.get("photo_urls", []):
        img = image_from_url(url, 650)
        if img is not None:
            return img
    return None


def fetch_all_gallery(lot: dict) -> tuple[list[Image.Image], int, list[str]]:
    urls = list(lot.get("photo_urls", []))
    errors: list[str] = []
    if lot["url"] != "":
        try:
            html = request(lot["url"]).text
            soup = BeautifulSoup(html, "html.parser")
            # Limit to photographic media; duplicates canonicalized.
            for tag in soup.select("img[src], img[data-src], a[href]"):
                src = tag.get("data-src") or tag.get("src") or tag.get("href") or ""
                if PHOTO_RE.search(src) and re.search(r"\.(jpe?g|png|webp)(?:\?|$)", src, re.I):
                    urls.append(urljoin(lot["url"], src))
        except Exception as exc:
            errors.append(f"gallery page: {exc}")
    images = []
    distinct_urls = list(dict.fromkeys(canonical_photo(url) for url in urls))
    for url in distinct_urls:
        im = image_from_url(url)
        if im is None:
            errors.append(f"download failed: {url}")
        else:
            images.append(im)
    return images, len(distinct_urls), errors


def make_grid(batch: list[tuple[dict, Image.Image | None]]) -> Image.Image:
    image = Image.new("RGB", (1340, 1420), "white")
    draw = ImageDraw.Draw(image)
    for ix, (lot, photo) in enumerate(batch):
        x = (ix % 2) * 670
        y = (ix // 2) * 710
        draw.rectangle((x, y, x + 669, y + 42), fill="black")
        draw.text((x + 12, y + 12), f"Lot {lot['lot_number']}: {lot['title'][:65]}", fill="yellow")
        if photo:
            im = photo.copy()
            im.thumbnail((650, 650))
            image.paste(im, (x + 10, y + 48))
        else:
            draw.text((x + 20, y + 80), "MISSING PHOTO - REVIEW", fill="red")
    return image


class Gemini:
    def __init__(self, settings: Settings):
        if not os.environ.get("GEMINI_API_KEY"):
            raise RuntimeError("GEMINI_API_KEY missing. Set it in PowerShell before running.")
        try:
            from google import genai
            from google.genai import types
        except ImportError as exc:
            raise RuntimeError("Install google-genai; see requirements_auction_scanner.txt") from exc
        self.client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        self.types = types
        self.settings = settings
        self.cache_dir = ROOT / ".scanner_ai_cache"
        self.cache_dir.mkdir(exist_ok=True)

    def ask(self, images: list[Image.Image], prompt: str) -> Any:
        # Cache by prompt, images and model. Revised prompts invalidate old results.
        h = hashlib.sha256((self.settings.gemini_model + prompt).encode())
        for img in images:
            buf = BytesIO()
            img.save(buf, format="JPEG", quality=85)
            h.update(buf.getvalue())
        path = self.cache_dir / (h.hexdigest() + ".json")
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        last_error = None
        for retry in range(3):
            try:
                response = self.client.models.generate_content(
                    model=self.settings.gemini_model,
                    contents=[*images, prompt],
                    config=self.types.GenerateContentConfig(response_mime_type="application/json"))
                data = json.loads(response.text)
                path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                time.sleep(self.settings.wait_between_ai_calls)
                return data
            except Exception as exc:
                last_error = exc
                time.sleep(2 ** retry)
        raise RuntimeError(f"Gemini failed: {last_error}")

    def triage(self, batch: list[tuple[dict, Image.Image | None]]) -> list[str]:
        prompt = ("Inspect this 2x2 auction image grid. The header of each square has its lot number. "
                  "Return only a JSON array of strings containing the LOT NUMBERS WITHOUT THE WORD 'LOT' "
                  "which have cameras, camcorders, games, consoles, handhelds, retro computers, "
                  "mixed electronics, collectable toys, or unclear potentially valuable boxed items. "
                  "Err on the side of including uncertain lots. Do NOT prioritise standalone lenses. "
                  "An empty square means missing image and must not be judged low value. "
                  "Do not make up lot numbers. Example: [\"41\",\"508\"]")
        response = self.ask([make_grid(batch)], prompt)
        if not isinstance(response, list):
            raise ValueError("Unexpected Gemini triage JSON (not a list)")
        valid = {str(lot["lot_number"]).upper() for lot, _ in batch}
        return [str(x).replace("Lot", "").strip().upper() for x in response
                if str(x).replace("Lot", "").strip().upper() in valid]

    def inspect(self, lot: dict, images: list[Image.Image]) -> dict:
        prompt = (f"Inspect all {len(images)} attached photographs of auction lot {lot['lot_number']}: "
                  f"{lot['title']}. Identify resale-relevant items one by one, including partial items. "
                  "Do not invent labels or models. Distinguish confidence high/medium/low, "
                  "whether visible items are devices versus packaging or accessories, and condition UNTESTED. "
                  "A printed product image or label on a closed box does NOT prove the device is present. "
                  "For each item set presence to device_visible, accessory_visible, box_only, or uncertain. "
                  "For non-electronic collectibles visibly present use collectible_visible. "
                  "Do not count the same object twice across photos. Avoid low-value accessories or generic cases "
                  "unless unusually valuable; ignore standalone lenses unless exceptional. "
                  "Focus on mixed camera/electronics and gaming bundles, camcorders, handhelds and retro computers. "
                  "Do not assert resale exceeds estimate without verified comps. "
                  "Do NOT claim to know real eBay sold prices: you cannot search eBay in this image call. "
                  "Return JSON object: {\"worth_inspecting\":true,\"category\":\"...\","
                  "\"summary\":\"...\",\"justification\":\"...\",\"confidence\":\"high|medium|low\","
                  "\"items\":[{\"name\":\"...\",\"ebay_query\":\"...\","
                  "\"identification_confidence\":\"high|medium|low\","
                  "\"presence\":\"device_visible|accessory_visible|collectible_visible|box_only|uncertain\","
                  "\"notes\":\"...\"}]}. "
                  "If low value set worth_inspecting false and items [].")
        return self.ask(images, prompt)



_evidence_cache: dict[tuple[str, str, int], dict] = {}
_ebay_stop_reason: str | None = None
_ebay_consecutive_errors = 0


def ebay_sold_url(query: str, condition: str = "parts") -> str:
    filters = {"_nkw": query, "LH_Sold": 1, "LH_Complete": 1, "LH_PrefLoc": 1, "_sop": 13}
    if condition == "parts":
        filters["LH_ItemCondition"] = 7000
    elif condition == "used":
        filters["LH_ItemCondition"] = 3000
    return "https://www.ebay.co.uk/sch/i.html?" + urlencode(filters)


def sold_comps(query: str, minimum: int, condition: str = "parts") -> dict:
    """CompsAPI UK-marketplace candidates; no verified seller location/condition."""
    global _ebay_stop_reason
    query = re.sub(r"\b(?:digital|film|compact|camera|camcorder|video|slr)\b", "", query, flags=re.I)
    query = " ".join(query.split())
    key = (query.casefold(), condition, minimum)
    if key in _evidence_cache:
        return _evidence_cache[key]
    result = dict(status="REVIEW", median=None, count=0, listings=[], rejected=[],
                  url=ebay_sold_url(query, condition), query=query, condition=condition,
                  error="", http_status=None, working_listings=[], working_median=None, confidence="none")
    api_key = os.environ.get("COMPS_API_KEY", "").strip()
    if not api_key or _ebay_stop_reason:
        result.update(status="MANUAL_REQUIRED", error=_ebay_stop_reason or "COMPS_API_KEY missing")
        return result
    if not query.strip():
        result["error"] = "Empty query"
        return result
    # Cap uncached requests per run to protect the free allowance.
    if len(_evidence_cache) >= 20:
        result.update(status="MANUAL_REQUIRED", error="20-search per-run safety cap reached")
        return result
    try:
        resp = http.get("https://api.compsapi.com/v1/sold", timeout=25,
                        headers={"Authorization": "Bearer " + api_key},
                        params={"q": query, "site": "UK", "days": 90,
                                "native_price": 1, "size": 20, "best_offer": 1})
        result["http_status"] = resp.status_code
        if resp.status_code in (401, 403, 429, 402):
            _ebay_stop_reason = f"CompsAPI HTTP {resp.status_code}; pricing stopped"
            result.update(status="BLOCKED", error=_ebay_stop_reason)
        else:
            resp.raise_for_status()
            items = resp.json().get("items")
            if not isinstance(items, list):
                raise ValueError("Missing items array")
            generic = {"digital", "camera", "camcorder", "video", "console", "handheld", "compact", "body", "with", "and", "film", "slr"}
            tokens = [t for t in re.findall(r"[a-z0-9]+", query.lower()) if t not in generic]
            seen = set()
            for item in items:
                title = str(item.get("title", ""))
                t = title.lower()
                ident = str(item.get("item_id", ""))
                reason = ""
                price = item.get("native_price")
                untested = bool(re.search(r"\buntested\b|\bnot tested\b", t))
                damaged = bool(re.search(r"cracked|broken|faulty|not working|spares|for parts|repair|damaged", t))
                working = bool(re.search(r"tested\s*(?:&|and)\s*working|\bfully working\b|\bgood working order\b", t))
                if item.get("native_currency") != "GBP" or item.get("us_sale") is not False:
                    reason = "Not GBP/non-US evidence"
                elif not ident.isdigit() or ident in seen or not item.get("last_sold"):
                    reason = "Missing/duplicate sale identity or date"
                elif not tokens or not all(re.search(r"\b" + re.escape(token) + r"\b", t) for token in tokens):
                    reason = "Query token mismatch"
                elif re.search(r"\b(?:job\s*lot|bundle of|lot of|inc\b|collection of|[2-9]\d*\s+(?:\w+\s+){0,3}(?:cameras|camcorders|consoles|bodies)|(?:two|three|four|five|six|seven|eight|nine|ten)\s+(?:\w+\s+){0,3}(?:cameras|camcorders|consoles|bodies)|x\s*[2-9]\d*|for use with|compatible with|replacement|charger only|case only|battery only|manual only)\b", t):
                    reason = "Possible bundle or accessory"
                elif re.search(r"\b(?:brand new|new|sealed|unused)\b", t):
                    reason = "New condition"
                elif not isinstance(price, (int, float)) or not math.isfinite(price) or not 3 <= price <= 5000:
                    reason = "Invalid GBP price"
                elif working and not damaged and not untested and condition == "parts":
                    seen.add(ident)
                    result["working_listings"].append(dict(title=title, price=price, url=item.get("url"), sold_date=item["last_sold"], item_id=ident))
                    continue
                elif condition == "parts" and (not untested or damaged or working):
                    reason = "Not explicitly untested without stated damage"
                elif condition == "used" and (not working or damaged or untested):
                    reason = "Not explicitly working"
                elif condition == "all" and (damaged or untested):
                    reason = "Damaged or untested"
                elif not isinstance(price, (int, float)) or not math.isfinite(price) or not 3 <= price <= 5000:
                    reason = "Invalid GBP price"
                if reason:
                    result["rejected"].append(dict(title=title, price=price, reason=reason, url=item.get("url")))
                    continue
                seen.add(ident)
                result["listings"].append(dict(title=title, price=price, url=item.get("url"),
                                               sold_date=item["last_sold"], item_id=ident,
                                               condition_basis="title only", marketplace="UK requested; seller location unverified"))
            result["count"] = len(result["listings"])
            if result["working_listings"]:
                result["working_median"] = round(statistics.median(x["price"] for x in result["working_listings"]), 2)
            if result["count"] >= minimum:
                result.update(status="PROVISIONAL", median=round(statistics.median(x["price"] for x in result["listings"]), 2))
                result["confidence"] = "stronger"
            elif result["count"]:
                result.update(status="LOW_CONFIDENCE", confidence="low", median=round(statistics.median(x["price"] for x in result["listings"]), 2), error="Too few comparable sales for automatic bid; manual review required")
            else:
                result.update(status="INSUFFICIENT", error="No condition-matched candidates; manual review required")
    except Exception as exc:
        result.update(status="ERROR", error=f"CompsAPI request/parse failed: {type(exc).__name__}")
    _evidence_cache[key] = result
    return result


def priority_profile(lot: dict) -> tuple[str, int]:
    title = lot["title"].lower()
    def has(pattern):
        return bool(re.search(pattern, title, re.I))
    mixed = has(r"\b(job\s*lot|mixed|assorted|bundle|box(?:es)? of|collection|various|untested|clearance)\b")
    if has(r"\b(nintendo|game\s*boy|gameboy|\bds\s*lite|psp|vita|playstation|xbox|sega|wii|console|video games?|gaming)\b"):
        category, score = "gaming", 90
    elif has(r"\b(amstrad|spectrum|atari|commodore|amiga|computer|laptop|macbook)\b"):
        category, score = "computing", 84
    elif has(r"\b(camcorder|handycam|digital camera|digital8|hi8|minidv|video camera)\b"):
        category, score = "digital_video", 85
    elif has(r"\b(electrical|electronics?|tech|electronic equipment)\b"):
        category, score = "mixed_electronics", 78
    elif has(r"\b(camera|cameras|photographic|photography)\b"):
        category, score = "camera", 62
        if has(r"\b(brownie|box camera|vintage cameras?)\b"):
            score -= 18
    elif has(r"\b(collectables?|collectibles?|toys?|figures?|lego|trains?|box sets?)\b"):
        category, score = "collectibles", 48
    elif mixed:
        category, score = "mixed_unknown", 45
    else:
        category, score = "other", 0
    if mixed:
        score += 15
    if LENS_ONLY_RE.search(title) and not has(r"\b(camera|cameras|camcorder|camcorders|console|game)\b"):
        category, score = "lens", -30
    return category, score


def select_sample(lots: list[dict], count: int) -> list[dict]:
    """Round robin across relevant categories, not twenty near-identical camera lots."""
    groups: dict[str, list[dict]] = {}
    for lot in sorted(lots, key=lambda x: (-priority_profile(x)[1], int(re.match(r"\d+", x["lot_number"]).group()), x["lot_number"])):
        groups.setdefault(priority_profile(lot)[0], []).append(lot)
    primary = [g for g in groups if g not in ("other", "lens")]
    fallback = [g for g in groups if g not in primary]
    result = []
    for categories in (primary, fallback):
        while len(result) < count and any(groups[g] for g in categories):
            for g in categories:
                if groups[g] and len(result) < count:
                    result.append(groups[g].pop(0))
    return result


def get_auction_costs(meta: dict, settings: Settings) -> dict:
    """Explicit per-auction settings, keyed by URL substring or name substring."""
    costs = dict(inbound_cost=settings.inbound_cost,
                 premium=settings.auction_premium_incl_vat,
                 platform_fee_rate=settings.platform_fee_rate)
    for pattern, override in settings.auction_overrides.items():
        if pattern.lower() in (meta["url"] + " " + meta["auction"]).lower():
            costs.update(override)
    return costs


def suggested_max_bid(resale: float, settings: Settings, costs: dict) -> float | None:
    """Bid formula applies risk haircut, selling costs, fixed costs, hammer-linked fees."""
    premium, platform = costs.get("premium"), costs.get("platform_fee_rate")
    if premium is None or platform is None:
        return None
    if premium < 0 or platform < 0:
        return None
    proceeds = resale * (1 - settings.risk_haircut) * (1 - settings.ebay_fee_rate)
    numerator = proceeds - settings.min_net_profit - costs["inbound_cost"] - settings.testing_packing_cost
    return round(max(0.0, numerator / (1 + premium + platform)), 2)


def write_csv(path: Path, rows: list[dict], columns: list[str]):
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def load_urls(path: Path) -> list[str]:
    if not path.exists():
        raise FileNotFoundError(f"Missing {path}. Put one Easy Live Auction URL on each line.")
    urls = [s.strip() for s in path.read_text(encoding="utf-8-sig").splitlines()
            if s.strip() and not s.strip().startswith("#")]
    if not urls:
        raise ValueError("No auction URLs in file")
    return urls


def main():
    parser = argparse.ArgumentParser(description="Audited auction triage + conservative UK sold-price shortlist")
    parser.add_argument("--urls", default=str(ROOT / "auctions.txt"))
    parser.add_argument("--settings", default=str(ROOT / "scanner_settings.json"))
    parser.add_argument("--output", default=str(ROOT / "scan_output"))
    parser.add_argument("--catalogue-only", action="store_true", help="Test catalogue coverage without Gemini")
    parser.add_argument("--sample-lots", type=int, default=0, help="Inspect only N promising lots after full catalogue audit (0 = all)")
    parser.add_argument("--pricing-test", metavar="QUERY", help="Test one UK sold search only; no auction or Gemini calls")
    parser.add_argument("--lots", default="", help="Comma-separated lot numbers for full photo inspection")
    parser.add_argument("--pricing-condition", choices=["parts", "used", "all"], default="parts")
    args = parser.parse_args()
    requested = {x.strip().upper() for x in args.lots.split(",") if x.strip()}
    if requested and (args.catalogue_only or args.sample_lots):
        parser.error("--lots requires full analysis and cannot be combined with --sample-lots")
    if args.sample_lots < 0:
        parser.error("--sample-lots must be non-negative")
    settings = Settings.load(Path(args.settings))
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    if args.pricing_test:
        result = sold_comps(args.pricing_test, settings.min_sold_comps, args.pricing_condition)
        (output / "pricing_test.json").write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        print(json.dumps(result, indent=2, ensure_ascii=False), flush=True)
        return
    urls = load_urls(Path(args.urls))
    ai = None if args.catalogue_only else Gemini(settings)
    audit: list[dict] = []
    shortlist: list[dict] = []
    evidence: list[dict] = []
    summaries = []

    for url in urls:
        try:
            lots, meta = scrape_catalogue(url, settings)
        except Exception as exc:
            summaries.append(dict(url=url, coverage_status="FAILED", errors=[str(exc)], captured_lots=0))
            continue
        summaries.append(meta)
        costs = get_auction_costs(meta, settings)
        if args.catalogue_only:
            for lot in lots:
                category, score = priority_profile(lot)
                candidate = score > 0
                reason = f"Title-only triage: {category}; score {score}"
                audit.append({"Auction": lot["auction"], "Lot": lot["lot_number"], "Title": lot["title"],
                              "Status": "CANDIDATE" if candidate else "CATALOGUED",
                              "Reason": reason, "Link": lot["url"]})
                if candidate:
                    shortlist.append({"Auction": lot["auction"], "Lot": lot["lot_number"],
                                      "Title": lot["title"], "Summary": "Preliminary title match",
                                      "Why interesting": reason, "Photos read": 0,
                                      "Photos discovered": len(lot.get("photo_urls", [])),
                                      "Sold-comp subtotal (£)": "", "Provisional max hammer (£)": "",
                                      "Bid status": "TITLE_ONLY", "Pricing": "Not researched",
                                      "Link": lot["url"], "Category": category, "Priority": score})
            continue
        # Sample mode: capture the full catalogue but inspect only the most relevant N lots.
        # This avoids downloading 589 first photos or making hundreds of Gemini calls.
        all_catalogued_lots = lots
        if requested:
            lots = [lot for lot in lots if lot["lot_number"] in requested]
            meta["requested_lots_missing"] = sorted(requested - {lot["lot_number"] for lot in lots})
            print(f"Targeted inspection: {len(lots)} lots; missing: {meta['requested_lots_missing']}", flush=True)
        elif args.sample_lots:
            lots = select_sample(lots, args.sample_lots)
            print(f"SAMPLE MODE: selected {len(lots)} of {len(all_catalogued_lots)} retrieved lots", flush=True)
            print("Sample lots: " + ", ".join(x["lot_number"] for x in lots), flush=True)
        else:
            all_catalogued_lots = lots
        with ThreadPoolExecutor(max_workers=settings.max_workers) as executor:
            first_images = list(executor.map(first_photo, lots))
        candidates: dict[str, tuple[dict, Image.Image | None]] = {}
        other: list[tuple[dict, Image.Image | None]] = []
        statuses: dict[str, tuple[str, str]] = {}
        for lot, image in zip(lots, first_images):
            number = lot["lot_number"]
            if requested:
                candidates[number] = (lot, image)
                statuses[number] = ("CANDIDATE", "Explicitly selected for full gallery inspection")
            elif image is None:
                statuses[number] = ("REVIEW", "No readable overview photo")
                candidates[number] = (lot, image)  # gallery may still contain images
            elif any(k in lot["title"].lower() for k in SLEEPER):
                statuses[number] = ("CANDIDATE", "Sleeper title")
                candidates[number] = (lot, image)
            else:
                other.append((lot, image))
        for start in range(0, len(other), 4):
            batch = other[start:start + 4]
            try:
                flagged = set(ai.triage(batch))
                for lot, image in batch:
                    if lot["lot_number"] in flagged:
                        candidates[lot["lot_number"]] = (lot, image)
                        statuses[lot["lot_number"]] = ("CANDIDATE", "AI screen")
                    else:
                        statuses[lot["lot_number"]] = ("SCREENED_OUT", "AI first-image triage only")
            except Exception as exc:
                for lot, image in batch:
                    candidates[lot["lot_number"]] = (lot, image)
                    statuses[lot["lot_number"]] = ("REVIEW", f"Triage failed: {exc}")
        for num, (lot, _) in candidates.items():
            print(f"Inspecting lot {num}: downloading gallery", flush=True)
            images, photo_count, gallery_errors = fetch_all_gallery(lot)
            if not images:
                statuses[num] = ("REVIEW", f"No photos readable; {photo_count} discovered; " + "; ".join(gallery_errors[:2]))
                continue
            try:
                # Analyze ALL images in chunks of 6, then consolidate item identifications.
                partials = []
                for ix in range(0, len(images), 6):
                    print(f"Lot {num}: Gemini photos {ix + 1}-{min(ix + 6, len(images))} of {len(images)}", flush=True)
                    partials.append(ai.inspect(lot, images[ix:ix + 6]))
                merged: dict[str, Any] = dict(items=[], summaries=[], justifications=[], confidences=[])
                for part in partials:
                    if not isinstance(part, dict) or not isinstance(part.get("items"), list):
                        raise ValueError("Unexpected detailed AI response; manual review required")
                    merged["items"].extend(part["items"])
                    merged["summaries"].append(str(part.get("summary", "")))
                    merged["justifications"].append(str(part.get("justification", "")))
                    merged["confidences"].append(str(part.get("confidence", "low")))
                unique: dict[str, dict] = {}
                for item in merged["items"]:
                    if not isinstance(item, dict):
                        continue
                    key = re.sub(r"\W+", "", str(item.get("name", "")).lower())
                    if key:
                        unique.setdefault(key, item)
                if not unique:
                    statuses[num] = ("SCREENED_OUT", "Detailed inspection found no definite items")
                    continue
                comp_total = 0.0
                has_gaps = False
                pricing = []
                for item in unique.values():
                    query = str(item.get("ebay_query") or item.get("name") or "")
                    presence = str(item.get("presence", "uncertain")).lower()
                    condition = "parts" if presence == "device_visible" else "all"
                    if presence not in ("device_visible", "accessory_visible", "collectible_visible"):
                        comp = dict(status="PRESENCE_UNCONFIRMED", count=0, median=None, listings=[],
                                    url=ebay_sold_url(query, "parts"), error="Packaging or unclear presence; do not value as device",
                                    http_status=None)
                    elif presence == "device_visible" and str(item.get("identification_confidence", "low")).lower() != "high":
                        comp = dict(status="MODEL_REVIEW", count=0, median=None, listings=[], url=ebay_sold_url(query, condition), error="Model confidence not high; pricing skipped")
                    else:
                        comp = sold_comps(query, settings.min_sold_comps, condition)
                    evidence.append({"Auction": lot["auction"], "Lot": num, "Item": item.get("name", ""),
                                     "Identification confidence": item.get("identification_confidence", "low"),
                                     "Query": comp.get("query", query), "Working median (£)": comp.get("working_median") or "", "Working evidence JSON": json.dumps(comp.get("working_listings", []), ensure_ascii=False), "Comp status": comp["status"], "Count": comp["count"],
                                     "Median (£)": comp["median"] or "", "Search URL": comp["url"],
                                     "Evidence listings JSON": json.dumps(comp["listings"], ensure_ascii=False),
                                     "Presence": presence, "Condition basis": condition,
                                     "HTTP status": comp.get("http_status") or "",
                                     "Error": comp.get("error", ""),
                                     "Used comparison URL": ebay_sold_url(query, "used") if presence == "device_visible" else ""})
                    if comp["status"] != "PROVISIONAL" or str(item.get("identification_confidence", "low")).lower() != "high":
                        has_gaps = True
                    else:
                        comp_total += comp["median"]
                    pricing.append(f"{item.get('name')}: {comp['status']} ({comp['count']} comps)")
                bid = suggested_max_bid(comp_total, settings, costs) if not has_gaps else None
                # Even provisional comps need human verification of model/condition before bidding.
                status = "MANUAL_PRICE_CHECK" if bid is not None else "REVIEW"
                if gallery_errors:
                    status = "REVIEW"
                    bid = None
                statuses[num] = (status, f"{len(images)}/{photo_count} photos; " + " | ".join(pricing))
                shortlist.append({"Auction": lot["auction"], "Lot": num, "Title": lot["title"],
                                  "Summary": " | ".join(merged["summaries"]),
                                  "Why interesting": " | ".join(merged["justifications"]),
                                  "Photos read": len(images), "Photos discovered": photo_count,
                                  "Sold-comp subtotal (£)": round(comp_total, 2) if comp_total > 0 else "",
                                  "Provisional max hammer (£)": "" if bid is None else bid,
                                  "Bid status": status, "Pricing": " | ".join(pricing), "Link": lot["url"],
                                  "Category": priority_profile(lot)[0], "Priority": priority_profile(lot)[1]})
            except Exception as exc:
                statuses[num] = ("REVIEW", f"Deep inspection failed: {exc}")
        for lot in all_catalogued_lots:
            fallback = ("NOT_SAMPLED", "Excluded from limited AI sample") if args.sample_lots or requested else ("REVIEW", "Unprocessed")
            status, reason = statuses.get(lot["lot_number"], fallback)
            audit.append({"Auction": lot["auction"], "Lot": lot["lot_number"], "Title": lot["title"],
                          "Status": status, "Reason": reason, "Link": lot["url"]})
    write_csv(output / "catalogue_audit.csv", audit, ["Auction", "Lot", "Title", "Status", "Reason", "Link"])
    shortlist.sort(key=lambda row: (row["Bid status"] != "MANUAL_PRICE_CHECK",
                                    -float(row["Sold-comp subtotal (£)"] or 0), -row["Priority"]))
    write_csv(output / "shortlist.csv", shortlist, ["Auction", "Lot", "Title", "Summary", "Why interesting",
                 "Photos read", "Photos discovered", "Sold-comp subtotal (£)", "Provisional max hammer (£)",
                 "Bid status", "Pricing", "Link", "Category", "Priority"])
    write_csv(output / "pricing_evidence.csv", evidence, ["Auction", "Lot", "Item", "Identification confidence",
               "Query", "Comp status", "Count", "Median (£)", "Working median (£)", "Working evidence JSON", "Search URL", "Evidence listings JSON",
               "Presence", "Condition basis", "HTTP status", "Error", "Used comparison URL"])
    (output / "scan_summary.json").write_text(json.dumps({"catalogues": summaries, "audited_lots": len(audit),
                                                           "shortlisted_lots": len(shortlist), "sample_lots_requested": args.sample_lots,
                                                           "requested_lots": sorted(requested), "pricing_stop_reason": _ebay_stop_reason}, indent=2), encoding="utf-8")
    print(f"Done: {len(audit)} audit rows, {len(shortlist)} researched candidates. Outputs: {output}")
    print("IMPORTANT: No automatically verified bid recommendations. Check sold comps and fee details manually.")


if __name__ == "__main__":
    main()
