// xHamster addon for Nuvio (Stremio addon protocol).
// Catalog + meta data comes from the JSON files the GitHub Actions scraper
// commits under data/. Streams are resolved live, for the clicked title only.

const PAGE_UA =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 " +
  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";

const DATA_CACHE_MS = 120000; // in-isolate cache for data/*.json
const MAX_ITEMS_PER_RESPONSE = 200;
const SEARCH_PAGE_SIZE = 60;
const ID_RE = /^xh-video-\d+$/;
const CATALOG_ID_RE = /^xh-[a-z0-9-]+$/;
const SEARCH_CATALOG_RE = /^([a-z0-9]+)-search$/;
const ID_PARTS_RE = /^([a-z0-9]+)-video-(\d+)$/;
const SEARCH_KEY_LEN = 2;
// Must stay the same as STOP_WORDS in scraper/scrape.py.
const STOP_WORDS = new Set(
  (
    "the a an and or of in on at to for with from by as is are was were be been " +
    "being it its this that these those he she his her him they them their we our " +
    "you your i me my not no but so if then than too very just can will do does " +
    "did have has had what when where who how all any out up down off over under into"
  ).split(" ")
);

// Used for the manifest when GitHub raw is unreachable, so the addon still loads.
const FALLBACK_CATALOGS = [
  ["xh-home", "Home"],
  ["xh-cat-amateur", "Amateur"],
  ["xh-cat-mature", "Mature"],
  ["xh-cat-homemade", "Homemade"],
  ["xh-cat-anal", "Anal"],
  ["xh-cat-bbw", "BBW"],
  ["xh-cat-american", "American"],
  ["xh-cat-granny", "Granny"],
  ["xh-cat-milf", "MILF"],
  ["xh-cat-mom", "Mom"],
  ["xh-cat-asian", "Asian"],
  ["xh-cat-lesbian", "Lesbian"],
  ["xh-cat-creampie", "Creampie"],
];

// One search catalog per site. Nuvio's search screen sends
// /catalog/movie/<id>/search=<query>.json to each of these.
const SEARCH_CATALOGS = [
  {
    type: "movie",
    id: "xh-search",
    name: "Search",
    extra: [{ name: "search", isRequired: true }, { name: "skip" }],
  },
];

const dataCache = new Map();

export default {
  async fetch(request, env) {
    try {
      if (request.method === "OPTIONS") {
        return new Response(null, { status: 204, headers: corsHeaders() });
      }
      if (request.method !== "GET" && request.method !== "HEAD") {
        return json({ error: "method not allowed" }, 405);
      }

      const url = new URL(request.url);
      const segments = url.pathname
        .split("/")
        .filter(Boolean)
        .map(safeDecode);

      if (segments.length === 0) {
        return text("xHamster addon for Nuvio. Manifest: /manifest.json\n");
      }
      if (segments.length === 1 && stripJson(segments[0]) === "manifest") {
        return handleManifest(env);
      }
      if (segments[0] === "catalog" && segments[1] === "movie" && segments[2]) {
        const catalogId = stripJson(segments[2]);
        const extra = segments[3] ? stripJson(segments[3]) : "";
        return handleCatalog(env, catalogId, extra);
      }
      if (segments[0] === "meta" && segments[1] === "movie" && segments[2]) {
        return handleMeta(env, stripJson(segments[2]));
      }
      if (segments[0] === "stream" && segments[1] === "movie" && segments[2]) {
        return handleStream(env, stripJson(segments[2]), url.searchParams.has("debug"));
      }
      if (segments.length === 1 && segments[0] === "debug-read") {
        return debugRead(env, url.searchParams.get("url") || "");
      }
      return json({ error: "not found" }, 404);
    } catch (error) {
      return json({ error: "internal error", detail: String((error && error.message) || error) }, 500);
    }
  },

  // Cron trigger (see [triggers] in wrangler.toml): start the GitHub Actions
  // scrape. GitHub's built-in schedule did not fire for this repository.
  async scheduled(event, env, ctx) {
    ctx.waitUntil(dispatchScrape(env));
  },
};

// Ask GitHub to run .github/workflows/scrape.yml on the data branch.
// Uses the Worker secret GH_DISPATCH_TOKEN (fine-grained GitHub token with
// "Actions: read and write" on this repository). Without the secret this is a
// no-op, so a missing secret never breaks the addon.
async function dispatchScrape(env) {
  if (!env.GH_DISPATCH_TOKEN || !env.GH_REPO) return;
  try {
    await fetch(
      `https://api.github.com/repos/${env.GH_REPO}/actions/workflows/scrape.yml/dispatches`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${env.GH_DISPATCH_TOKEN}`,
          Accept: "application/vnd.github+json",
          "User-Agent": "xhamster-nuvio-addon",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ ref: env.GH_BRANCH || "main" }),
      }
    );
  } catch {
    // Next cron tick tries again.
  }
}

// ---------------------------------------------------------------- handlers

async function handleManifest(env) {
  const catalogs = await getCatalogs(env);
  const manifest = {
    id: "community.xhamster.catalogs",
    version: "1.1.0",
    name: "xHamster",
    description: "xHamster catalogs by trending category, plus title search, with video sources in each available quality.",
    types: ["movie"],
    idPrefixes: ["xh-video-"],
    resources: [
      "catalog",
      { name: "meta", types: ["movie"], idPrefixes: ["xh-video-"] },
      { name: "stream", types: ["movie"], idPrefixes: ["xh-video-"] },
    ],
    catalogs: [
      ...catalogs.map((catalog) => ({
        type: "movie",
        id: catalog.id,
        name: catalog.name,
        extra: [{ name: "skip" }],
      })),
      ...SEARCH_CATALOGS,
    ],
  };
  return json(manifest, 200, 300);
}

async function handleCatalog(env, catalogId, extra) {
  if (!CATALOG_ID_RE.test(catalogId)) return json({ metas: [] }, 200, 0);
  const searchMatch = catalogId.match(SEARCH_CATALOG_RE);
  if (searchMatch) return handleSearch(env, searchMatch[1], extra);

  const catalog = await getCatalog(env, catalogId);
  if (!catalog || !Array.isArray(catalog.items)) return json({ metas: [] }, 200, 30);

  const { skip } = parseExtras(extra);
  const items = catalog.items.slice(skip, skip + MAX_ITEMS_PER_RESPONSE);
  return json({ metas: items.map(toMeta) }, 200, 120);
}

// Search reads the title index shards the scraper builds from the catalog data
// (data/search/<site>/<key>.json). It never fetches pages from the site. A
// search reads only the shard for the first two letters of the first content
// word in the query. Each row is [video number, title, poster]. Streams are
// still resolved only when the user opens one result.
async function handleSearch(env, site, extra) {
  const { skip, search } = parseExtras(extra);
  const query = (search || "").trim();
  if (!query) return json({ metas: [] }, 200, 0);

  const allTokens = tokenize(query);
  const contentTokens = allTokens.filter(
    (token) => token.length >= SEARCH_KEY_LEN && !STOP_WORDS.has(token)
  );
  if (!contentTokens.length) return json({ metas: [] }, 200, 0);

  const key = contentTokens[0].slice(0, SEARCH_KEY_LEN);
  const data = await getSearchData(env, site, key);
  const rows = (data && Array.isArray(data.items) && data.items) || [];
  if (!rows.length) return json({ metas: [] }, 200, 60);

  // One regex pair per token: the token must start a word in the title. A
  // one-letter token only matches a whole one-letter word.
  const matchers = allTokens.map((token) => {
    const esc = escapeRegExp(token);
    const prefix = token.length >= 2 ? "" : "(?:[^a-z0-9]|$)";
    return {
      re: new RegExp(`(?:^|[^a-z0-9])${esc}${prefix}`),
      wholeRe: new RegExp(`(?:^|[^a-z0-9])${esc}(?:[^a-z0-9]|$)`),
    };
  });
  const wholeQuery = allTokens.join(" ");
  const scored = [];

  for (const row of rows) {
    const title = (row && row[1]) || "";
    if (!title) continue;
    const lower = title.toLowerCase();

    let score = 0;
    let matches = true;
    for (const { re, wholeRe } of matchers) {
      if (!re.test(lower)) {
        matches = false;
        break;
      }
      // A whole-word match ranks higher than a prefix match.
      score += wholeRe.test(lower) ? 3 : 1;
    }
    if (!matches) continue;

    if (lower === wholeQuery) score += 100;
    else if (lower.includes(wholeQuery)) score += 20;
    else if (lower.startsWith(wholeQuery)) score += 10;
    scored.push({ row, score });
  }

  scored.sort((a, b) => b.score - a.score);
  const metas = scored.slice(skip, skip + SEARCH_PAGE_SIZE).map(({ row }) => ({
    id: `${site}-video-${row[0]}`,
    type: "movie",
    name: row[1],
    poster: row[2] || undefined,
    posterShape: "landscape",
  }));
  return json({ metas }, 200, 60);
}

async function handleMeta(env, id) {
  if (!ID_RE.test(id)) return json({ error: "bad id" }, 400);
  const entry = await getIndexEntry(env, id);
  if (!entry || !entry.p) return json({ error: "not found" }, 404);

  let item = null;
  for (const catalogId of entry.c || []) {
    const catalog = await getCatalog(env, catalogId);
    const found = catalog && catalog.items && catalog.items.find((i) => i.id === id);
    if (found) {
      item = found;
      break;
    }
  }
  if (!item) return json({ error: "not found" }, 404);

  const catalogs = await getCatalogs(env);
  const names = new Map(catalogs.map((c) => [c.id, c.name]));
  const genres = (entry.c || []).map((cid) => names.get(cid)).filter(Boolean);

  const meta = {
    id,
    type: "movie",
    name: item.title,
    poster: item.poster || undefined,
    background: item.background || undefined,
    description: summaryText(item),
    releaseInfo: item.created ? String(yearOf(item.created)) : undefined,
    released: item.created ? isoDate(item.created) : undefined,
    runtime: item.duration ? runtimeText(item.duration) : undefined,
    genres: genres.length ? genres : undefined,
    links: item.pageURL
      ? [{ name: "Open on xHamster", category: "xHamster", url: item.pageURL }]
      : undefined,
  };
  return json({ meta }, 200, 300);
}

async function handleStream(env, id, debug) {
  if (!ID_RE.test(id)) return json({ streams: [] }, 200, 0);
  const entry = await getIndexEntry(env, id);
  if (!entry || !entry.p) return json({ streams: [] }, 200, 0);

  const page = await fetchVideoPage(entry.p, env, debug);
  if (!page) return json(debug ? { streams: [], _debug: { page: null } } : { streams: [] }, 200, 0);
  const { html, masterUrl } = page;

  const tVariants = Date.now();
  const variants = await getVariants(masterUrl);
  const debugInfo = debug ? Object.assign({}, page._debug || {}, { variantsMs: Date.now() - tVariants, count: variants.length }) : null;
  if (!variants.length) return json(debug ? { streams: [], _debug: debugInfo } : { streams: [] }, 200, 0);

  const pageTitle = extractTitle(html) || id;
  const streams = variants.map((variant) => ({
    name: "xHamster",
    title: `${variant.height}p · ${variant.codec}`,
    url: variant.url,
    behaviorHints: {
      bingeGroup: `xhamster-${variant.codec}-${variant.height}p`,
      filename: `${safeFileName(pageTitle)}.${variant.height}p.mp4`,
      proxyHeaders: {
        request: { Referer: "https://xhamster.com/", Origin: "https://xhamster.com" },
      },
    },
  }));
    if (debug) return json({ streams, _debug: debugInfo }, 200, 0);
  return json({ streams }, 200, 60);

}

// ------------------------------------------------------- stream resolution

// Temporary: report how each reader answers for one video page.
async function debugRead(env, pageUrl) {
  const key = (env && env.JINA_API_KEY) || "";
  const out = {
    key: {
      length: key.length,
      trimmedLength: key.trim().length,
      hasInnerSpace: /\s/.test(key.trim()),
      startsJina: key.trim().startsWith("jina_"),
    },
  };
  const t0 = Date.now();
  try {
    const r = await fetch(pageUrl, {
      headers: { "User-Agent": PAGE_UA, "Accept-Language": "en-US,en;q=0.9", Accept: "text/html,application/xhtml+xml", Referer: "https://xhamster.com/" },
    });
    const html = await r.text();
    out.direct = { ms: Date.now() - t0, status: r.status, bytes: html.length, master: !!extractMasterUrl(html) };
  } catch (e) {
    out.direct = { ms: Date.now() - t0, error: String((e && e.message) || e) };
  }
  const t1 = Date.now();
  try {
    const headers = {
      "X-Return-Format": "html",
      "X-Target-Selector": 'link[rel="preload"], meta[property="og:title"]',
      Accept: "text/html",
    };
    if (key) headers.Authorization = `Bearer ${key.trim()}`;
    const r = await fetch(`https://r.jina.ai/${pageUrl}`, { headers });
    const body = await r.text();
    const jinaMaster = extractMasterUrl(body);
    out.jina = { ms: Date.now() - t1, status: r.status, bytes: body.length, master: !!jinaMaster, head: body.slice(0, 200) };
    if (jinaMaster) {
      const t2 = Date.now();
      try {
        const variants = await getVariants(jinaMaster);
        out.variants = { ms: Date.now() - t2, count: variants.length };
      } catch (e) {
        out.variants = { ms: Date.now() - t2, error: String((e && e.message) || e) };
      }
    }
  } catch (e) {
    out.jina = { ms: Date.now() - t1, error: String((e && e.message) || e) };
  }
  return json(out, 200);
}

// Fetch the video page and find the master playlist URL.
// xHamster sometimes answers requests from Cloudflare Worker IPs (and its
// mirror domains) with 451/503, so there is a reader fallback besides the
// direct fetch. The stream files on xhcdn.com are not blocked and are fetched
// by the Worker as usual.
async function fetchVideoPage(pageUrl, env, debug) {
  const apiKey = (env && env.JINA_API_KEY) || "";
  if (apiKey) {
    // Use whichever answers first: the direct read (fast where xHamster does
    // not block the Worker IP) or r.jina.ai (about 1 s, works from anywhere).
    const start = Date.now();
    const marks = {};
    const mark = (name) => (value) => {
      marks[name] = Date.now() - start;
      return value;
    };
    const page = await firstPage([
      fetchDirectPage(pageUrl).then(mark("direct")),
      // r.jina.ai is normally fast, but it sometimes hangs for 15-20 s. Start a
      // second attempt when the first one is still pending after 2.5 s; the
      // first useful page wins.
      hedge(() => fetchJinaPage(pageUrl, apiKey), 2500).then(mark("jina")),
    ]);
    if (page && debug) page._debug = Object.assign({ path: "race" }, marks);
    return page;
  }
  const direct = await fetchDirectPage(pageUrl);
  if (direct) return direct;

  // No Jina key: r.jina.ai refuses anonymous requests from Cloudflare IPs, so
  // the last resort is api.microlink.io. It is slow (about 10-20 s) and its
  // free quota is shared across Cloudflare's IPs, so it often fails.
  return await fetchMicrolinkPage(pageUrl);
}

// Call fn() now. If it is still pending after delayMs, call fn() again and
// resolve with the first useful value (not null). Resolves null when every
// started attempt has failed.
function hedge(fn, delayMs) {
  return new Promise((resolve) => {
    let pendingAttempts = 0;
    let settled = false;
    let timer = null;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      resolve(value);
    };
    const start = () => {
      pendingAttempts += 1;
      fn().then(
        (value) => {
          pendingAttempts -= 1;
          if (value) finish(value);
          else if (pendingAttempts === 0) finish(null);
        },
        () => {
          pendingAttempts -= 1;
          if (pendingAttempts === 0) finish(null);
        }
      );
    };
    timer = setTimeout(() => {
      if (!settled) start();
    }, delayMs);
    start();
  });
}

// Resolve with the first promise that returns a useful page (not null).
function firstPage(promises) {
  return new Promise((resolve) => {
    let pending = promises.length;
    if (!pending) {
      resolve(null);
      return;
    }
    for (const promise of promises) {
      const settle = (value) => {
        if (value) {
          resolve(value);
          return;
        }
        pending -= 1;
        if (pending === 0) resolve(null);
      };
      promise.then(settle, () => settle(null));
    }
  });
}

async function fetchDirectPage(pageUrl) {
  try {
    const page = await fetch(pageUrl, {
      headers: {
        "User-Agent": PAGE_UA,
        "Accept-Language": "en-US,en;q=0.9",
        Accept: "text/html,application/xhtml+xml",
        Referer: "https://xhamster.com/",
      },
    });
    if (!page.ok) return null;
    const html = await page.text();
    const masterUrl = extractMasterUrl(html);
    return masterUrl ? { html, masterUrl } : null;
  } catch {
    return null;
  }
}

async function fetchJinaPage(pageUrl, apiKey) {
  const headers = {
    "X-Return-Format": "html",
    "X-Target-Selector": 'link[rel="preload"], meta[property="og:title"]',
    Accept: "text/html",
  };
  if (apiKey) headers.Authorization = `Bearer ${apiKey}`;
  try {
    const response = await fetch(`https://r.jina.ai/${pageUrl}`, { headers });
    if (!response.ok) return null;
    const html = await response.text();
    const masterUrl = extractMasterUrl(html);
    return masterUrl ? { html, masterUrl } : null;
  } catch {
    return null;
  }
}

async function fetchMicrolinkPage(pageUrl) {
  const api =
    "https://api.microlink.io/?url=" +
    encodeURIComponent(pageUrl) +
    "&meta=false&data.preload.selector=" +
    encodeURIComponent('link[rel="preload"]') +
    "&data.preload.attr=href";
  try {
    const response = await fetch(api, { headers: { Accept: "application/json" } });
    if (!response.ok) return null;
    const body = await response.json();
    const masterUrl = body && body.data && body.data.preload;
    if (typeof masterUrl === "string" && masterUrl.includes(".m3u8")) {
      return { html: "", masterUrl };
    }
    return null;
  } catch {
    return null;
  }
}

function extractMasterUrl(html) {
  const preload = html.match(
    /<link[^>]+rel="preload"[^>]+href="(https:\/\/[^"]+\.m3u8[^"]*)"[^>]*>/i
  );
  if (preload) return decodeEntities(preload[1]);
  const any = html.match(/href="(https:\/\/[^"]+\.m3u8[^"]*)"/i);
  if (any) return decodeEntities(any[1]);
  return null;
}

async function fetchPlaylist(url) {
  try {
    const response = await fetch(url, {
      headers: { "User-Agent": PAGE_UA, Referer: "https://xhamster.com/", Origin: "https://xhamster.com" },
    });
    if (!response.ok) return null;
    const text = await response.text();
    return text.startsWith("#EXTM3U") ? text : null;
  } catch {
    return null;
  }
}

function parseMasterPlaylist(text, masterUrl) {
  const variants = [];
  const lines = text.split(/\r?\n/);
  let pending = null;
  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    if (trimmed.startsWith("#EXT-X-STREAM-INF")) {
      const resolution = trimmed.match(/RESOLUTION=(\d+)x(\d+)/);
      const bandwidth = trimmed.match(/BANDWIDTH=(\d+)/);
      pending = {
        width: resolution ? Number(resolution[1]) : 0,
        height: resolution ? Number(resolution[2]) : 0,
        bandwidth: bandwidth ? Number(bandwidth[1]) : 0,
      };
      continue;
    }
    if (trimmed.startsWith("#") || !pending) continue;
    let url;
    try {
      url = new URL(trimmed, masterUrl).href;
    } catch {
      pending = null;
      continue;
    }
    const quality = trimmed.match(/(\d{3,4})p/);
    const height = pending.height || (quality ? Number(quality[1]) : 0);
    if (url && height) variants.push({ url, height, bandwidth: pending.bandwidth });
    pending = null;
  }
  return variants;
}

// The page preloads a master playlist for the AV1 renditions (with `_TPL_` in
// the path). The same template with `h264` gives the H.264 renditions. A video
// may have more qualities in one codec than in the other, so fetch both and
// merge them: H.264 wins where both exist (plays on more devices), AV1 fills
// the rest.
async function getVariants(masterUrl) {
  const isAv1Template = masterUrl.includes("_TPL_") && masterUrl.includes("av1");
  const h264Url = isAv1Template ? masterUrl.replace("av1", "h264") : null;

  const [mainText, h264Text] = await Promise.all([
    fetchPlaylist(masterUrl),
    h264Url ? fetchPlaylist(h264Url) : Promise.resolve(null),
  ]);

  const byHeight = new Map();
  if (mainText) {
    const codec = h264Url ? "AV1" : masterUrl.includes("h264") ? "H.264" : "AV1";
    for (const variant of parseMasterPlaylist(mainText, masterUrl)) {
      const known = byHeight.get(variant.height);
      if (!known || variant.bandwidth > known.bandwidth) byHeight.set(variant.height, { ...variant, codec });
    }
  }
  if (h264Text && h264Url) {
    for (const variant of parseMasterPlaylist(h264Text, h264Url)) {
      const known = byHeight.get(variant.height);
      // Always keep the H.264 rendition at this height.
      if (!known || known.codec !== "H.264") byHeight.set(variant.height, { ...variant, codec: "H.264" });
    }
  }

  return [...byHeight.values()].sort((a, b) => b.height - a.height);
}

// ------------------------------------------------------------- data access

function dataBase(env) {
  if (env.DATA_BASE) return env.DATA_BASE.replace(/\/+$/, "");
  return `https://raw.githubusercontent.com/${env.GH_REPO}/${env.GH_BRANCH || "main"}/data`;
}

async function fetchData(env, path) {
  const url = `${dataBase(env)}/${path}`;
  const now = Date.now();
  const hit = dataCache.get(url);
  if (hit && hit.expires > now) return hit.data;

  const response = await fetch(url, { headers: { "User-Agent": "xhamster-nuvio-addon" } });
  if (!response.ok) throw new Error(`data fetch failed: ${response.status} ${path}`);
  const data = await response.json();

  if (dataCache.size > 100) {
    for (const [key, value] of dataCache) {
      if (value.expires <= now) dataCache.delete(key);
    }
  }
  dataCache.set(url, { data, expires: now + DATA_CACHE_MS });
  return data;
}

async function getCatalogs(env) {
  try {
    const catalogs = await fetchData(env, "catalogs.json");
    if (Array.isArray(catalogs) && catalogs.length) return catalogs;
  } catch {
    // fall through to the built-in list
  }
  return FALLBACK_CATALOGS.map(([id, name]) => ({ id, name }));
}

async function getCatalog(env, catalogId) {
  try {
    return await fetchData(env, `catalog/${catalogId}.json`);
  } catch {
    return null;
  }
}

async function getSearchData(env, site, key) {
  try {
    return await fetchData(env, `search/${site}/${key}.json`);
  } catch {
    return null;
  }
}

async function getIndexEntry(env, id) {
  const parts = id.match(ID_PARTS_RE);
  if (!parts) return null;
  const digits = parts[2];
  if (digits.length < 2) return null;
  const bucket = digits.slice(-2);
  try {
    const shard = await fetchData(env, `meta/${parts[1]}/${bucket}.json`);
    return (shard && shard.items && shard.items[id]) || null;
  } catch {
    return null;
  }
}

// ------------------------------------------------------------------ helpers

function toMeta(item) {
  return {
    id: item.id,
    type: "movie",
    name: item.title,
    poster: item.poster || undefined,
    posterShape: "landscape",
    background: item.background || undefined,
    releaseInfo: item.created ? String(yearOf(item.created)) : undefined,
    runtime: item.duration ? runtimeText(item.duration) : undefined,
    description: summaryText(item),
  };
}

function escapeRegExp(value) {
  return String(value).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function tokenize(value) {
  return String(value || "")
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .split(/[^a-z0-9]+/)
    .filter(Boolean);
}

function parseExtras(extra) {
  let skip = 0;
  let search = "";
  if (extra) {
    for (const part of extra.split("&")) {
      const eq = part.indexOf("=");
      const rawKey = eq === -1 ? part : part.slice(0, eq);
      const rawValue = eq === -1 ? "" : part.slice(eq + 1);
      if (safeDecode(rawKey) === "skip") {
        const parsed = parseInt(safeDecode(rawValue), 10);
        if (Number.isFinite(parsed) && parsed > 0) skip = parsed;
      } else if (safeDecode(rawKey) === "search") {
        search = safeDecode(rawValue.replace(/\+/g, " "));
      }
    }
  }
  return { skip, search };
}

function summaryText(item) {
  const parts = [];
  if (item.views) parts.push(`${formatViews(item.views)} views`);
  if (item.duration) parts.push(formatDuration(item.duration));
  if (item.uploader) parts.push(item.uploader);
  return parts.join(" · ");
}

function formatViews(views) {
  if (views >= 1e9) return `${(views / 1e9).toFixed(1)}B`;
  if (views >= 1e6) return `${(views / 1e6).toFixed(1)}M`;
  if (views >= 1e3) return `${(views / 1e3).toFixed(1)}K`;
  return String(views);
}

function formatDuration(seconds) {
  const total = Math.max(0, Math.floor(seconds));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  return `${m}:${String(s).padStart(2, "0")}`;
}

function runtimeText(seconds) {
  const minutes = Math.max(1, Math.round(seconds / 60));
  return `${minutes} min`;
}

function yearOf(unixSeconds) {
  return new Date(unixSeconds * 1000).getUTCFullYear();
}

function isoDate(unixSeconds) {
  return new Date(unixSeconds * 1000).toISOString();
}

function extractTitle(html) {
  // Video pages have no <title>; the title is in the og:title meta tag.
  const og =
    html.match(/<meta[^>]+property="og:title"[^>]+content="([^"]*)"/i) ||
    html.match(/<meta[^>]+content="([^"]*)"[^>]+property="og:title"/i);
  if (og) return decodeEntities(og[1]).trim();
  const match = html.match(/<title>([^<]*)<\/title>/i);
  if (!match) return "";
  return decodeEntities(match[1]).replace(/\s*\|\s*xHamster\s*$/i, "").trim();
}

function safeFileName(name) {
  return String(name)
    .replace(/[\\/:*?"<>|\u0000-\u001f]+/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .slice(0, 80) || "video";
}

function decodeEntities(text) {
  return String(text)
    .replace(/&#x([0-9a-f]+);/gi, (_, hex) => String.fromCodePoint(parseInt(hex, 16)))
    .replace(/&#(\d+);/g, (_, dec) => String.fromCodePoint(parseInt(dec, 10)))
    .replace(/&amp;/g, "&")
    .replace(/&quot;/g, '"')
    .replace(/&apos;/g, "'")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">");
}

function safeDecode(value) {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

function stripJson(segment) {
  return segment.endsWith(".json") ? segment.slice(0, -5) : segment;
}

function corsHeaders() {
  return {
    "access-control-allow-origin": "*",
    "access-control-allow-methods": "GET, HEAD, OPTIONS",
    "access-control-allow-headers": "*",
  };
}

function json(body, status = 200, maxAge = 0) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      ...corsHeaders(),
      "content-type": "application/json; charset=utf-8",
      "cache-control": maxAge > 0 ? `public, max-age=${maxAge}` : "no-store",
    },
  });
}

function text(body) {
  return new Response(body, {
    status: 200,
    headers: { ...corsHeaders(), "content-type": "text/plain; charset=utf-8" },
  });
}
