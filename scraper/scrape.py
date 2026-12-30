#!/usr/bin/env python3
"""Scrape xHamster catalogs into static JSON files under data/.

Data layout (committed by the GitHub Actions workflow):
  data/catalogs.json              list of catalogs: id, name, url, count
  data/catalog/<id>.json          one catalog: {id, name, items: [...]}
  data/meta/<site>/<bucket>.json  shard of: item id -> {p: pageURL, c: [catalog ids]}
  data/search/<site>/<key>.json   shard of unique videos for title search

The meta shards are keyed by the last two digits of the item id. The search
shards are keyed by the first two letters of each title word (common stop
words are skipped). Each search row is [video number, title, poster]. So one
search or play request reads only a small file.

Catalogs = every category on xhamster.com/categories, with the trending
categories first. There is no page limit: every run refreshes page 1 and 2 of
every catalog and then keeps crawling the older pages (page 3, 4, ...) until
the last page of each category. A small state file (data/crawl-state.json)
remembers the next page of each catalog, so a later run continues where the
last one stopped. New items are added to the saved catalog and old items are
kept, so a catalog holds every video the site listed in that category. A video
with several tags stays in every category catalog it was listed in.
Video pages are NOT fetched here. Streams are resolved later, only for the
title the user clicks.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

SITE = "https://xhamster.com"
HOME_URL = f"{SITE}/"
CATEGORIES_URL = f"{SITE}/categories"
# Newest pages refreshed on every run (keeps the top of every catalog fresh).
FRESH_PAGES = 2
# Seconds one run may spend on the older pages (page 3 and up).
CRAWL_BUDGET_S = int(os.environ.get("CRAWL_BUDGET_SECONDS", "660"))
# Older pages fetched per run for each catalog (keeps one run and one commit
# small; the next run continues at the next page).
CRAWL_MAX_ROUNDS = int(os.environ.get("CRAWL_MAX_ROUNDS", "1"))
# Max videos kept in one catalog. xHamster categories have up to 36,000 pages;
# storing all of them in the GitHub repo would exceed the repository size limit.
CATALOG_MAX_ITEMS = int(os.environ.get("CATALOG_MAX_ITEMS", "240"))
MAX_WORKERS = 8
TIMEOUT = 25

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
CRAWL_STATE = DATA / "crawl-state.json"
CATALOG_DIR = DATA / "catalog"
META_DIR = DATA / "meta"
SEARCH_DIR = DATA / "search"
SITE_PREFIX = "xh"
SEARCH_KEY_LEN = 2
# Must stay the same as STOP_WORDS in worker/src/index.js.
STOP_WORDS = frozenset(
    "the a an and or of in on at to for with from by as is are was were be been "
    "being it its this that these those he she his her him they them their we our "
    "you your i me my not no but so if then than too very just can will do does "
    "did have has had what when where who how all any out up down off over under into".split()
)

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
        "views": round_views(int(raw.get("views") or 0)),
        "created": int(raw.get("created") or 0),
        "uploader": uploader or "",
        "pageURL": page_url,
    }


def round_views(views: int) -> int:
    """Keep 3 significant digits. Keeps the shown count stable between scrapes
    so the data files do not change on every run just because views tick up."""
    if views < 1000:
        return views
    magnitude = 10 ** (len(str(views)) - 3)
    return int(round(views / magnitude) * magnitude)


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


def saved_category_catalogs() -> list[dict]:
    """Category catalogs from the last good run (data/catalogs.json)."""
    try:
        saved = json.loads((DATA / "catalogs.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    catalogs = []
    for entry in saved:
        if not isinstance(entry, dict):
            continue
        catalog_id, name, url = entry.get("id"), entry.get("name"), entry.get("url")
        if catalog_id and catalog_id != "xh-home" and name and url:
            catalogs.append({"id": catalog_id, "name": name, "url": url})
    return catalogs


def get_category_catalogs() -> list[dict]:
    """Catalogs = every category on xhamster.com/categories, trending first."""
    # xHamster sometimes answers a datacenter IP (for example a GitHub runner)
    # with a block page that still contains window.initials but no categories.
    # Try a few times before giving up.
    popular: dict = {}
    trending: list = []
    for attempt in range(1, 4):
        try:
            html = fetch_html(CATEGORIES_URL)
        except Exception as error:
            log(f"WARN categories page fetch failed (attempt {attempt}/3): {error}")
            html = ""
        initials = extract_initials(html) if html else {}
        layout = initials.get("layoutPage") or {}
        popular = layout.get("popular") or {}
        trending = (popular.get("trending") or {}).get("items") or []
        if trending:
            break
        log(
            f"WARN categories page without trending section (attempt {attempt}/3): "
            f"html bytes={len(html)}, geo-blocked={'video-geo-blocked' in html}"
        )
        if attempt < 3:
            time.sleep(15)
    if not trending:
        # A block page must not stop the run: reuse the category list from the
        # last good run (data/catalogs.json in the checkout). The listing pages
        # then refresh what they can, and each catalog keeps its old file when
        # its pages fail.
        saved = saved_category_catalogs()
        if saved:
            log(f"WARN categories page unusable, using {len(saved)} category URLs from the last run")
            return saved
        raise RuntimeError("trending section not found on categories page")

    groups = [trending]
    for group in popular.get("assignable") or []:
        if isinstance(group, dict) and isinstance(group.get("items"), list):
            groups.append(group["items"])

    catalogs = []
    seen = set()
    for items in groups:
        for item in items:
            if not isinstance(item, dict):
                continue
            name = (item.get("name") or "").strip()
            url = (item.get("url") or "").strip().rstrip("/")
            # Only real category pages: /categories/<slug>. Skip /categories/x/vr etc.
            if not name or not url.startswith(f"{SITE}/categories/"):
                continue
            if url.count("/") != 4:
                continue
            slug = slug_from_url(url)
            catalog_id = catalog_id_for(url, slug)
            if not slug or catalog_id in seen:
                continue
            seen.add(catalog_id)
            catalogs.append({"id": catalog_id, "name": name, "url": url})
    if not catalogs:
        raise RuntimeError("no categories found")
    return catalogs


def listing_from_html(html: str) -> list[dict]:
    initials = extract_initials(html)
    videos = pick_video_list(initials)
    items = []
    for raw in videos:
        item = clean_item(raw)
        if item:
            items.append(item)
    return items


def fetch_listing(page_url: str) -> list[dict]:
    return listing_from_html(fetch_html(page_url))


def write_if_changed(path: Path, obj) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.write_text(text, encoding="utf-8")
    return True


def write_shards(directory: Path, shards: dict, wrap) -> int:
    """Write one JSON file per shard and delete shard files no longer used."""
    directory.mkdir(parents=True, exist_ok=True)
    names = set()
    written = 0
    for key, value in shards.items():
        name = f"{key}.json"
        names.add(name)
        if write_if_changed(directory / name, wrap(value)):
            written += 1
    for stale in directory.glob("*.json"):
        if stale.name not in names:
            stale.unlink()
            log(f"removed stale shard {stale.parent.name}/{stale.name}")
    return written


def meta_bucket(item_id: str) -> str:
    """Bucket for the meta shard: the last two digits of the item id."""
    match = re.search(r"(\d{2})$", item_id)
    return match.group(1) if match else "xx"


def meta_snapshot(item: dict) -> dict:
    """Compact item fields, used when the title is no longer in any catalog."""
    return {
        "t": item.get("title") or "",
        "o": item.get("poster") or "",
        "b": item.get("background") or "",
        "d": item.get("created") or 0,
        "r": item.get("duration") or 0,
        "v": item.get("views") or 0,
        "u": item.get("uploader") or "",
    }


def search_keys(title: str) -> set[str]:
    """Search shard keys for a title: first two letters of each content word."""
    words = re.split(r"[^a-z0-9]+", (title or "").lower())
    return {
        word[:SEARCH_KEY_LEN]
        for word in words
        if len(word) >= SEARCH_KEY_LEN and word not in STOP_WORDS
    }


def search_row(item: dict) -> list:
    """Compact search row: [video number, title, poster]."""
    number = item["id"].rsplit("-", 1)[-1]
    try:
        number = int(number)
    except ValueError:
        pass
    return [number, item["title"], item.get("poster") or ""]


def page_url(catalog: dict, page: int) -> str:
    """URL of one listing page (1 = the catalog URL itself)."""
    if page <= 1:
        return catalog["url"]
    base = catalog["url"].rstrip("/")
    if not base or base == SITE:
        return f"{SITE}/{page}"
    return f"{base}/{page}"


def last_page_number(html: str) -> int:
    """Highest page number the listing pager shows (1 when none)."""
    match = re.search(r'"lastPageNumber":(\d+)', html)
    return int(match.group(1)) if match else 1


def load_crawl_state() -> dict:
    try:
        state = json.loads(CRAWL_STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"next": {}, "last": {}}
    if not isinstance(state, dict):
        return {"next": {}, "last": {}}
    return {
        "next": state.get("next") if isinstance(state.get("next"), dict) else {},
        "last": state.get("last") if isinstance(state.get("last"), dict) else {},
    }


def main() -> int:
    started = time.time()
    deadline = started + CRAWL_BUDGET_S
    catalogs = [{"id": "xh-home", "name": "Home", "url": HOME_URL}]
    catalogs += get_category_catalogs()

    # Home stays first; the genre catalogs are alphabetical.
    catalogs = catalogs[:1] + sorted(
        catalogs[1:], key=lambda entry: (entry["name"].casefold(), entry["id"])
    )
    by_id = {catalog["id"]: catalog for catalog in catalogs}

    state = load_crawl_state()
    next_page = {cid: state["next"].get(cid, FRESH_PAGES + 1) for cid in by_id}
    last_page = {cid: state["last"].get(cid, 0) for cid in by_id}
    failures = 0

    def run(job):
        catalog_id, page_url_ = job
        try:
            return job, fetch_html(page_url_), None
        except Exception as error:  # noqa: BLE001
            return job, None, error

    # ---- 1. Fresh pages (1..FRESH_PAGES) of every catalog.
    fresh_jobs = [
        (catalog["id"], page_url(catalog, page))
        for catalog in catalogs
        for page in range(1, FRESH_PAGES + 1)
    ]
    fresh_items: dict[str, list[dict]] = {}
    fresh_pages_ok: dict[str, int] = {}
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        results = list(pool.map(run, fresh_jobs))
    for (catalog_id, url), html, error in results:
        if error is not None:
            failures += 1
            log(f"WARN {catalog_id} {url} -> {error}")
            continue
        fresh_pages_ok[catalog_id] = fresh_pages_ok.get(catalog_id, 0) + 1
        if url == page_url(by_id[catalog_id], 1):
            found_last = last_page_number(html)
            if found_last > 1:
                last_page[catalog_id] = max(last_page.get(catalog_id, 0), found_last)
        bucket = fresh_items.setdefault(catalog_id, [])
        seen = {item["id"] for item in bucket}
        for item in listing_from_html(html):
            if item["id"] in seen:
                continue
            seen.add(item["id"])
            bucket.append(item)

    # ---- 2. Older pages (page 3 and up), one page per round for every open
    # catalog, until all catalogs are done or the time budget is used up.
    deep_items: dict[str, list[dict]] = {}
    deep_seen: dict[str, set] = {}
    prev_page_ids: dict[str, set] = {}
    failed_this_run: set[str] = set()
    rounds = 0

    while time.time() < deadline and rounds < CRAWL_MAX_ROUNDS:
        jobs = []
        for catalog in catalogs:
            catalog_id = catalog["id"]
            if catalog_id in failed_this_run:
                continue
            nxt = next_page[catalog_id]
            if nxt == -1:
                continue
            if last_page.get(catalog_id) and nxt > last_page[catalog_id]:
                next_page[catalog_id] = -1
                continue
            jobs.append((catalog_id, page_url(catalog, nxt)))
        if not jobs:
            break
        rounds += 1
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            results = list(pool.map(run, jobs))
        for (catalog_id, url), html, error in results:
            page_no = next_page[catalog_id]
            if error is not None:
                message = str(error)
                if "404" in message or "410" in message:
                    next_page[catalog_id] = -1
                    log(f"crawl {catalog_id}: end of catalog before page {page_no}")
                else:
                    failures += 1
                    failed_this_run.add(catalog_id)
                    log(f"WARN {catalog_id} {url} -> {error}")
                continue
            items = listing_from_html(html)
            ids = {item["id"] for item in items}
            # Empty page, or the same page again (the pager clamps at the end).
            if not items or ids == prev_page_ids.get(catalog_id):
                next_page[catalog_id] = -1
                log(f"crawl {catalog_id}: end of catalog at page {page_no}")
                continue
            prev_page_ids[catalog_id] = ids
            seen = deep_seen.setdefault(catalog_id, set())
            target = deep_items.setdefault(catalog_id, [])
            added = 0
            for item in items:
                if item["id"] in seen:
                    continue
                seen.add(item["id"])
                target.append(item)
                added += 1
            next_page[catalog_id] = page_no + 1
            if last_page.get(catalog_id) and page_no >= last_page[catalog_id]:
                next_page[catalog_id] = -1
            if added:
                log(f"crawl {catalog_id}: page {page_no} +{added} videos")
        if time.time() >= deadline:
            break

    log(f"crawl rounds this run: {rounds}, used {int(time.time() - started)}s")

    # ---- 3. Merge: fresh pages first, then the saved catalog, then the new
    # older pages. Nothing is dropped: a video with several tags stays in every
    # category catalog it was listed in.
    output_catalogs = []
    meta_shards: dict[str, dict[str, dict]] = {}
    search_items: dict[str, dict] = {}
    kept_ids: set[str] = set()

    for catalog in catalogs:
        catalog_id = catalog["id"]
        target = CATALOG_DIR / f"{catalog_id}.json"
        old_items: list[dict] = []
        if target.exists():
            try:
                old_items = json.loads(target.read_text(encoding="utf-8")).get("items") or []
            except (OSError, ValueError):
                old_items = []
        fresh = fresh_items.get(catalog_id, [])
        if not fresh_pages_ok.get(catalog_id) and old_items:
            # Every fresh page failed: keep the previous catalog file untouched.
            log(f"WARN {catalog_id}: no fresh data, keeping previous file")
            items = old_items
        else:
            by_item = {}
            items = []
            for item in fresh + old_items + deep_items.get(catalog_id, []):
                if item["id"] in by_item:
                    continue
                by_item[item["id"]] = item
                items.append(item)
        if not items:
            continue
        if len(items) >= CATALOG_MAX_ITEMS:
            items = items[:CATALOG_MAX_ITEMS]
            next_page[catalog["id"]] = -1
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
        fresh_ids = {item["id"] for item in fresh}
        for item in items:
            bucket = meta_shards.setdefault(meta_bucket(item["id"]), {})
            entry = bucket.setdefault(item["id"], {"p": item["pageURL"], "c": []})
            if catalog["id"] not in entry["c"]:
                entry["c"].append(catalog["id"])
            # Snapshot and search row only for the current listing pages: the
            # older crawled pages stay in the catalog with id, page URL and
            # catalog ids only, so the repository stays small.
            if item["id"] in fresh_ids:
                if "t" not in entry:
                    entry.update(meta_snapshot(item))
                search_items.setdefault(item["id"], item)

    # Keep meta entries of titles that left the listing pages after the viewer
    # loaded them, so their details and stream lookup still work.
    previous_meta_dir = META_DIR / SITE_PREFIX
    if previous_meta_dir.exists():
        for path in sorted(previous_meta_dir.glob("*.json")):
            try:
                previous = json.loads(path.read_text(encoding="utf-8")).get("items") or {}
            except (OSError, ValueError):
                continue
            bucket = meta_shards.setdefault(path.stem, {})
            for item_id, entry in previous.items():
                bucket.setdefault(item_id, entry)

    # Remove catalog files that are no longer listed.
    if CATALOG_DIR.exists():
        for stale in CATALOG_DIR.glob("*.json"):
            if stale.stem not in kept_ids:
                stale.unlink()
                log(f"removed stale catalog {stale.name}")

    search_shards: dict[str, list[list]] = {}
    for item in search_items.values():
        row = search_row(item)
        for key in search_keys(item.get("title") or ""):
            search_shards.setdefault(key, []).append(row)
    for rows in search_shards.values():
        rows.sort(key=lambda row: (str(row[0]), row[1]))

    meta_shards = {
        key: dict(sorted(items.items())) for key, items in sorted(meta_shards.items())
    }

    write_if_changed(DATA / "catalogs.json", output_catalogs)
    write_shards(META_DIR / SITE_PREFIX, meta_shards, lambda items: {"items": items})
    write_shards(SEARCH_DIR / SITE_PREFIX, search_shards, lambda items: {"items": items})

    # Save the crawl state so the next run continues at the next page.
    write_if_changed(
        CRAWL_STATE,
        {
            "next": {cid: next_page.get(cid, FRESH_PAGES + 1) for cid in by_id},
            "last": {cid: last_page.get(cid, 0) for cid in by_id},
        },
    )

    # The old single-file layout is no longer read by the Worker.
    for legacy in (DATA / "index.json", SEARCH_DIR / f"{SITE_PREFIX}.json"):
        if legacy.exists():
            legacy.unlink()
            log(f"removed old file {legacy.relative_to(DATA)}")

    total = sum(c["count"] for c in output_catalogs)
    biggest = max((len(v) for v in search_shards.values()), default=0)
    log(
        f"OK {len(output_catalogs)} catalogs, {total} catalog entries, "
        f"{len(search_items)} unique videos, {len(search_shards)} search shards "
        f"(largest {biggest} items), {failures} failed page(s)"
    )
    return 0

if __name__ == "__main__":
    sys.exit(main())
