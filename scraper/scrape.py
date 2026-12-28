#!/usr/bin/env python3
"""Scrape xHamster catalogs into static JSON files under data/.

Data layout (committed by the GitHub Actions workflow):
  data/catalogs.json         list of catalogs: id, name, url, count
  data/catalog/<id>.json     one catalog: {id, name, items: [...]}
  data/index.json            item id -> {p: pageURL, c: [catalog ids]}
  data/search/<site>.json    unique videos for title search: {site, items: [...]}

Every catalog fetches page 1 and page 2 of its listing. Video pages are NOT
fetched here. Streams are resolved later, only for the title the user clicks.
"""

from __future__ import annotations

import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

SITE = "https://xhamster.com"
HOME_URL = f"{SITE}/"
CATEGORIES_URL = f"{SITE}/categories"
PAGES_PER_CATALOG = 2
MAX_WORKERS = 4
TIMEOUT = 25

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CATALOG_DIR = DATA / "catalog"
SEARCH_DIR = DATA / "search"
SITE_PREFIX = "xh"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BASE_HEADERS = {
    "User-Agent": UA,
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml",
}


def make_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=1.5,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers.update(BASE_HEADERS)
    return session


SESSION = make_session()


def log(message: str) -> None:
    print(message, flush=True)


def fetch_html(url: str) -> str:
    response = SESSION.get(url, timeout=TIMEOUT)
    response.raise_for_status()
    text = response.text
    if "window.initials" not in text:
        raise RuntimeError(f"unexpected page (blocked or changed?): {url}")
    return text


def extract_initials(html: str) -> dict:
    """Parse the `window.initials = {...}` JSON blob embedded in the page."""
    match = re.search(r"window\.initials\s*=\s*", html)
    if not match:
        raise RuntimeError("window.initials not found")
    start = match.end()
    depth = 0
    in_string = False
    escaped = False
    end = None
    for index in range(start, len(html)):
        char = html[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "{[":
            depth += 1
        elif char in "}]":
            depth -= 1
            if depth == 0:
                end = index + 1
                break
    if end is None:
        raise RuntimeError("window.initials is incomplete")
    return json.loads(html[start:end])


def find_video_lists(node, found=None):
    """Yield every list stored under a `videoThumbProps` key."""
    if found is None:
        found = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "videoThumbProps" and isinstance(value, list):
                found.append(value)
            else:
                find_video_lists(value, found)
    elif isinstance(node, list):
        for value in node:
            find_video_lists(value, found)
    return found


def pick_video_list(initials: dict) -> list:
    """Pick the largest list of video thumbs (pages also contain small side lists)."""
    candidates = [
        items
        for items in find_video_lists(initials)
        if items and isinstance(items[0], dict) and "pageURL" in items[0]
    ]
    if not candidates:
        return []
    return max(candidates, key=len)


def clean_item(raw: dict) -> dict | None:
    """Convert a site video thumb to the stored item shape."""
    if not isinstance(raw, dict):
        return None
    video_type = raw.get("videoType")
    if video_type and video_type != "video":
        return None
    page_url = raw.get("pageURL") or ""
    title = (raw.get("title") or "").strip()
    video_id = raw.get("id")
    if not isinstance(video_id, int) or "/videos/" not in page_url or not title:
        return None

    image = raw.get("imageURL") or raw.get("thumbURL") or ""
    poster = raw.get("thumbURL") or raw.get("imageURL") or ""
    landing = raw.get("landing") or {}
    uploader = landing.get("name") if isinstance(landing, dict) else None

    return {
        "id": f"xh-video-{video_id}",
        "title": title,
        "poster": poster,
        "background": image,
        "duration": int(raw.get("duration") or 0),
        "views": int(raw.get("views") or 0),
        "created": int(raw.get("created") or 0),
        "uploader": uploader or "",
        "pageURL": page_url,
    }


def slug_from_url(url: str) -> str:
    slug = url.rstrip("/").rsplit("/", 1)[-1].lower()
    return re.sub(r"[^a-z0-9]+", "-", slug).strip("-")


def catalog_id_for(url: str, slug: str) -> str:
    if url.rstrip("/") == SITE:
        return "xh-home"
    if "/categories/" in url:
        return f"xh-cat-{slug}"
    if "/tags/" in url:
        return f"xh-tag-{slug}"
    return f"xh-{slug}"


def page_urls(catalog_url: str) -> list[str]:
    """Page 1..N URLs for a listing. Category pages use /2, home uses /2 too."""
    base = catalog_url.rstrip("/")
    if not base:
        base = SITE
    urls = [catalog_url]
    for page in range(2, PAGES_PER_CATALOG + 1):
        if base == SITE:
            urls.append(f"{SITE}/{page}")
        else:
            urls.append(f"{base}/{page}")
    return urls


def get_trending_catalogs() -> list[dict]:
    """Catalogs = the 'trending' categories on xhamster.com/categories."""
    initials = extract_initials(fetch_html(CATEGORIES_URL))
    try:
        items = initials["layoutPage"]["popular"]["trending"]["items"]
    except (KeyError, TypeError) as error:
        raise RuntimeError("trending section not found on categories page") from error

    catalogs = []
    seen = set()
    for item in items:
        name = (item.get("name") or "").strip()
        url = (item.get("url") or "").strip()
        if not name or not url.startswith("http"):
            continue
        slug = slug_from_url(url)
        catalog_id = catalog_id_for(url, slug)
        if not slug or catalog_id in seen:
            continue
        seen.add(catalog_id)
        catalogs.append({"id": catalog_id, "name": name, "url": url})
    if not catalogs:
        raise RuntimeError("no trending categories found")
    return catalogs


def fetch_listing(page_url: str) -> list[dict]:
    initials = extract_initials(fetch_html(page_url))
    videos = pick_video_list(initials)
    items = []
    for raw in videos:
        item = clean_item(raw)
        if item:
            items.append(item)
    return items


def write_if_changed(path: Path, obj) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.write_text(text, encoding="utf-8")
    return True


def main() -> int:
    catalogs = [{"id": "xh-home", "name": "Home", "url": HOME_URL}]
    catalogs += get_trending_catalogs()

    # Fetch every listing page (2 per catalog) in a small thread pool.
    jobs = []
    for catalog in catalogs:
        for page_url in page_urls(catalog["url"]):
            jobs.append((catalog["id"], page_url))

    results: dict[tuple[str, str], list[dict]] = {}
    failures = 0

    def run(job):
        catalog_id, page_url = job
        try:
            return job, fetch_listing(page_url), None
        except Exception as error:  # keep going; one bad page must not kill the run
            return job, None, str(error)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        for job, items, error in pool.map(run, jobs):
            if error:
                failures += 1
                log(f"WARN {job[0]} {job[1]} -> {error}")
            else:
                results[job] = items

    # Merge pages per catalog, keep site order, drop duplicates.
    merged: dict[str, list[dict]] = {}
    for catalog in catalogs:
        items: list[dict] = []
        seen: set[str] = set()
        for page_url in page_urls(catalog["url"]):
            for item in results.get((catalog["id"], page_url), []):
                if item["id"] in seen:
                    continue
                seen.add(item["id"])
                items.append(item)
        merged[catalog["id"]] = items

    # If every fetch failed, leave the old data alone and fail the run.
    if failures == len(jobs):
        log("ERROR all listing pages failed")
        return 1

    output_catalogs = []
    index_items: dict[str, dict] = {}
    search_items: dict[str, dict] = {}
    kept_ids: set[str] = set()

    for catalog in catalogs:
        items = merged[catalog["id"]]
        target = CATALOG_DIR / f"{catalog['id']}.json"
        if not items:
            if target.exists():
                # Keep the previous copy so a hiccup does not empty the catalog.
                log(f"WARN {catalog['id']}: no items, keeping previous file")
                items = json.loads(target.read_text(encoding="utf-8"))["items"]
            else:
                log(f"WARN {catalog['id']}: no items, skipped")
                continue
        write_if_changed(target, {"id": catalog["id"], "name": catalog["name"], "items": items})
        kept_ids.add(catalog["id"])
        output_catalogs.append(
            {
                "id": catalog["id"],
                "name": catalog["name"],
                "url": catalog["url"],
                "count": len(items),
            }
        )
        for item in items:
            entry = index_items.setdefault(item["id"], {"p": item["pageURL"], "c": []})
            if catalog["id"] not in entry["c"]:
                entry["c"].append(catalog["id"])
            search_items.setdefault(item["id"], item)

    # Remove catalog files that are no longer listed.
    if CATALOG_DIR.exists():
        for stale in CATALOG_DIR.glob("*.json"):
            if stale.stem not in kept_ids:
                stale.unlink()
                log(f"removed stale catalog {stale.name}")

    write_if_changed(DATA / "catalogs.json", output_catalogs)
    write_if_changed(DATA / "index.json", {"items": index_items})
    write_if_changed(
        SEARCH_DIR / f"{SITE_PREFIX}.json",
        {"site": SITE, "items": list(search_items.values())},
    )

    total = sum(c["count"] for c in output_catalogs)
    log(
        f"OK {len(output_catalogs)} catalogs, {total} catalog entries, "
        f"{len(index_items)} unique videos, {failures} failed page(s)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
