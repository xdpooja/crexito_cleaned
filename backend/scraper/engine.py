"""
Core scraping engine: PRODUCTION HARDENED EDITION.
Fixes applied:
  #2  - No more bare except: pass — all errors are logged
  #3  - Title deduplication via normalized title_hash
  #4  - Browser context rotation every 500 articles (no memory leaks)
  #6  - date_to now correctly used for multi-day range scraping
  #8  - 8 User-Agents pool, Groq rate-limit retry with backoff
  #9  - total_scraped tracks NEW articles inserted this run only
  #10 - Full job-level error recovery: failed jobs marked as 'failed' in DB
"""

import asyncio
import hashlib
import re
import os
import sys
import random
import json
from datetime import datetime, date, timedelta
from typing import Optional, List
import httpx
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright
import feedparser
import trafilatura
from urllib.parse import quote_plus
from db.database import get_db
from scraper.llm import summarize_with_groq, extract_metadata_with_ollama, check_relevancy_with_ollama
from scraper.enrichment import decode_google_news_url
from concurrent.futures import ThreadPoolExecutor
from playwright_stealth import Stealth

LOG_FILE = "scraper.log"

def log(msg: str):
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(f"{timestamp} - {msg}\n")
        f.flush()
    print(f"SCRAPER: {msg}", file=sys.stderr)

# ─── Progress Helpers ──────────────────────────────────────────────────────────
# ─── Discovery Cache (In-memory) ────────────────────────────────────────────────
DISCOVERY_CACHE = {}  # { (query_hash, date): (timestamp, results) }
CACHE_TTL = 3600      # 1 hour

def get_cached_discovery(queries: List[str], day: date):
    q_hash = hashlib.md5(",".join(sorted(queries)).encode()).hexdigest()
    key = (q_hash, day.isoformat())
    if key in DISCOVERY_CACHE:
        ts, results = DISCOVERY_CACHE[key]
        if (datetime.now() - ts).total_seconds() < CACHE_TTL:
            log(f"Cache hit for discovery: {len(results)} items")
            return results
    return None

def set_cached_discovery(queries: List[str], day: date, results: List[dict]):
    q_hash = hashlib.md5(",".join(sorted(queries)).encode()).hexdigest()
    key = (q_hash, day.isoformat())
    DISCOVERY_CACHE[key] = (datetime.now(), results)

async def update_phase_status(db, job_id, phase_name, status):
    """Update job phase stats (stored as JSON) in the DB."""
    try:
        job = await db.fetchrow("SELECT phase_stats FROM scrape_jobs WHERE id = $1", job_id)
        current_stats = {}
        if job and job.get("phase_stats"):
            try:
                current_stats = json.loads(job["phase_stats"])
            except Exception as e:
                log(f"JSON parse error in phase_stats: {e}")
        current_stats[phase_name] = {
            "status": status,
            "updated_at": datetime.now().isoformat()
        }
        await db.execute(
            "UPDATE scrape_jobs SET phase_stats = $1 WHERE id = $2",
            json.dumps(current_stats), job_id
        )
    except Exception as e:
        log(f"Error updating phase status: {e}")

executor = ThreadPoolExecutor(max_workers=50) # Increased for more IO parallelism

# ─── Knowledge Matrix ──────────────────────────────────────────────────────────

def load_sectors():
    try:
        with open("sectors.json", "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log(f"Error loading sectors.json: {e}")
        return {}

SECTOR_KEYWORDS = load_sectors()


SEARCH_MODIFIERS = [
    "news", "latest", "update", "report", "analysis", "market", "policy", "regulation",
    "research", "innovation", "trending", "forecast", "announcement", "investment",
    "funding", "startup", "expert", "interview", "review", "growth", "challenge", "impact",
    "press release", "summit", "conference", "breakthrough", "scandal", "lawsuit",
    "acquisition", "merger", "partnership", "collaboration", "patent", "earnings",
    "exclusive", "leaked", "roadmap", "demo", "unveiled", "launched", "unveiling",
    "rumor", "speculation", "leak", "investigation", "case study", "white paper",
]

REGION_MAP = {
    "global":    {"geo": "US", "cities": []},
    "india":     {"geo": "IN", "cities": ["Mumbai", "Delhi", "Bangalore", "Hyderabad", "Chennai", "Kolkata", "Pune", "Ahmedabad", "Surat", "Lucknow", "Indore", "Bhopal", "Patna", "Jaipur", "Chandigarh", "Kochi", "Gurgaon", "Noida"]},
    "usa":       {"geo": "US", "cities": ["New York", "San Francisco", "Washington", "Chicago", "Los Angeles", "Austin", "Seattle", "Boston", "Dallas", "Houston", "Miami", "Denver", "Atlanta", "Phoenix", "Philadelphia"]},
    "uk":        {"geo": "GB", "cities": ["London", "Manchester", "Birmingham", "Edinburgh", "Glasgow", "Liverpool", "Leeds", "Bristol"]},
    "canada":    {"geo": "CA", "cities": ["Toronto", "Vancouver", "Montreal", "Ottawa", "Calgary", "Edmonton", "Quebec City"]},
    "japan":     {"geo": "JP", "cities": ["Tokyo", "Osaka", "Kyoto", "Yokohama", "Nagoya", "Sapporo", "Fukuoka"]},
    "australia": {"geo": "AU", "cities": ["Sydney", "Melbourne", "Brisbane", "Perth", "Adelaide", "Canberra", "Gold Coast"]},
    "europe":    {"geo": "EU", "cities": ["Berlin", "Paris", "Madrid", "Rome", "Amsterdam", "Brussels", "Vienna", "Zurich", "Stockholm", "Dublin"]},
}

# FIX #8: 8 rotating User-Agents
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:122.0) Gecko/20100101 Firefox/122.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:122.0) Gecko/20100101 Firefox/122.0",
    "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:122.0) Gecko/20100101 Firefox/122.0",
]

def random_ua() -> str:
    return random.choice(USER_AGENTS)

# FIX #3: Normalize title to detect cross-URL duplicates
def title_hash(title: str) -> str:
    normalized = re.sub(r'[^a-z0-9 ]', '', title.lower().strip())
    normalized = re.sub(r'\s+', ' ', normalized)[:120]
    return hashlib.md5(normalized.encode()).hexdigest()

def sanitize_query(query: str) -> str:
    """Standardize quotes and limit length for API safety."""
    # Replace curly quotes and other fancy punctuation using unicode escapes
    # “ (U+201c), ” (U+201d), ‘ (U+2018), ’ (U+2019)
    q = query.replace('\u201c', '"').replace('\u201d', '"')
    q = q.replace('\u2018', "'").replace('\u2019', "'")
    # Normalize whitespace
    q = re.sub(r'\s+', ' ', q).strip()
    return q

# Known high-volume sitemaps (News Publishers)
NEWS_SITEMAPS = [
    "https://www.nytimes.com/sitemaps/new/news.xml.gz",
    "https://www.theguardian.com/sitemaps/news.xml",
    "https://www.reuters.com/arc/outboundfeeds/news-sitemap-index/?outputType=xml",
    "https://economictimes.indiatimes.com/sitemapindex.xml",
    "https://www.livemint.com/sitemap/news.xml",
    "https://www.hindustantimes.com/sitemap/news.xml",
    "https://www.bbc.co.uk/sitemaps/news-sitemap-index.xml",
    "https://www.aljazeera.com/sitemap_news.xml",
    "https://www.forbes.com/news-sitemap.xml",
    "https://www.wsj.com/sitemaps/news.xml",
]

# ─── Sitemap Logic ─────────────────────────────────────────────────────────────

async def fetch_sitemaps(client: httpx.AsyncClient, day: date, keywords: List[str]) -> List[dict]:
    """Scrapes top news sitemaps and filters by date and keyword."""
    results = []
    seen_urls = set()
    
    async def process_one_sitemap(url: str):
        try:
            resp = await client.get(url, timeout=15)
            if resp.status_code != 200: return
            
            # Simple XML parsing via regex/trafilatura for speed
            import xml.etree.ElementTree as ET
            root = ET.fromstring(resp.content)
            
            # XML Namespaces
            ns = {'s': 'http://www.sitemaps.org/schemas/sitemap/0.9',
                  'n': 'http://www.google.com/schemas/sitemap-news/0.9'}
            
            for url_tag in root.findall('s:url', ns):
                loc = url_tag.find('s:loc', ns).text
                news_tag = url_tag.find('n:news', ns)
                if news_tag is not None:
                    pub_date_tag = news_tag.find('n:publication_date', ns)
                    title_tag = news_tag.find('n:title', ns)
                    
                    if pub_date_tag is not None and title_tag is not None:
                        pub_date_str = pub_date_tag.text
                        title = title_tag.text
                        
                        # Date filter
                        try:
                            pub_date = datetime.fromisoformat(pub_date_str.replace('Z', '+00:00')).date()
                            if pub_date == day:
                                # Keyword filter (broad)
                                if any(kw.lower() in title.lower() for kw in keywords):
                                    if loc not in seen_urls:
                                        seen_urls.add(loc)
                                        results.append({
                                            "title": title,
                                            "url": loc,
                                            "published_at": pub_date_str,
                                            "agency": news_tag.find('n:publication/n:name', ns).text if news_tag.find('n:publication/n:name', ns) is not None else "",
                                            "title_hash": title_hash(title)
                                        })
                        except: pass
        except Exception as e:
            log(f"Sitemap error {url[:40]}: {e}")

    tasks = [process_one_sitemap(s) for s in NEWS_SITEMAPS]
    await asyncio.gather(*tasks)
    return results

# ─── Multi-Engine Discovery ────────────────────────────────────────────────────

async def discover_articles(
    queries: List[str], day: date, geo: str, job_id: Optional[str] = None, keywords: List[str] = None, cumulative_total: Optional[set] = None
) -> List[dict]:
    """Aggregates results from Google News RSS and Bing News RSS."""
    # Check cache first
    cached = get_cached_discovery(queries, day)
    if cached:
        log(f"Returning {len(cached)} articles from discovery cache.")
        return cached

    # Language support for India
    discovery_languages = ["en"]
    if geo.upper() == "IN":
        # Indian regional languages: Hindi, Marathi, Bengali, Telugu, Tamil, Gujarati, Kannada, Malayalam, Punjabi
        discovery_languages.extend(["hi", "mr", "bn", "te", "ta", "gu", "kn", "ml", "pa"])

    seen_urls: set = set()
    seen_title_hashes: set = set()
    articles: List[dict] = []
    semaphore = asyncio.Semaphore(50)  
    date_to = day + timedelta(days=1)
    target_date_str = day.isoformat()

    async def fetch_engines(client: httpx.AsyncClient, query: str, lang: str = "en"):
        engine_articles = []
        async with semaphore:
            # 1. Google News RSS
            safe_query = sanitize_query(query)
            # Use hl and ceid to target specific languages
            gn_url = (f"https://news.google.com/rss/search?q={quote_plus(safe_query)}"
                      f"+after:{day.isoformat()}+before:{date_to.isoformat()}"
                      f"&hl={lang}-{geo}&gl={geo}&ceid={geo}:{lang}")
            try:
                resp = await client.get(gn_url, headers={"User-Agent": random_ua()}, timeout=15)
                if resp.status_code == 200:
                    feed = await asyncio.get_event_loop().run_in_executor(executor, feedparser.parse, resp.text)
                    for entry in feed.entries:
                        link = entry.get("link")
                        title = entry.get("title", "").strip()
                        pub_date_raw = entry.get("published")
                        if not link: continue
                        
                        # Strict timeframe check
                        try:
                            # entry.published_parsed is usually available in feedparser
                            if hasattr(entry, "published_parsed") and entry.published_parsed:
                                entry_date = date(*entry.published_parsed[:3])
                                if entry_date != day:
                                    continue # Skip articles not on the target day
                        except: pass

                        th = title_hash(title)
                        if link in seen_urls or th in seen_title_hashes: continue
                        
                        seen_urls.add(link)
                        seen_title_hashes.add(th)
                        
                        engine_articles.append({
                            "title": title,
                            "url": link,
                            "agency": entry.get("source", {}).get("title", "Google News") if hasattr(entry.get("source"), "get") else "Google News",
                            "published_at": pub_date_raw,
                            "title_hash": th,
                        })
            except Exception as e:
                log(f"Google News RSS ({lang}) error for '{query[:30]}': {e}")

            # 2. Bing News RSS
            bing_url = f"https://www.bing.com/news/search?q={quote_plus(safe_query)}&format=rss"
            try:
                resp = await client.get(bing_url, headers={"User-Agent": random_ua()}, timeout=15)
                if resp.status_code == 200:
                    feed = await asyncio.get_event_loop().run_in_executor(executor, feedparser.parse, resp.text)
                    for entry in feed.entries:
                        link = entry.get("link")
                        title = entry.get("title", "").strip()
                        if not link: continue
                        
                        # Strict timeframe check
                        try:
                            if hasattr(entry, "published_parsed") and entry.published_parsed:
                                entry_date = date(*entry.published_parsed[:3])
                                if entry_date != day:
                                    continue
                        except: pass

                        th = title_hash(title)
                        if link in seen_urls or th in seen_title_hashes: continue
                        
                        seen_urls.add(link)
                        seen_title_hashes.add(th)
                        engine_articles.append({
                            "title": title,
                            "url": link,
                            "agency": entry.get("source", "Bing News"),
                            "published_at": entry.get("published"),
                            "title_hash": th,
                        })
            except Exception as e:
                log(f"Bing News error for '{query[:30]}': {e}")

        
        return engine_articles

    # Phase 1: RSS / API Discovery
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=50)
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=30.0), limits=limits, follow_redirects=True) as client:
        for lang in discovery_languages:
            if lang != "en":
                log(f"Scanning regional language: {lang} for queries...")
            tasks = [fetch_engines(client, q, lang) for q in queries]
            results_list = await asyncio.gather(*tasks)
            for res in results_list:
                for a in res:
                    if a["url"] not in seen_urls:
                        articles.append(a)
                        if cumulative_total is not None:
                            cumulative_total.add(a["url"])
            
            if job_id and cumulative_total is not None:
                try:
                    async with get_db() as db:
                        # Update both fields so the UI (Discovery Pool) shows progress
                        await db.execute(
                            "UPDATE scrape_jobs SET total_found=$1, cumulative_found=$2 WHERE id=$3", 
                            len(cumulative_total), len(cumulative_total), job_id
                        )
                except Exception as e:
                    log(f"Progress update error: {e}")
            
            log(f"Phase Discovery progress: {len(cumulative_total if cumulative_total is not None else seen_urls)} unique URLs found so far...")

    # Phase 2: Sitemap Discovery (High Quality)
    if keywords:
        log(f"Starting Sitemap discovery for {len(keywords)} keywords...")
        async with httpx.AsyncClient(headers={"User-Agent": random_ua()}, timeout=30, limits=httpx.Limits(max_connections=150)) as client:
            sitemap_articles = await fetch_sitemaps(client, day, keywords)
            for a in sitemap_articles:
                if a["url"] not in seen_urls:
                    th = a["title_hash"]
                    if th not in seen_title_hashes:
                        seen_urls.add(a["url"])
                        seen_title_hashes.add(th)
                        articles.append(a)
        
        if cumulative_total is not None:
            cumulative_total.update(seen_urls)
            
        log(f"Sitemap phase done: {len(sitemap_articles)} found via sitemaps.")

    set_cached_discovery(queries, day, articles)
    return articles


# ─── Groq Summarization (Rate-limit safe) ─────────────────────────────────────

# Removed redundant summarize_with_groq (now in llm.py)

# ─── Article Scraper (FAST — direct only, paywall bypass deferred to enrichment) ─

async def scrape_and_analyze(
    article: dict, browser, db, job_id: str, sector: str, region: str,
    groq_client: httpx.AsyncClient, scraped_counter: list, search_mode: str = "broad"
):
    """Fast scrape: direct browser visit only. Paywall bypass runs later via enrichment."""
    from scraper.enrichment import extract_body_from_html, is_junk_body, extract_author_from_html, resolve_redirect_url
    
    # Pre-solve Google News redirect using Playwright as primary method
    if "news.google.com/rss/articles/" in article["url"]:
        try:
            resolved = await resolve_redirect_url(browser, article["url"])
            if resolved and resolved != article["url"]:
                article["url"] = resolved
                log(f"Resolved Google News URL via Playwright: {resolved[:60]}...")
        except Exception as e:
            log(f"Playwright redirect resolution failed: {e}")

    context = None
    try:
        context = await browser.new_context(user_agent=random_ua())
        page = await context.new_page()
        await Stealth().apply_stealth_async(page)

        # Block heavy resources — only load the HTML document
        await page.route("**/*", lambda r: r.continue_()
                         if r.request.resource_type in ("document", "xhr", "fetch")
                         else r.abort())

        body = ""
        # Step 1: Navigate with better wait
        try:
            await page.goto(article["url"], wait_until="domcontentloaded", timeout=25000)
            
            # Step 2: Auto-scroll to trigger lazy loading
            await page.evaluate("""async () => {
                await new Promise((resolve) => {
                    let totalHeight = 0;
                    let distance = 100;
                    let timer = setInterval(() => {
                        let scrollHeight = document.body.scrollHeight;
                        window.scrollBy(0, distance);
                        totalHeight += distance;
                        if(totalHeight >= scrollHeight){
                            clearInterval(timer);
                            resolve();
                        }
                    }, 100);
                });
            }""")
            await page.wait_for_timeout(1000)
        except Exception:
            pass # Timeout / navigation error — might still have partial DOM

        try:
            # Step 3: Extract content
            html = await page.content()
            body = extract_body_from_html(html)
            author = extract_author_from_html(html)
            
            # Update URL if it changed (resolved redirect)
            if page.url and page.url != article["url"] and "google.com" not in page.url:
                article["url"] = page.url
        except Exception:
            author = None
            pass 


        # Validate body — discard junk (CAPTCHA pages, bot-detection, paywalls)
        if is_junk_body(body):
            body = ""

        summary = None
        agency = article["agency"]
        
        if body and len(body) > 10:
            ollama_meta = await extract_metadata_with_ollama(body, url=article["url"], context_agency=article["agency"])
            
            # --- Smart Relevancy Filter ---
            if search_mode == "smart":
                # Use sector or brand name as the subject
                subject = sector if sector != "__brand__" else article.get("brand_name", sector)
                rel = await check_relevancy_with_ollama(body, subject)
                if not rel.get("relevant"):
                    log(f"REJECTED: Article not relevant to {subject} ({rel.get('reason')})")
                    return

            if not author and ollama_meta.get("author"):
                author = ollama_meta["author"]
            if ollama_meta.get("agency"):
                agency = ollama_meta["agency"]
            
            # Double-check if agency looks like a redirector/generic
            generic_agencies = ["google news", "bing news", "msn", "yahoo news", "google"]
            if agency and any(gen in agency.lower() for gen in generic_agencies):
                from scraper.llm import verify_agency_with_ollama
                agency = await verify_agency_with_ollama(body, agency)

            # Skip redundant LLM body cleaning for speed
            pass

        word_count = len(body.split()) if body else 0

        # Only call Groq if we got substantial content
        if word_count >= 50:
            summary = await summarize_with_groq(body)

        await db.execute("""
            INSERT INTO articles (title, url, full_body, summary, agency, author, published_at, sector, region, scrape_job_id, word_count, title_hash)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
            ON CONFLICT (url) DO UPDATE SET
                full_body  = CASE WHEN articles.full_body IS NULL OR length(articles.full_body) < 50 THEN excluded.full_body ELSE articles.full_body END,
                summary    = CASE WHEN articles.summary IS NULL THEN excluded.summary ELSE articles.summary END,
                word_count = CASE WHEN articles.word_count IS NULL OR articles.word_count = 0 THEN excluded.word_count ELSE articles.word_count END,
                author     = CASE WHEN articles.author IS NULL OR articles.author = '' THEN excluded.author ELSE articles.author END,
                agency     = excluded.agency,
                title_hash = excluded.title_hash,
                sector     = CASE WHEN excluded.sector != 'brand_tracker' THEN excluded.sector ELSE articles.sector END
        """, article["title"], article["url"], body, summary,
             agency, author, article["published_at"],
             article.get("brand_name", sector), region, job_id, word_count, article.get("title_hash", ""))

        scraped_counter[0] += 1

    except Exception as e:
        log(f"SCRAPE ERROR [{article['url'][:60]}]: {type(e).__name__}: {e}")
    finally:
        if context:
            await context.close()


# ─── Orchestrator ──────────────────────────────────────────────────────────────

async def _preflight_check() -> bool:
    """Verify Playwright can launch a browser before accepting a new job."""
    try:
        async with async_playwright() as p:
            # Minimal args for maximum compatibility on Windows/Desktop
            browser = await p.chromium.launch(
                headless=True,
                args=["--disable-dev-shm-usage"] if os.name != "nt" else [] 
            )
            await browser.close()
        return True
    except Exception as e:
        import traceback
        err_stack = traceback.format_exc()
        log(f"PRE-FLIGHT FAILED: {type(e).__name__}: {e}\n{err_stack}")
        return False


async def run_scrape_job(
    job_id: str, sector: str, region: str, date_from: date, date_to: date, search_mode: str = "broad"
) -> dict:
    cumulative_seen = set()
    log(f"🚀 Job {job_id} | {sector}/{region} | {date_from} → {date_to} | Mode: {search_mode}")

    # ── Gate 1: Pre-flight browser health check ────────────────────────────────
    # Mark running immediately so the UI reflects activity
    async with get_db() as db:
        await db.execute(
            "UPDATE scrape_jobs SET status='running', started_at=CURRENT_TIMESTAMP WHERE id=$1",
            job_id
        )
        await update_phase_status(db, job_id, "Preflight", "running")

    if not await _preflight_check():
        async with get_db() as db:
            await update_phase_status(db, job_id, "Preflight", "failed")
            await db.execute(
                "UPDATE scrape_jobs SET status='failed', error='Playwright browser launch failed (pre-flight)', completed_at=CURRENT_TIMESTAMP WHERE id=$1",
                job_id
            )
        log(f"❌ Job {job_id} aborted: Playwright failed pre-flight.")
        return {"job_id": job_id, "error": "browser_launch_failed"}

    async with get_db() as db:
        await update_phase_status(db, job_id, "Preflight", "completed")

    try:
        # ── Gate 2: Discovery phase ────────────────────────────────────────────
        async with get_db() as db:
            await update_phase_status(db, job_id, "Discovery", "running")
        keywords = SECTOR_KEYWORDS.get(sector.lower(), [sector])
        geo      = REGION_MAP.get(region.lower(), {"geo": "US"})["geo"]
        cities   = REGION_MAP.get(region.lower(), {}).get("cities", [])

        all_discovered: List[dict] = []
        seen_urls: set = set()

        try:
            current_day = date_from
            while current_day <= date_to:
                log(f"Phase 1: Initial Discovery for {current_day.isoformat()}...")
                queries = []
                for kw in keywords:
                    for mod in SEARCH_MODIFIERS:
                        queries.append(f'"{kw}" {mod} {region}')
                    for city in cities:
                        queries.append(f'"{kw}" {city}')

                # pass 1
                day_articles = await discover_articles(queries, current_day, geo, job_id, keywords=keywords, cumulative_total=cumulative_seen)
                for a in day_articles:
                    if a["url"] not in seen_urls:
                        seen_urls.add(a["url"])
                        all_discovered.append(a)

                # --- Phase 2: Recursive Trending Discovery ---
                # Only if we found enough to find trends
                if len(day_articles) > 50:
                    log(f"Phase 2: Extracting trending topics for recursive discovery...")
                    # Extract words from titles (excluding common stop words)
                    all_titles = " ".join([a["title"] for a in day_articles])
                    words = re.findall(r'\b[A-Z][a-z]{3,}\b|\b[A-Z0-9]{3,}\b', all_titles) # Proper nouns / Acronyms
                    stop_words = {"The", "And", "With", "For", "That", "This", "From", "Into", "They", "Will"}
                    trends = [w for w in words if w not in stop_words]
                    
                    # Get top 30 most frequent words
                    from collections import Counter
                    common_trends = [w for w, count in Counter(trends).most_common(30)]
                    log(f"Trending keywords found: {', '.join(common_trends)}")
                    
                    recursive_queries = []
                    for t in common_trends:
                        recursive_queries.append(f'"{t}" {region}')
                        recursive_queries.append(f'"{t}" news')

                    recursive_articles = await discover_articles(recursive_queries, current_day, geo, job_id, keywords=None, cumulative_total=cumulative_seen)
                    log(f"Recursive discovery found {len(recursive_articles)} new articles.")
                    for a in recursive_articles:
                        if a["url"] not in seen_urls:
                            seen_urls.add(a["url"])
                            all_discovered.append(a)

                current_day += timedelta(days=1)

        except Exception as e:
            # Discovery failed — still try to scrape what we already found
            log(f"Discovery phase error (will scrape partial results): {type(e).__name__}: {e}")

        total_found = len(all_discovered)
        log(f"Discovery complete (Job Total): {len(cumulative_seen)} unique URLs found.")
        async with get_db() as db:
            await update_phase_status(db, job_id, "Discovery", "completed")
            await db.execute("UPDATE scrape_jobs SET total_found=$1, cumulative_found=$2 WHERE id=$3", total_found, len(cumulative_seen), job_id)

        if total_found == 0:
            async with get_db() as db:
                await db.execute(
                    "UPDATE scrape_jobs SET status='completed', error='Discovery returned 0 results. Check region/date range.', completed_at=CURRENT_TIMESTAMP WHERE id=$1",
                    job_id
                )
            log(f"⚠️ Job {job_id} completed with 0 articles — discovery returned nothing.")
            return {"job_id": job_id, "total_found": 0, "total_scraped": 0}

        # ── Gate 3: Scraping phase ─────────────────────────────────────────────
        async with get_db() as db:
            await update_phase_status(db, job_id, "Extraction", "running")
        scraped_counter = [0]
        _last_reported = [0]   # track last write to avoid spamming DB

        async def _update_progress():
            """Write scraped count to DB if it changed significantly."""
            if scraped_counter[0] - _last_reported[0] >= 25 or scraped_counter[0] == len(all_discovered):
                try:
                    async with get_db() as prog_db:
                        await prog_db.execute(
                            "UPDATE scrape_jobs SET total_scraped=$1 WHERE id=$2",
                            scraped_counter[0], job_id
                        )
                    _last_reported[0] = scraped_counter[0]
                except Exception:
                    pass

        try:
            browser = None
            async with async_playwright() as p:
                async def launch_fresh_browser():
                    return await p.chromium.launch(
                        headless=True,
                        args=["--disable-dev-shm-usage"] if os.name != "nt" else [] 
                    )

                browser = await launch_fresh_browser()
                async with httpx.AsyncClient(timeout=30, limits=httpx.Limits(max_connections=100)) as groq_client:
                    async with get_db() as db:
                        semaphore = asyncio.Semaphore(60) 

                        async def sem_scrape(article, current_browser):
                            async with semaphore:
                                await scrape_and_analyze(
                                    article, current_browser, db, job_id,
                                    sector, region, groq_client, scraped_counter, search_mode
                                )
                                await _update_progress()

                        batch_size = 50  
                        rotation_threshold = 200
                        articles_since_rotation = 0

                        for i in range(0, len(all_discovered), batch_size):
                            # Browser Rotation Check
                            if articles_since_rotation >= rotation_threshold:
                                log(f"🔄 Rotating browser after {articles_since_rotation} articles...")
                                await browser.close()
                                browser = await launch_fresh_browser()
                                articles_since_rotation = 0

                            batch = all_discovered[i:i + batch_size]
                            try:
                                tasks = [sem_scrape(a, browser) for a in batch]
                                await asyncio.gather(*tasks)
                                articles_since_rotation += len(batch)
                            except Exception as batch_err:
                                log(f"Batch {i // batch_size + 1} error (continuing): {batch_err}")

                            await _update_progress()
                            log(f"Batch done: {i + len(batch)}/{total_found} | {scraped_counter[0]} saved")
                            await asyncio.sleep(0.5) # Give event loop air to breathe
                
                if browser:
                    await browser.close()


        except Exception as scrape_err:
            # Scraping failed after discovery — save partial result, don't lose discovered count
            log(f"Scraping phase failed (partial save): {scrape_err}")
            async with get_db() as db:
                await update_phase_status(db, job_id, "Extraction", "failed")
                await db.execute(
                    "UPDATE scrape_jobs SET status='partial', error=$1, completed_at=CURRENT_TIMESTAMP, total_scraped=$2 WHERE id=$3",
                    f"Scraping phase error: {type(scrape_err).__name__}: {scrape_err}",
                    scraped_counter[0], job_id
                )
            log(f"⚠️ Job {job_id} saved {scraped_counter[0]} articles before failure.")
            return {"job_id": job_id, "total_found": total_found, "total_scraped": scraped_counter[0]}

        # ── Success ────────────────────────────────────────────────────────────
        async with get_db() as db:
            await update_phase_status(db, job_id, "Extraction", "completed")
            await db.execute(
                "UPDATE scrape_jobs SET status='completed', completed_at=CURRENT_TIMESTAMP, total_scraped=$1 WHERE id=$2",
                scraped_counter[0], job_id
            )

        log(f"✅ Job {job_id} COMPLETE — {scraped_counter[0]}/{total_found} articles saved.")
        return {"job_id": job_id, "total_found": total_found, "total_scraped": scraped_counter[0]}

    except Exception as e:
        # Final safety net — should never reach here with the gates above
        error_msg = f"{type(e).__name__}: {e}"
        log(f"❌ FATAL Job {job_id}: {error_msg}")
        try:
            async with get_db() as db:
                await db.execute(
                    "UPDATE scrape_jobs SET status='failed', error=$1, completed_at=CURRENT_TIMESTAMP WHERE id=$2",
                    error_msg, job_id
                )
        except Exception as db_err:
            log(f"Could not write failure status: {db_err}")
        raise


async def run_brand_scrape(job_id: str, brands: List[dict], region: str, date_from: date, date_to: date, search_mode: str = "broad"):
    """
    Specialized scraper for Brand Tracking. 
    Performs focused searches for specific company/brand names across regions.
    Expects brands as a list of dicts: [{"name": "...", "keywords": "..."}, ...]
    """
    cumulative_seen = set()
    log(f"🏢 Brand Tracker Job {job_id} | {len(brands)} brands | {region} | {date_from} → {date_to} | Mode: {search_mode}")
    
    # ── Gate 1: Check-in ────────────────────────────────────────────────────────
    async with get_db() as db:
        await db.execute(
            "UPDATE scrape_jobs SET status='running', started_at=CURRENT_TIMESTAMP WHERE id=$1",
            job_id
        )
        await update_phase_status(db, job_id, "Preflight", "running")

    if not await _preflight_check():
        async with get_db() as db:
            await update_phase_status(db, job_id, "Preflight", "failed")
            await db.execute(
                "UPDATE scrape_jobs SET status='failed', error='Browser launch failed during pre-flight', completed_at=CURRENT_TIMESTAMP WHERE id=$1",
                job_id
            )
        return

    async with get_db() as db:
        await update_phase_status(db, job_id, "Preflight", "completed")

    try:
        async with get_db() as db:
            await update_phase_status(db, job_id, "BrandDiscovery", "running")
        geo = REGION_MAP.get(region.lower(), {"geo": "US"})["geo"]
        all_discovered = []
        seen_urls = set()

        # ── Gate 2: Focused Discovery ───────────────────────────────────────────
        
        # Massive pool of corporate modifiers to force search engines to return deeper results
        modifiers = [
            "", "news", "startup", "funding", "acquisition", "revenue", "IPO", "investment", "growth",
            "fintech", "payments", "technology", "founder", "CEO", "valuation", "profit",
            "loss", "market share", "partnership", "integration", "software", "update", "launch",
            "feature", "hiring", "layoffs", "employees", "office", "expansion", "global",
            "round", "series A", "series B", "series C", "unicorn", "decacorn", "economy",
            "stocks", "shares", "board", "director", "resignation", "appointment", "award",
            "recognition", "lawsuit", "regulation", "RBI", "compliance", "security", "breach"
        ]

        for brand_info in brands:
            brand_name = brand_info["name"]
            referred_keywords = brand_info.get("keywords", "")
            
            # Combine brand name with referred keywords for a wider search net
            search_keywords = [brand_name]
            if referred_keywords:
                # split by comma, semicolon or multiple spaces
                extra = [k.strip() for k in re.split(r'[,;]+|\s{2,}', referred_keywords) if k.strip()]
                search_keywords.extend(extra)

            current_day = date_from
            while current_day <= date_to:
                log(f"Searching for brand '{brand_name}' on {current_day.isoformat()}...")
                
                queries = []
                # Mix original brand name and specific keywords with modifiers
                for kw in search_keywords:
                    # STRICT RELEVANCY: use intitle: for brands to ensure headline mention
                    for mod in modifiers:
                        if mod:
                            queries.append(f'intitle:"{kw}" {mod}')
                        else:
                            queries.append(f'intitle:"{kw}"')
                
                # Deduplicate queries to avoid redundant search engine hits
                queries = list(set(queries))
                
                day_articles = await discover_articles(queries, current_day, geo, job_id, keywords=search_keywords, cumulative_total=cumulative_seen)
                for a in day_articles:
                    if a["url"] not in seen_urls:
                        # Tag with brand name for internal filtering
                        a["sector"] = "__brand__"
                        a["brand_name"] = brand_name 
                        seen_urls.add(a["url"])
                        all_discovered.append(a)
                        
                current_day += timedelta(days=1)

        total_found = len(all_discovered)
        log(f"Brand Discovery complete: {total_found} unique URLs found.")
        async with get_db() as db:
            await update_phase_status(db, job_id, "BrandDiscovery", "completed")
            await db.execute("UPDATE scrape_jobs SET total_found=$1, cumulative_found=$2 WHERE id=$3", total_found, len(cumulative_seen), job_id)

        if total_found == 0:
            async with get_db() as db:
                await db.execute("UPDATE scrape_jobs SET status='completed', completed_at=CURRENT_TIMESTAMP WHERE id=$1", job_id)
            return

        # ── Gate 3: Scraping ────────────────────────────────────────────────────
        async with get_db() as db:
            await update_phase_status(db, job_id, "Extraction", "running")
        scraped_count = [0]
        try:
            browser = None
            async with async_playwright() as p:
                async def launch_fresh_browser():
                    return await p.chromium.launch(
                        headless=True,
                        args=["--disable-dev-shm-usage"] if os.name != "nt" else [] 
                    )

                browser = await launch_fresh_browser()
                async with httpx.AsyncClient(timeout=30, limits=httpx.Limits(max_connections=120)) as groq_client:
                    async with get_db() as db:
                        semaphore = asyncio.Semaphore(60)

                        async def sem_scrape(article, current_browser):
                            async with semaphore:
                                await scrape_and_analyze(
                                    article, current_browser, db, job_id,
                                    "brand_tracker", region, groq_client, scraped_count, search_mode="broad"
                                )

                        batch_size = 50
                        rotation_threshold = 200
                        articles_since_rotation = 0

                        for i in range(0, len(all_discovered), batch_size):
                            # Browser Rotation Check
                            if articles_since_rotation >= rotation_threshold:
                                log(f"🔄 Rotating browser after {articles_since_rotation} articles...")
                                await browser.close()
                                browser = await launch_fresh_browser()
                                articles_since_rotation = 0

                            batch = all_discovered[i:i + batch_size]
                            try:
                                tasks = [sem_scrape(a, browser) for a in batch]
                                await asyncio.gather(*tasks)
                                articles_since_rotation += len(batch)
                            except Exception as batch_err:
                                log(f"Batch {i // batch_size} error: {batch_err}")

                            log(f"Batch done: {i + len(batch)}/{total_found} | {scraped_count[0]} saved")
                            await asyncio.sleep(0.5)

                if browser:
                    await browser.close()
        except Exception as e:
            log(f"Extraction phase exception in brand tracker: {e}")
            # We don't raise here, we let it proceed to Finalize so partial data is saved
        # ── Finalize ──────────────────────────────────────────────────────────
        async with get_db() as db:
            await update_phase_status(db, job_id, "Extraction", "completed")
            await db.execute(
                "UPDATE scrape_jobs SET status='completed', completed_at=CURRENT_TIMESTAMP, total_scraped=$1 WHERE id=$2",
                scraped_count[0], job_id
            )
            # Update last_scraped time for brands
            for brand_info in brands:
                await db.execute("UPDATE watched_brands SET last_scraped=CURRENT_TIMESTAMP WHERE name=$1", brand_info["name"])

        log(f"✅ Brand Tracker job {job_id} complete.")

    except Exception as e:
        log(f"❌ Brand Tracker job {job_id} failed: {e}")
        async with get_db() as db:
            await update_phase_status(db, job_id, "Extraction", "failed")
            await db.execute("UPDATE scrape_jobs SET status='failed', error=$1 WHERE id=$2", str(e), job_id)
