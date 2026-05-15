"""
Scraper for Ghana (Gold Coast) climate records from the Met Office Digital Library.
Root collection: https://digital.nmla.metoffice.gov.uk/index.php?name=SO_95955feb-edca-4224-b8a4-fcb81a7c73bf

Flow:
  1. Root listing page (digital.nmla.metoffice.gov.uk)   -> station SO_ links
  2. Station pages (metoffice.access.preservica.com/SO_)  -> record IO_ links (paginated)
  3. Download each record from digital.nmla.metoffice.gov.uk/download/file/IO_[ID]
"""
import os
import re
import time
import logging
import requests
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs
from bs4 import BeautifulSoup

# ── Config ────────────────────────────────────────────────────────────────────
ROOT_URL = "https://digital.nmla.metoffice.gov.uk/index.php?name=SO_95955feb-edca-4224-b8a4-fcb81a7c73bf"
DL_BASE  = "https://digital.nmla.metoffice.gov.uk/download/file"
PRES_BASE = "https://metoffice.access.preservica.com"
OUT_DIR  = Path("/home/chantelle/Desktop/ocr_data_recovery/ghana_images")
DELAY    = 1.5    # polite delay between requests (seconds)
TIMEOUT  = 60

# os.makedirs("scrape_ghana.log", exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(Path("/home/chantelle/Desktop/ocr_data_recovery/scrape_ghana.log")),
    ],
)
log = logging.getLogger(__name__)

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "en-GB,en;q=0.9",
})

# ── Helpers ───────────────────────────────────────────────────────────────────

def get(url: str) -> requests.Response:
    resp = SESSION.get(url, timeout=TIMEOUT)
    resp.raise_for_status()
    time.sleep(DELAY)
    return resp

def soup(resp: requests.Response) -> BeautifulSoup:
    return BeautifulSoup(resp.content, "lxml")

def safe(text: str) -> str:
    return re.sub(r"[^\w\- ]", "", text).strip().replace(" ", "_")


# ── Step 1: collect station SO_ URLs from root listing (all pages) ─────────────

def collect_stations() -> list[tuple[str, str]]:
    """Return [(station_name, preservica_url), ...] across all root pages."""
    stations: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    visited: set[str] = set()

    page_url = ROOT_URL
    while page_url:
        if page_url in visited:
            log.warning("[root] already visited %s — stopping pagination", page_url)
            break
        visited.add(page_url)

        log.info("[root] %s", page_url)
        r = get(page_url)
        s = soup(r)

        for a in s.find_all("a", href=True):
            href = a["href"]
            # Station links: preservica.com/SO_[id] (allow query params after the id)
            if "metoffice.access.preservica.com" in href and "/SO_" in href:
                m = re.search(r"(SO_[0-9a-f\-]+)", href)
                if m:
                    so_id = m.group(1)
                    if so_id not in seen_ids:
                        seen_ids.add(so_id)
                        label = a.get_text(strip=True) or so_id
                        base = href.split("?")[0].rstrip("/") + "/"
                        stations.append((label, base))

        # Pagination: compute current page from the URL we just fetched, not the reset variable
        current_pg = int(parse_qs(urlparse(page_url).query).get("pg", ["1"])[0])
        page_url = None
        for a in s.find_all("a", href=True):
            href = a["href"]
            if "metoffice.access.preservica.com" in href and "pg=" in href and "SO_95955feb" in href:
                pg = parse_qs(urlparse(href).query).get("pg", [None])[0]
                if pg and int(pg) > current_pg:
                    page_url = href
                    current_pg = int(pg)  # keep scanning for even higher pages

    return stations


# ── Step 2: collect IO_ ids from a station page (all sub-pages) ───────────────

def collect_records(station_url: str) -> list[tuple[str, str]]:
    """Return [(label, IO_id), ...] for one station."""
    records: list[tuple[str, str]] = []
    seen: set[str] = set()
    page_url = station_url

    while page_url:
        log.info("  [station] %s", page_url)
        r = get(page_url)
        s = soup(r)

        for a in s.find_all("a", href=True):
            href = a["href"]
            label_text = a.get_text(strip=True).lower()
            # skip nav/gallery links that happen to contain an IO_ id
            if label_text in ("view gallery", "gallery", "download", ""):
                continue
            m = re.search(r"(IO_[0-9a-f\-]+)", href)
            if m:
                io_id = m.group(1)
                if io_id not in seen:
                    seen.add(io_id)
                    records.append((a.get_text(strip=True) or io_id, io_id))

        # Next page within this station
        curr_match = re.search(r"pg=(\d+)", page_url)
        curr = int(curr_match.group(1)) if curr_match else 1
        page_url = None
        for a in s.find_all("a", href=True):
            href = a["href"]
            if station_url.split("?")[0].rstrip("/") in href and "pg=" in href:
                next_pg_match = re.search(r"pg=(\d+)", href)
                if next_pg_match:
                    nxt = int(next_pg_match.group(1))
                    if nxt > curr:
                        page_url = href
                        curr = nxt

    return records


# ── Step 3: download one record ───────────────────────────────────────────────

def ext_from_magic(data: bytes) -> str:
    if data[:4] == b"%PDF":       return ".pdf"
    if data[:2] == b"\xff\xd8":   return ".jpg"
    if data[:4] == b"\x89PNG":    return ".png"
    if data[:2] in (b"II", b"MM"): return ".tif"
    return ".bin"

def download_record(io_id: str, label: str, dest: Path) -> bool:
    fname_base = safe(label) or safe(io_id)
    url = f"{DL_BASE}/{io_id}"

    # Check if already downloaded (any extension)
    existing = list(dest.glob(f"{fname_base}.*"))
    if existing:
        log.info("    skip (exists): %s", existing[0].name)
        return True

    try:
        resp = SESSION.get(url, timeout=TIMEOUT, stream=True)
        if resp.status_code != 200:
            log.warning("    HTTP %s for %s", resp.status_code, io_id)
            return False

        chunks = []
        for chunk in resp.iter_content(65536):
            chunks.append(chunk)
        data = b"".join(chunks)

        ext   = ext_from_magic(data)
        fpath = dest / f"{fname_base}{ext}"
        fpath.write_bytes(data)
        log.info("    saved: %s  (%d KB)", fpath.name, len(data) // 1024)
        time.sleep(DELAY)
        return True

    except requests.RequestException as exc:
        log.error("    error downloading %s: %s", io_id, exc)
        return False


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    log.info("=== Ghana climate records scraper ===")
    log.info("Output: %s", OUT_DIR)

    stations = collect_stations()
    log.info("Found %d station collections", len(stations))

    total_ok = 0
    total_fail = 0

    for name, url in stations:
        dest = OUT_DIR / safe(name)
        dest.mkdir(parents=True, exist_ok=True)
        log.info("[station] %s", name)

        try:
            records = collect_records(url)
        except Exception as exc:
            log.error("  Failed to list records for %s: %s", name, exc)
            continue

        log.info("  %d records", len(records))
        for label, io_id in records:
            ok = download_record(io_id, label, dest)
            if ok:
                total_ok += 1
            else:
                total_fail += 1

    log.info("=== Done: %d downloaded, %d failed ===", total_ok, total_fail)
    log.info("Files at: %s", OUT_DIR)


if __name__ == "__main__":
    main()
