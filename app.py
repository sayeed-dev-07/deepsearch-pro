import asyncio
import concurrent.futures
from contextlib import asynccontextmanager
import os
from pathlib import Path
import re
import time
from typing import List, Set, Tuple
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from dotenv import load_dotenv
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse
import requests
import uvicorn

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

try:
    from ddgs import DDGS
except ImportError:
    from duckduckgo_search import DDGS  # type: ignore

try:
    import yt_dlp
except ImportError:
    yt_dlp = None

# --- [CONFIG] ---
_raw_searxng = os.getenv("SEARXNG_URL", "").strip().rstrip("/")
if _raw_searxng and not _raw_searxng.startswith(("http://", "https://")):
    _raw_searxng = "https://" + _raw_searxng
SEARXNG_URL = _raw_searxng

HOSTS_FILE_ENV = os.getenv("HOSTS_FILE", "").strip()
DEFAULT_HOST_FILENAMES = ["pornography-hosts", "pornography-hosts.txt", "sites.txt", "hosts.txt"]
PRIORITY_SITES_FILE = BASE_DIR / "priority_sites.txt"
MAX_BATCH_SITES = 16
BATCH_CHUNK_SIZE = 4

SKIP_SUBDOMAIN_PREFIXES = (
    "cdn.", "st.", "dl.", "v.", "img.", "images.", "static.", "media.",
    "assets.", "ads.", "ad.", "track.", "api.", "join.", "login.", "auth.",
    "m.", "mobile.", "s1.", "s2.", "s3.", "video.", "vid.", "thumb.", "thumbs.",
)

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/132.0.0.0 Safari/537.36"
    )
}

TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "ref", "ref_src", "share_id",
}

RESOLUTION_CONFIG = {
    "any":   {"ddg": None,       "query_hint": "",                          "min_height": 0},
    "480p":  {"ddg": "standard", "query_hint": "(480p OR SD)",              "min_height": 480},
    "720p":  {"ddg": "high",     "query_hint": "(720p OR HD)",              "min_height": 720},
    "1080p": {"ddg": "high",     "query_hint": '(1080p OR "Full HD" OR FHD)', "min_height": 1080},
    "4k":    {"ddg": "high",     "query_hint": "(4K OR 2160p OR UHD)",      "min_height": 2160},
}

HOST_SET: Set[str] = set()
SEARCHABLE_DOMAINS: List[str] = []
PRIORITY_DOMAINS: List[str] = []
ACTIVE_HOSTS_PATH: str = ""


def parse_domain_file(file_path: Path) -> Tuple[Set[str], List[str]]:
    if not file_path.is_file():
        return set(), []

    all_hosts: Set[str] = set()
    searchable_set: Set[str] = set()

    with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            line = line.split("#", 1)[0].strip()
            if not line:
                continue

            parts = line.split()
            candidate = (
                parts[1]
                if len(parts) > 1 and parts[0] in ("0.0.0.0", "127.0.0.1", "::1")
                else parts[0]
            )
            clean = re.sub(r"^https?://", "", candidate, flags=re.IGNORECASE)
            clean = clean.split("/")[0].split(":")[0].removeprefix("www.").strip().lower()

            if "." not in clean or " " in clean or clean in ("localhost", "localhost.localdomain"):
                continue

            all_hosts.add(clean)
            if clean.count(".") >= 2 and clean.startswith(SKIP_SUBDOMAIN_PREFIXES):
                continue
            searchable_set.add(clean)

    return all_hosts, sorted(searchable_set)


def reload_host_lists() -> dict:
    global HOST_SET, SEARCHABLE_DOMAINS, PRIORITY_DOMAINS, ACTIVE_HOSTS_PATH

    target_path = None
    if HOSTS_FILE_ENV:
        p = Path(HOSTS_FILE_ENV)
        target_path = p if p.is_absolute() else BASE_DIR / p
    else:
        for name in DEFAULT_HOST_FILENAMES:
            candidate = BASE_DIR / name
            if candidate.is_file():
                target_path = candidate
                break

    if target_path and target_path.is_file():
        HOST_SET, SEARCHABLE_DOMAINS = parse_domain_file(target_path)
        ACTIVE_HOSTS_PATH = target_path.name
    else:
        HOST_SET, SEARCHABLE_DOMAINS = set(), []
        ACTIVE_HOSTS_PATH = ""

    _, PRIORITY_DOMAINS = parse_domain_file(PRIORITY_SITES_FILE)
    return {
        "hosts_file": ACTIVE_HOSTS_PATH,
        "total_hosts": len(HOST_SET),
        "searchable_domains": len(SEARCHABLE_DOMAINS),
        "priority_domains": len(PRIORITY_DOMAINS),
    }


def is_in_host_list(url_or_domain: str) -> bool:
    if not HOST_SET:
        return False
    host = url_or_domain
    if "://" in host:
        host = urlparse(host).netloc
    host = host.split(":")[0].lower().removeprefix("www.")
    if host in HOST_SET:
        return True
    parts = host.split(".")
    for i in range(1, len(parts) - 1):
        if ".".join(parts[i:]) in HOST_SET:
            return True
    return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    stats = reload_host_lists()
    if stats["total_hosts"]:
        print(
            f"📂 Loaded {stats['total_hosts']:,} hosts "
            f"({stats['searchable_domains']:,} searchable) from {stats['hosts_file']}"
        )
    else:
        print("ℹ️ No hosts file found. Place 'pornography-hosts' or 'sites.txt' next to app.py.")

    if stats["priority_domains"]:
        print(f"⭐ Loaded {stats['priority_domains']} priority sites from priority_sites.txt")
    print(f"🔎 SearXNG: {SEARXNG_URL if SEARXNG_URL else 'Not configured (DuckDuckGo only)'}")
    yield


app = FastAPI(title="DeepSearch Pro", lifespan=lifespan)


def normalize_url(url: str) -> str:
    try:
        parsed = urlparse(url.strip())
        clean_query = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            if k.lower() not in TRACKING_PARAMS
        ]
        normalized = parsed._replace(
            scheme=parsed.scheme.lower() or "https",
            netloc=parsed.netloc.lower().removeprefix("www."),
            path=parsed.path.rstrip("/") or "/",
            query=urlencode(clean_query),
            fragment="",
        )
        return urlunparse(normalized)
    except Exception:
        return url.strip()


def parse_user_sites(site_input: str) -> List[str]:
    if not site_input or not site_input.strip():
        return []
    raw_parts = re.split(r"[,\n;]+", site_input)
    targets = []
    seen = set()
    for raw in raw_parts:
        raw = re.sub(r"^site:", "", raw.strip(), flags=re.IGNORECASE).strip()
        if not raw:
            continue
        if not raw.startswith(("http://", "https://")):
            raw = "https://" + raw
        parsed = urlparse(raw)
        host = parsed.netloc.lower().removeprefix("www.").strip("/")
        path = parsed.path.rstrip("/")
        if not host or "." not in host:
            continue
        target = f"{host}{path}" if path and path != "/" else host
        if target not in seen:
            seen.add(target)
            targets.append(target)
    return targets


def build_site_batches(targets: List[str], chunk_size: int = BATCH_CHUNK_SIZE) -> List[str]:
    batches = []
    for i in range(0, len(targets), chunk_size):
        chunk = targets[i : i + chunk_size]
        if len(chunk) == 1:
            batches.append(f"site:{chunk[0]}")
        else:
            batches.append("(" + " OR ".join(f"site:{d}" for d in chunk) + ")")
    return batches


def pick_batch_domains_for_query(term: str) -> List[str]:
    if PRIORITY_DOMAINS:
        return PRIORITY_DOMAINS[:MAX_BATCH_SITES]

    words = [w for w in re.findall(r"[a-z0-9]+", term.lower()) if len(w) >= 3]
    if not words or not SEARCHABLE_DOMAINS:
        return []

    matched = [d for d in SEARCHABLE_DOMAINS if any(w in d for w in words)]
    return matched[:MAX_BATCH_SITES]


def detect_resolution_label(text: str) -> str:
    t = (text or "").lower()
    if re.search(r"\b(4k|2160p|uhd)\b", t):
        return "4K"
    if re.search(r"\b(1440p|2k|qhd)\b", t):
        return "1440p"
    if re.search(r"\b(1080p|full\s*hd|fhd)\b", t):
        return "1080p"
    if re.search(r"\b(720p|hd)\b", t):
        return "720p"
    if re.search(r"\b(480p|sd)\b", t):
        return "480p"
    return ""


def wake_searxng_sync() -> dict:
    if not SEARXNG_URL:
        return {"configured": False, "awake": False}
    for path in ("/healthz", "/"):
        try:
            res = requests.get(f"{SEARXNG_URL}{path}", headers=BROWSER_HEADERS, timeout=65)
            if res.status_code < 500:
                return {"configured": True, "awake": True, "status": res.status_code}
        except Exception:
            continue
    return {"configured": True, "awake": False}


def search_searxng(query: str, nsfw: bool, max_results: int, sx_category: str = "general") -> List[dict]:
    if not SEARXNG_URL:
        return []
    try:
        params = {
            "q": query,
            "format": "json",
            "categories": sx_category,
            "safesearch": 0 if nsfw else 1,
        }
        res = requests.get(f"{SEARXNG_URL}/search", params=params, headers=BROWSER_HEADERS, timeout=25)
        res.raise_for_status()
        data = res.json()
        results = []
        for item in data.get("results", [])[:max_results]:
            url = item.get("url", "")
            if not url:
                continue
            title = item.get("title") or url
            snippet = item.get("content", "")
            results.append({
                "title": title,
                "url": url,
                "snippet": snippet,
                "engine": f"SearXNG ({', '.join(item.get('engines', []))})",
                "is_nsfw": nsfw,
                "thumbnail": item.get("thumbnail") or item.get("img_src") or "",
                "duration": item.get("length") or "",
                "detected_resolution": detect_resolution_label(f"{title} {snippet}"),
            })
        return results
    except Exception as e:
        print(f"[SearXNG Error] {query}: {e}")
        return []


def search_ddg_text(query: str, nsfw: bool, max_results: int) -> List[dict]:
    safesearch = "off" if nsfw else "moderate"
    results = []
    try:
        raw = DDGS(timeout=10).text(query, safesearch=safesearch, max_results=max_results)
        for item in raw or []:
            url = item.get("href") or item.get("url", "")
            if not url:
                continue
            results.append({
                "title": item.get("title") or url,
                "url": url,
                "snippet": item.get("body") or item.get("snippet", ""),
                "engine": "DuckDuckGo",
                "is_nsfw": False,
                "thumbnail": "",
                "duration": "",
                "detected_resolution": "",
            })
    except Exception as e:
        if "no results" not in str(e).lower():
            print(f"[DDG Text Error] {query}: {e}")
    return results


def search_ddg_videos(query: str, nsfw: bool, resolution: str, max_results: int) -> List[dict]:
    safesearch = "off" if nsfw else "moderate"
    ddg_res = RESOLUTION_CONFIG.get(resolution, RESOLUTION_CONFIG["any"])["ddg"]
    results = []
    try:
        kwargs = {"safesearch": safesearch, "max_results": max_results}
        if ddg_res:
            kwargs["resolution"] = ddg_res
        raw = DDGS(timeout=10).videos(query, **kwargs)
        for item in raw or []:
            url = item.get("content") or item.get("href") or item.get("url", "")
            if not url:
                continue
            title = item.get("title") or url
            desc = item.get("description") or ""
            publisher = item.get("publisher") or item.get("uploader") or ""
            duration = item.get("duration") or ""
            images = item.get("images") or {}
            thumb = images.get("large") or images.get("medium") or images.get("small") or ""

            snippet = f"{publisher} • {desc}".strip(" •")
            detected = detect_resolution_label(f"{title} {desc}")
            if not detected and ddg_res == "high":
                detected = "HD+"

            results.append({
                "title": title,
                "url": url,
                "snippet": snippet[:280],
                "engine": "DuckDuckGo Videos",
                "category": "videos",
                "is_nsfw": False,
                "thumbnail": thumb,
                "duration": duration,
                "detected_resolution": detected,
            })
    except Exception as e:
        if "no results" not in str(e).lower():
            print(f"[DDG Video Error] {query}: {e}")
    return results


def build_tasks(
    term: str,
    categories: List[str],
    site_targets: List[str],
    resolution: str,
    deep: bool,
) -> List[tuple]:
    tasks = []
    res_hint = RESOLUTION_CONFIG.get(resolution, RESOLUTION_CONFIG["any"])["query_hint"]

    if site_targets:
        batches = build_site_batches(site_targets[:MAX_BATCH_SITES], chunk_size=BATCH_CHUNK_SIZE)
        for site_op in batches:
            if "web" in categories or not any(c in categories for c in ("videos", "blogs", "forums")):
                tasks.append(("web", f"{site_op} {term}"))
            if "videos" in categories:
                vq = f"{site_op} {term} {res_hint}".strip()
                tasks.append(("videos", vq))
            if "blogs" in categories and len(batches) == 1:
                tasks.append(("blogs", f"{site_op} {term} (inurl:blog OR inurl:article OR inurl:post)"))
            if "forums" in categories and len(batches) == 1:
                tasks.append(("forums", f"{site_op} {term} (inurl:thread OR inurl:topic OR inurl:forum)"))
        return tasks

    if "web" in categories:
        tasks.append(("web", term))
        if deep:
            tasks.append(("web", f'"{term}"'))

    if "blogs" in categories:
        tasks.append(("blogs", f"{term} (site:blogspot.com OR site:wordpress.com OR site:medium.com OR site:substack.com OR site:tumblr.com)"))
        if deep:
            tasks.append(("blogs", f"{term} (inurl:blog OR inurl:article OR site:ghost.io)"))

    if "forums" in categories:
        tasks.append(("forums", f"{term} (inurl:thread OR inurl:topic OR inurl:forum OR inurl:showthread)"))
        if deep:
            tasks.append(("forums", f'{term} ("XenForo" OR "vBulletin" OR "MyBB" OR "phpBB" OR site:quora.com)'))

    if "videos" in categories:
        vq = f"{term} {res_hint}".strip()
        tasks.append(("videos", vq))

    if "reddit" in categories:
        tasks.append(("reddit", f"site:reddit.com {term}"))
        if deep:
            tasks.append(("reddit", f"site:reddit.com/r/ {term}"))

    return tasks


def run_sync_searches(
    term: str,
    nsfw: bool,
    categories: List[str],
    site_targets: List[str],
    resolution: str,
    deep: bool,
) -> List[dict]:
    per_query_limit = 20 if deep else 10
    tasks = build_tasks(term, categories, site_targets, resolution, deep)
    collected = []

    def execute(task):
        kind, q = task
        if kind == "videos":
            vids = []
            if SEARXNG_URL:
                sx_vids = search_searxng(q, nsfw=nsfw, max_results=per_query_limit, sx_category="videos")
                for v in sx_vids:
                    v["category"] = "videos"
                vids.extend(sx_vids)
            vids.extend(search_ddg_videos(q, nsfw=nsfw, resolution=resolution, max_results=per_query_limit))
            return vids

        items = []
        if SEARXNG_URL:
            items.extend(search_searxng(q, nsfw=nsfw, max_results=per_query_limit, sx_category="general"))
        items.extend(search_ddg_text(q, nsfw=nsfw, max_results=per_query_limit))
        for item in items:
            item["category"] = kind
        return items

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futures = [ex.submit(execute, t) for t in tasks]
        for fut in concurrent.futures.as_completed(futures):
            try:
                collected.extend(fut.result())
            except Exception as e:
                print(f"[Search Task Error] {e}")

    return collected


def score_result(item: dict, query_words: List[str], resolution: str, host_mode: str) -> float:
    title_l = (item.get("title") or "").lower()
    snippet_l = (item.get("snippet") or "").lower()
    url_l = (item.get("url") or "").lower()

    score = 0.0
    for w in query_words:
        if w in title_l:
            score += 4.0
        if w in snippet_l:
            score += 2.0
        if w in url_l:
            score += 1.5

    score += len(item.get("sources", [])) * 1.5

    if item.get("category") == "videos" and resolution != "any":
        det = (item.get("detected_resolution") or "").lower()
        if resolution in det or (resolution == "4k" and "4k" in det):
            score += 6.0

    if item.get("in_host_list") and host_mode in ("boost", "filter"):
        score += 10.0

    return score


def inspect_video_formats(url: str) -> dict:
    if yt_dlp is None:
        return {"error": "yt-dlp is not installed.", "formats": []}

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 12,
    }
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                return {"error": "No video metadata found for this URL.", "formats": []}

            best_by_height = {}
            for f in info.get("formats", []):
                height = f.get("height")
                vcodec = f.get("vcodec")
                if not height or vcodec == "none":
                    continue

                tbr = f.get("tbr") or 0
                has_audio = f.get("acodec") not in (None, "none")
                filesize = f.get("filesize") or f.get("filesize_approx") or 0

                rank = (1 if has_audio else 0, tbr)
                prev = best_by_height.get(height)
                if not prev or rank > prev["_rank"]:
                    label = "4K (2160p)" if height >= 2160 else f"{height}p"
                    best_by_height[height] = {
                        "_rank": rank,
                        "height": height,
                        "label": label,
                        "ext": f.get("ext", "mp4"),
                        "fps": f.get("fps") or "",
                        "has_audio": has_audio,
                        "filesize_mb": round(filesize / (1024 * 1024), 1) if filesize else None,
                        "stream_url": f.get("url", ""),
                    }

            sorted_formats = sorted(best_by_height.values(), key=lambda x: x["height"], reverse=True)
            for item in sorted_formats:
                item.pop("_rank", None)

            return {
                "title": info.get("title", ""),
                "duration": info.get("duration_string") or "",
                "formats": sorted_formats,
            }
    except Exception as e:
        return {"error": f"Could not extract formats: {str(e)[:180]}", "formats": []}


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}


@app.get("/api/searxng/wake")
async def api_searxng_wake():
    return await asyncio.to_thread(wake_searxng_sync)


@app.get("/api/hosts/status")
async def api_hosts_status():
    return {
        "hosts_file": ACTIVE_HOSTS_PATH,
        "total_hosts": len(HOST_SET),
        "searchable_domains": len(SEARCHABLE_DOMAINS),
        "priority_domains": len(PRIORITY_DOMAINS),
    }


@app.post("/api/hosts/reload")
async def api_hosts_reload():
    return await asyncio.to_thread(reload_host_lists)


@app.get("/api/hosts/search")
async def api_hosts_search(q: str = "", limit: int = 40):
    term = q.strip().lower()
    if not SEARCHABLE_DOMAINS:
        return {"matches": [], "total_loaded": 0}
    if not term:
        sample = PRIORITY_DOMAINS[:limit] if PRIORITY_DOMAINS else SEARCHABLE_DOMAINS[:limit]
        return {"matches": sample, "total_loaded": len(HOST_SET)}
    matches = [d for d in SEARCHABLE_DOMAINS if term in d][:limit]
    return {"matches": matches, "total_loaded": len(HOST_SET)}


@app.get("/api/video-formats")
async def api_video_formats(url: str = Query(..., min_length=5)):
    return await asyncio.to_thread(inspect_video_formats, url)


@app.get("/api/search")
async def api_search(
    q: str = Query(..., min_length=1),
    nsfw: bool = False,
    deep: bool = True,
    site: str = "",
    host_mode: str = "off",
    resolution: str = "any",
    categories: str = "web,blogs,forums,videos,reddit",
):
    start_time = time.time()
    term = q.strip()
    resolution = resolution.lower() if resolution.lower() in RESOLUTION_CONFIG else "any"
    host_mode = host_mode.lower() if host_mode.lower() in ("off", "boost", "filter", "batch") else "off"
    cat_list = [c.strip().lower() for c in categories.split(",") if c.strip()]

    site_targets = parse_user_sites(site)

    auto_batch_note = ""
    if host_mode == "batch" and not site_targets:
        site_targets = pick_batch_domains_for_query(term)
        if site_targets:
            auto_batch_note = f"Auto-batched {len(site_targets)} domains from list"

    raw_results = await asyncio.to_thread(
        run_sync_searches, term, nsfw, cat_list, site_targets, resolution, deep
    )

    merged = {}
    for item in raw_results:
        url = (item.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        norm = normalize_url(url)
        domain = urlparse(url).netloc.lower().removeprefix("www.")
        in_list = is_in_host_list(domain)

        if norm not in merged:
            merged[norm] = {
                "title": item.get("title") or url,
                "url": url,
                "domain": domain,
                "snippet": item.get("snippet", ""),
                "category": item.get("category", "web"),
                "sources": [item.get("engine", "Web")],
                "is_nsfw": bool(item.get("is_nsfw", False)),
                "in_host_list": in_list,
                "thumbnail": item.get("thumbnail", ""),
                "duration": item.get("duration", ""),
                "detected_resolution": item.get("detected_resolution", ""),
            }
        else:
            existing = merged[norm]
            eng = item.get("engine", "Web")
            if eng not in existing["sources"]:
                existing["sources"].append(eng)
            if len(item.get("snippet", "")) > len(existing["snippet"]):
                existing["snippet"] = item["snippet"]
            if not existing["thumbnail"] and item.get("thumbnail"):
                existing["thumbnail"] = item["thumbnail"]
            if not existing["duration"] and item.get("duration"):
                existing["duration"] = item["duration"]
            if not existing["detected_resolution"] and item.get("detected_resolution"):
                existing["detected_resolution"] = item["detected_resolution"]
            if item.get("is_nsfw"):
                existing["is_nsfw"] = True

    final_results = list(merged.values())

    if host_mode == "filter" and HOST_SET:
        final_results = [r for r in final_results if r["in_host_list"]]

    query_words = [w for w in re.findall(r"\w+", term.lower()) if len(w) > 1]
    for item in final_results:
        item["score"] = round(score_result(item, query_words, resolution, host_mode), 2)

    final_results.sort(key=lambda x: x["score"], reverse=True)

    counts = {cat: 0 for cat in ["web", "blogs", "forums", "videos", "reddit"]}
    for item in final_results:
        if item["category"] in counts:
            counts[item["category"]] += 1

    return {
        "query": term,
        "site_targets": site_targets,
        "host_mode": host_mode,
        "hosts_loaded": len(HOST_SET),
        "auto_batch_note": auto_batch_note,
        "resolution": resolution,
        "nsfw": nsfw,
        "deep": deep,
        "searxng_enabled": bool(SEARXNG_URL),
        "elapsed_seconds": round(time.time() - start_time, 2),
        "total": len(final_results),
        "counts": counts,
        "results": final_results,
    }


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>DeepSearch Pro</title>
<style>
  :root {
    --bg: #0d1117; --card: #161b22; --border: #30363d;
    --text: #e6edf3; --muted: #8b949e; --accent: #58a6ff;
    --danger: #f85149; --success: #3fb950; --gold: #d29922;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
    background: var(--bg); color: var(--text); padding: 24px 16px 60px;
  }
  .container { max-width: 1020px; margin: 0 auto; }
  .top-header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; }
  h1 { margin: 0 0 6px; font-size: 1.9rem; }
  .sx-pill {
    font-size: 0.8rem; padding: 5px 11px; border-radius: 20px;
    border: 1px solid var(--border); background: var(--card); color: var(--muted);
  }
  .sx-pill.ok { border-color: var(--success); color: var(--success); }
  .sx-pill.waking { border-color: var(--gold); color: var(--gold); }
  .subtitle { color: var(--muted); margin-bottom: 18px; font-size: 0.92rem; }
  .search-box {
    background: var(--card); border: 1px solid var(--border);
    border-radius: 12px; padding: 18px;
  }
  .row { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; margin-bottom: 10px; }
  input[type="text"], select {
    padding: 11px 13px; font-size: 0.94rem;
    background: var(--bg); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; outline: none;
  }
  input[type="text"]:focus, select:focus { border-color: var(--accent); }
  #query { flex: 2; min-width: 240px; }
  #siteInput { flex: 1.6; min-width: 220px; }
  #hostModeSelect { min-width: 195px; }
  #resSelect { min-width: 150px; }
  button.primary {
    padding: 11px 22px; font-size: 0.98rem; font-weight: 600; cursor: pointer;
    background: var(--accent); color: #0d1117; border: none; border-radius: 8px;
  }
  button.primary:disabled { opacity: 0.6; cursor: wait; }
  button.secondary {
    padding: 6px 12px; font-size: 0.82rem; cursor: pointer;
    background: #21262d; color: var(--text); border: 1px solid var(--border);
    border-radius: 6px;
  }
  button.secondary:hover { border-color: var(--accent); }
  .host-bar {
    margin-top: 10px; padding: 10px 12px; border-radius: 8px;
    background: var(--bg); border: 1px solid var(--border); font-size: 0.85rem;
  }
  .host-bar-top {
    display: flex; justify-content: space-between; align-items: center;
    flex-wrap: wrap; gap: 8px;
  }
  .host-picker {
    margin-top: 10px; display: none; border-top: 1px solid var(--border); padding-top: 10px;
  }
  .host-chips {
    display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; max-height: 150px; overflow-y: auto;
  }
  .host-chip {
    padding: 4px 9px; border-radius: 14px; font-size: 0.78rem; cursor: pointer;
    background: #21262d; border: 1px solid var(--border); color: var(--text);
  }
  .host-chip:hover { border-color: var(--accent); color: var(--accent); }
  .controls {
    margin-top: 12px; display: flex; justify-content: space-between;
    flex-wrap: wrap; gap: 12px; align-items: center;
  }
  .checks { display: flex; gap: 14px; flex-wrap: wrap; font-size: 0.9rem; }
  .checks label { display: flex; align-items: center; gap: 5px; cursor: pointer; }
  .toggles { display: flex; gap: 14px; align-items: center; }
  .nsfw-toggle {
    display: inline-flex; align-items: center; gap: 8px; padding: 6px 12px;
    border-radius: 20px; border: 1px solid var(--border); cursor: pointer;
    font-size: 0.88rem; user-select: none;
  }
  .nsfw-toggle.active {
    border-color: var(--danger); background: rgba(248, 81, 73, 0.14); color: #ff7b72;
  }
  .meta-bar {
    margin: 18px 0 12px; display: flex; justify-content: space-between;
    align-items: center; flex-wrap: wrap; gap: 10px; color: var(--muted); font-size: 0.88rem;
  }
  .tabs { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 16px; }
  .tab {
    padding: 7px 14px; border-radius: 20px; background: var(--card);
    border: 1px solid var(--border); color: var(--muted); cursor: pointer; font-size: 0.86rem;
  }
  .tab.active { background: var(--accent); color: #0d1117; border-color: var(--accent); font-weight: 600; }
  .result {
    background: var(--card); border: 1px solid var(--border); border-radius: 10px;
    padding: 14px 16px; margin-bottom: 12px; display: flex; gap: 14px;
  }
  .thumb-wrap { position: relative; flex-shrink: 0; width: 170px; }
  .thumb-wrap img {
    width: 170px; height: 98px; object-fit: cover; border-radius: 8px;
    background: #000; border: 1px solid var(--border);
  }
  .dur-badge {
    position: absolute; bottom: 6px; right: 6px; background: rgba(0,0,0,0.82);
    color: #fff; font-size: 0.72rem; padding: 2px 6px; border-radius: 4px;
  }
  .result-body { flex: 1; min-width: 0; }
  .result-header { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 4px; }
  .badge {
    font-size: 0.72rem; font-weight: 700; text-transform: uppercase;
    padding: 2px 7px; border-radius: 5px; background: #21262d; color: var(--accent);
  }
  .badge.nsfw { background: rgba(248,81,73,0.2); color: #ff7b72; }
  .badge.res { background: rgba(63,185,80,0.2); color: var(--success); }
  .badge.hostmatch { background: rgba(210,153,34,0.2); color: var(--gold); }
  .badge.videos { color: #f472b6; }
  .badge.reddit { color: #fb923c; }
  .badge.forums { color: #a78bfa; }
  .badge.blogs { color: #34d399; }
  .domain { font-size: 0.82rem; color: var(--muted); word-break: break-all; }
  .title {
    display: inline-block; font-size: 1.05rem; font-weight: 600;
    color: var(--accent); text-decoration: none; margin: 4px 0 6px;
  }
  .title:hover { text-decoration: underline; }
  .snippet { color: #c9d1d9; font-size: 0.91rem; line-height: 1.45; margin: 0; }
  .sources {
    margin-top: 8px; font-size: 0.78rem; color: var(--muted);
    display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
  }
  .formats-box {
    margin-top: 10px; padding: 10px; background: var(--bg);
    border: 1px solid var(--border); border-radius: 8px; font-size: 0.82rem;
  }
  .fmt-chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
  .fmt-chip {
    display: inline-block; padding: 4px 9px; border-radius: 6px;
    background: #21262d; border: 1px solid var(--border); color: var(--text);
    text-decoration: none; font-size: 0.78rem;
  }
  .fmt-chip:hover { border-color: var(--success); color: var(--success); }
  .empty { text-align: center; color: var(--muted); padding: 40px 10px; }
  @media (max-width: 640px) {
    .result { flex-direction: column; }
    .thumb-wrap, .thumb-wrap img { width: 100%; height: 180px; }
  }
</style>
</head>
<body>
<div class="container">
  <div class="top-header">
    <h1>🔎 DeepSearch Pro</h1>
    <span id="sxPill" class="sx-pill waking">SearXNG: Checking...</span>
  </div>
  <div class="subtitle">SearXNG + DuckDuckGo • 60k+ Hosts Filter &amp; Batch Picker • Video Resolution Inspector</div>

  <div class="search-box">
    <form id="searchForm">
      <div class="row">
        <input type="text" id="query" placeholder="Search anything across the internet..." required />
        <button type="submit" id="searchBtn" class="primary">Deep Search</button>
      </div>
      <div class="row">
        <input type="text" id="siteInput" placeholder="Optional Site URLs (comma-separated, up to 16 batched)" />
        <select id="hostModeSelect" title="How to use your loaded hosts file">
          <option value="off">Hosts List: Off</option>
          <option value="boost">Hosts List: Boost Matches</option>
          <option value="filter">Hosts List: Filter Only (All 60k+)</option>
          <option value="batch">Hosts List: Batch site: Search</option>
        </select>
        <select id="resSelect" title="Video Resolution Filter">
          <option value="any">Video Res: Any</option>
          <option value="480p">Video Res: 480p (SD)</option>
          <option value="720p">Video Res: 720p (HD)</option>
          <option value="1080p">Video Res: 1080p (Full HD)</option>
          <option value="4k">Video Res: 4K (2160p)</option>
        </select>
      </div>
    </form>

    <div class="host-bar">
      <div class="host-bar-top">
        <span id="hostStatus" style="color:var(--muted);">Loading hosts file status...</span>
        <div style="display:flex; gap:8px;">
          <button type="button" id="togglePickerBtn" class="secondary">📋 Pick Sites From File</button>
          <button type="button" id="reloadHostsBtn" class="secondary">🔄 Reload File</button>
        </div>
      </div>
      <div id="hostPicker" class="host-picker">
        <div class="row" style="margin-bottom:0;">
          <input type="text" id="hostFilterInput" placeholder="Type to filter your 60k+ domains..." style="flex:1; padding:8px 10px; font-size:0.86rem;" />
          <button type="button" id="clearSitesBtn" class="secondary">Clear Site Box</button>
        </div>
        <div id="hostChips" class="host-chips"></div>
      </div>
    </div>

    <div class="controls">
      <div class="checks">
        <label><input type="checkbox" class="cat" value="web" checked /> Web</label>
        <label><input type="checkbox" class="cat" value="blogs" checked /> Blogs</label>
        <label><input type="checkbox" class="cat" value="forums" checked /> Forums</label>
        <label><input type="checkbox" class="cat" value="videos" checked /> Videos</label>
        <label><input type="checkbox" class="cat" value="reddit" checked /> Reddit</label>
      </div>

      <div class="toggles">
        <label style="font-size:0.88rem; cursor:pointer;">
          <input type="checkbox" id="deepMode" checked /> Deep Mode
        </label>
        <label id="nsfwLabel" class="nsfw-toggle">
          <input type="checkbox" id="nsfwToggle" style="display:none;" />
          <span id="nsfwText">NSFW: OFF</span>
        </label>
      </div>
    </div>
  </div>

  <div id="metaBar" class="meta-bar" style="display:none;">
    <div id="statsText"></div>
    <button id="exportBtn" class="secondary">Export JSON</button>
  </div>

  <div id="tabs" class="tabs"></div>
  <div id="results"></div>
</div>

<script>
  let lastData = null;
  let visibleList = [];
  let activeTab = "all";

  const nsfwToggle = document.getElementById("nsfwToggle");
  const nsfwLabel = document.getElementById("nsfwLabel");
  const nsfwText = document.getElementById("nsfwText");
  const siteInput = document.getElementById("siteInput");

  nsfwToggle.addEventListener("change", () => {
    nsfwLabel.classList.toggle("active", nsfwToggle.checked);
    nsfwText.textContent = nsfwToggle.checked ? "NSFW: ON" : "NSFW: OFF";
  });

  function esc(str) {
    return String(str || "")
      .replace(/&/g, "&amp;").replace(/</g, "&lt;")
      .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  async function wakeSearxng() {
    const pill = document.getElementById("sxPill");
    pill.className = "sx-pill waking";
    pill.textContent = "SearXNG: Waking up...";
    try {
      const res = await fetch("/api/searxng/wake");
      const data = await res.json();
      if (!data.configured) {
        pill.className = "sx-pill";
        pill.textContent = "SearXNG: Not Set (DDG Only)";
      } else if (data.awake) {
        pill.className = "sx-pill ok";
        pill.textContent = "SearXNG: Online";
      } else {
        pill.className = "sx-pill waking";
        pill.textContent = "SearXNG: Starting (retry soon)";
      }
    } catch {
      pill.className = "sx-pill";
      pill.textContent = "SearXNG: Offline";
    }
  }

  async function loadHostStatus() {
    try {
      const res = await fetch("/api/hosts/status");
      const s = await res.json();
      const el = document.getElementById("hostStatus");
      if (s.total_hosts > 0) {
        el.innerHTML = `📂 <strong>${esc(s.hosts_file)}</strong>: ${s.total_hosts.toLocaleString()} domains loaded (${s.searchable_domains.toLocaleString()} searchable)` +
          (s.priority_domains ? ` • ⭐ ${s.priority_domains} priority sites` : "");
      } else {
        el.textContent = "📂 No hosts file loaded (place 'pornography-hosts' or 'sites.txt' in repo root)";
      }
    } catch {
      document.getElementById("hostStatus").textContent = "Could not load hosts status.";
    }
  }

  async function searchHostPicker(q = "") {
    const res = await fetch(`/api/hosts/search?q=${encodeURIComponent(q)}&limit=50`);
    const data = await res.json();
    const box = document.getElementById("hostChips");
    if (!data.matches.length) {
      box.innerHTML = `<span style="color:var(--muted); font-size:0.82rem;">No matching domains found.</span>`;
      return;
    }
    box.innerHTML = data.matches.map(d =>
      `<button type="button" class="host-chip" onclick="addSiteToBox('${esc(d)}')">+ ${esc(d)}</button>`
    ).join("");
  }

  function addSiteToBox(domain) {
    const existing = siteInput.value.split(",").map(s => s.trim()).filter(Boolean);
    if (!existing.includes(domain)) {
      if (existing.length >= 16) {
        alert("Max 16 domains per batch search to prevent search engine blocks.");
        return;
      }
      existing.push(domain);
      siteInput.value = existing.join(", ");
    }
  }

  document.getElementById("togglePickerBtn").addEventListener("click", () => {
    const picker = document.getElementById("hostPicker");
    const opening = picker.style.display !== "block";
    picker.style.display = opening ? "block" : "none";
    if (opening) searchHostPicker(document.getElementById("hostFilterInput").value);
  });

  document.getElementById("reloadHostsBtn").addEventListener("click", async () => {
    await fetch("/api/hosts/reload", { method: "POST" });
    await loadHostStatus();
  });

  document.getElementById("clearSitesBtn").addEventListener("click", () => {
    siteInput.value = "";
  });

  let hostDebounce = null;
  document.getElementById("hostFilterInput").addEventListener("input", (e) => {
    clearTimeout(hostDebounce);
    hostDebounce = setTimeout(() => searchHostPicker(e.target.value), 200);
  });

  function renderTabs(data) {
    const defs = [
      ["all", `All (${data.total})`],
      ["web", `Web (${data.counts.web})`],
      ["videos", `Videos (${data.counts.videos})`],
      ["blogs", `Blogs (${data.counts.blogs})`],
      ["forums", `Forums (${data.counts.forums})`],
      ["reddit", `Reddit (${data.counts.reddit})`],
    ];
    document.getElementById("tabs").innerHTML = defs.map(([key, label]) =>
      `<button class="tab ${activeTab === key ? 'active' : ''}" onclick="setTab('${key}')">${label}</button>`
    ).join("");
  }

  function setTab(tab) {
    activeTab = tab;
    if (lastData) {
      renderTabs(lastData);
      renderResults(lastData);
    }
  }

  async function checkVideoFormats(idx) {
    const item = visibleList[idx];
    if (!item) return;
    const box = document.getElementById(`fmt-${idx}`);
    box.style.display = "block";
    box.innerHTML = "⏳ Inspecting available video resolutions...";

    try {
      const res = await fetch(`/api/video-formats?url=${encodeURIComponent(item.url)}`);
      const data = await res.json();

      if (data.error) {
        box.innerHTML = `⚠️ ${esc(data.error)}`;
        return;
      }
      if (!data.formats || !data.formats.length) {
        box.innerHTML = "No direct selectable stream resolutions found for this page.";
        return;
      }

      const chips = data.formats.map(f => {
        const size = f.filesize_mb ? ` • ${f.filesize_mb}MB` : "";
        const fps = f.fps ? ` ${f.fps}fps` : "";
        const audio = f.has_audio ? "🔊" : "🔇";
        return `<a class="fmt-chip" href="${esc(f.stream_url)}" target="_blank" rel="noopener noreferrer">
          ${esc(f.label)}${esc(fps)} (${esc(f.ext)}${size}) ${audio}
        </a>`;
      }).join("");

      box.innerHTML = `<strong>Available Resolutions (click to open stream):</strong><div class="fmt-chips">${chips}</div>`;
    } catch (err) {
      box.innerHTML = `⚠️ Error checking formats: ${esc(err)}`;
    }
  }

  function renderResults(data) {
    const el = document.getElementById("results");
    visibleList = activeTab === "all"
      ? data.results
      : data.results.filter(r => r.category === activeTab);

    if (!visibleList.length) {
      el.innerHTML = `<div class="empty">No results found in this category. ${!data.nsfw ? "(Tip: Turn NSFW: ON for unfiltered results.)" : ""}</div>`;
      return;
    }

    el.innerHTML = visibleList.map((r, idx) => `
      <div class="result">
        ${r.thumbnail ? `
          <div class="thumb-wrap">
            <a href="${esc(r.url)}" target="_blank" rel="noopener noreferrer">
              <img src="${esc(r.thumbnail)}" alt="thumb" loading="lazy" />
            </a>
            ${r.duration ? `<span class="dur-badge">${esc(r.duration)}</span>` : ``}
          </div>
        ` : ``}
        <div class="result-body">
          <div class="result-header">
            <span class="badge ${esc(r.category)}">${esc(r.category)}</span>
            ${r.in_host_list ? `<span class="badge hostmatch">LIST MATCH</span>` : ``}
            ${r.detected_resolution ? `<span class="badge res">${esc(r.detected_resolution)}</span>` : ``}
            ${r.is_nsfw ? `<span class="badge nsfw">NSFW</span>` : ``}
            <span class="domain">${esc(r.domain)}</span>
          </div>
          <a class="title" href="${esc(r.url)}" target="_blank" rel="noopener noreferrer">${esc(r.title)}</a>
          <p class="snippet">${esc(r.snippet)}</p>
          <div class="sources">
            <span>Found via: ${esc(r.sources.join(", "))} • Score: ${r.score}</span>
            ${r.category === "videos" ? `<button class="secondary" onclick="checkVideoFormats(${idx})">🎬 Check Resolutions</button>` : ``}
          </div>
          ${r.category === "videos" ? `<div id="fmt-${idx}" class="formats-box" style="display:none;"></div>` : ``}
        </div>
      </div>
    `).join("");
  }

  document.getElementById("searchForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const q = document.getElementById("query").value.trim();
    if (!q) return;

    const cats = [...document.querySelectorAll(".cat:checked")].map(c => c.value);
    if (!cats.length) return alert("Select at least one category.");

    const btn = document.getElementById("searchBtn");
    btn.disabled = true;
    btn.textContent = "Searching...";
    document.getElementById("results").innerHTML = `<div class="empty">Running parallel deep search...</div>`;
    document.getElementById("tabs").innerHTML = "";

    try {
      const params = new URLSearchParams({
        q,
        site: siteInput.value.trim(),
        host_mode: document.getElementById("hostModeSelect").value,
        resolution: document.getElementById("resSelect").value,
        nsfw: nsfwToggle.checked ? "true" : "false",
        deep: document.getElementById("deepMode").checked ? "true" : "false",
        categories: cats.join(","),
      });
      const res = await fetch(`/api/search?${params}`);
      const data = await res.json();
      lastData = data;
      activeTab = "all";

      const engines = data.searxng_enabled ? "SearXNG + DuckDuckGo" : "DuckDuckGo";
      const siteNote = data.site_targets.length ? ` on ${data.site_targets.length} site(s)` : "";
      const batchNote = data.auto_batch_note ? ` • ${data.auto_batch_note}` : "";

      document.getElementById("metaBar").style.display = "flex";
      document.getElementById("statsText").textContent =
        `Found ${data.total} unique results in ${data.elapsed_seconds}s${siteNote}${batchNote} [${engines}]`;

      renderTabs(data);
      renderResults(data);
    } catch (err) {
      document.getElementById("results").innerHTML = `<div class="empty">Search failed: ${esc(err)}</div>`;
    } finally {
      btn.disabled = false;
      btn.textContent = "Deep Search";
    }
  });

  document.getElementById("exportBtn").addEventListener("click", () => {
    if (!lastData) return;
    const blob = new Blob([JSON.stringify(lastData, null, 2)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `deepsearch_${lastData.query.replace(/\W+/g, "_")}.json`;
    a.click();
  });

  loadHostStatus();
  wakeSearxng();
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def index():
    return HTML_PAGE


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)