#!/usr/bin/env python3
"""
file_hunter.py — Web crawler for locating files by name or fuzzy match
across publicly indexable pages and open directories.

Usage:
    python file_hunter.py --query "annual_report_2025.pdf" --seeds seeds.txt
    python file_hunter.py --query "budget" --ext .xlsx .csv --depth 4 --threads 20
    python file_hunter.py --query "network_diagram" --ext .pdf .vsd --no-robots

Options:
    --query       Target filename or keyword to search for (required)
    --ext         File extensions to match (default: .pdf .docx .xlsx .zip .csv)
    --depth       Max crawl depth from each seed (default: 3)
    --threads     Concurrent worker threads (default: 15)
    --timeout     Request timeout in seconds (default: 10)
    --delay       Delay between requests per domain in seconds (default: 1.0)
    --seeds       Path to a text file of seed URLs, one per line
    --output      Output file path for results (default: results.json + results.csv)
    --no-robots   Disable robots.txt compliance (use responsibly)
    --fuzzy       Fuzzy match threshold 0-100 (default: 70, set 100 for exact)
    --max-urls    Max total URLs to visit (default: 50000)
    --search-dorks  Use Google/Bing dork-style seed generation for the query
"""

import argparse
import csv
import json
import logging
import re
import sys
import time
import threading
from collections import defaultdict, deque
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse, unquote
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

# ── Optional fuzzy matching ──────────────────────────────────────────────────
try:
    from rapidfuzz import fuzz
    FUZZY_AVAILABLE = True
except ImportError:
    try:
        from difflib import SequenceMatcher
        FUZZY_AVAILABLE = "difflib"
    except ImportError:
        FUZZY_AVAILABLE = False

# ── Logging setup ────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("file_hunter.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("file_hunter")

# ── Default seed URLs (open directories, search indexes, FTP mirrors) ────────
DEFAULT_SEEDS = [
    # Open directory indexes
    "https://the-eye.eu/public/",
    "https://archive.org/search",
    "https://ftp.gnu.org/",
    "https://mirrors.edge.kernel.org/pub/",
    # General search (non-JS entry points)
    "https://search.marginalia.nu/",
    "https://wiby.me/",
    # Document repositories
    "https://www.scribd.com/search",
    "https://issuu.com/search",
    "https://docslib.org/",
    # Government / academic open data
    "https://data.gov/",
    "https://data.gov.au/",
    "https://opendata.un.org/",
    "https://data.worldbank.org/",
    # Pacific / PNG relevant
    "https://www.ncc.gov.pg/",
    "https://www.png.gov.pg/",
    "https://statistics.gov.pg/",
]

FILE_EXTENSIONS = {".pdf", ".docx", ".xlsx", ".xls", ".csv", ".zip",
                   ".rar", ".7z", ".txt", ".doc", ".pptx", ".ppt",
                   ".odt", ".ods", ".odp", ".json", ".xml", ".tar",
                   ".gz", ".mp4", ".mp3", ".iso", ".exe", ".deb", ".rpm"}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (compatible; FileHunterBot/1.0; "
        "+https://github.com/wantekpng/file-hunter)"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


# ── Fuzzy matching helpers ───────────────────────────────────────────────────

def fuzzy_score(a: str, b: str) -> int:
    """Return a 0-100 similarity score between two strings."""
    a, b = a.lower(), b.lower()
    if FUZZY_AVAILABLE is True:
        return fuzz.partial_ratio(a, b)
    elif FUZZY_AVAILABLE == "difflib":
        return int(SequenceMatcher(None, a, b).ratio() * 100)
    else:
        # Fallback: substring check
        return 100 if a in b or b in a else 0


def filename_from_url(url: str) -> str:
    path = urlparse(url).path
    return unquote(path.split("/")[-1]) if "/" in path else unquote(path)


# ── Robots.txt cache ─────────────────────────────────────────────────────────

class RobotsCache:
    def __init__(self, timeout: int = 10):
        self._cache: dict[str, RobotFileParser] = {}
        self._lock = threading.Lock()
        self._timeout = timeout

    def allowed(self, url: str, user_agent: str = "*") -> bool:
        parsed = urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        with self._lock:
            if base not in self._cache:
                rp = RobotFileParser()
                rp.set_url(f"{base}/robots.txt")
                try:
                    rp.read()
                except Exception:
                    rp.allow_all = True
                self._cache[base] = rp
            return self._cache[base].can_fetch(user_agent, url)


# ── Domain rate limiter ──────────────────────────────────────────────────────

class DomainThrottle:
    def __init__(self, delay: float = 1.0):
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()
        self._delay = delay

    def wait(self, domain: str):
        with self._lock:
            last = self._last.get(domain, 0)
            elapsed = time.time() - last
            if elapsed < self._delay:
                time.sleep(self._delay - elapsed)
            self._last[domain] = time.time()


# ── Result store ─────────────────────────────────────────────────────────────

class ResultStore:
    def __init__(self):
        self._lock = threading.Lock()
        self.results: list[dict] = []
        self._seen_urls: set[str] = set()

    def add(self, record: dict):
        with self._lock:
            if record["download_url"] not in self._seen_urls:
                self._seen_urls.add(record["download_url"])
                self.results.append(record)
                log.info(
                    f"[FOUND] {record['filename']}  "
                    f"score={record['match_score']}  "
                    f"{record['download_url']}"
                )

    def count(self) -> int:
        with self._lock:
            return len(self.results)


# ── Core crawler ─────────────────────────────────────────────────────────────

class FileHunter:
    def __init__(self, args: argparse.Namespace):
        self.query = args.query
        self.extensions = set(args.ext)
        self.max_depth = args.depth
        self.threads = args.threads
        self.timeout = args.timeout
        self.delay = args.delay
        self.respect_robots = not args.no_robots
        self.fuzzy_threshold = args.fuzzy
        self.max_urls = args.max_urls
        self.output_base = args.output

        self.seeds = self._load_seeds(args.seeds)
        self.robots = RobotsCache(timeout=self.timeout)
        self.throttle = DomainThrottle(delay=self.delay)
        self.store = ResultStore()

        self._visited: set[str] = set()
        self._visited_lock = threading.Lock()
        self._queue: deque[tuple[str, int]] = deque()
        self._queue_lock = threading.Lock()
        self._queue_semaphore = threading.Semaphore(0)
        self._active_workers = 0
        self._active_lock = threading.Lock()
        self._stop_event = threading.Event()

    # ── Seed loading ─────────────────────────────────────────────────────────

    def _load_seeds(self, seeds_file: Optional[str]) -> list[str]:
        seeds = list(DEFAULT_SEEDS)
        if seeds_file:
            try:
                with open(seeds_file) as f:
                    for line in f:
                        line = line.strip()
                        if line and not line.startswith("#"):
                            seeds.append(line)
                log.info(f"Loaded {seeds_file}")
            except FileNotFoundError:
                log.warning(f"Seeds file not found: {seeds_file}")

        # Generate search-engine-style seed URLs for the query
        encoded = requests.utils.quote(self.query)
        seeds += [
            f"https://search.marginalia.nu/search?q={encoded}+filetype:pdf",
            f"https://wiby.me/?q={encoded}",
            f"https://archive.org/search?query={encoded}",
            f"https://ftp.icm.edu.pl/",
            f"https://ftp.acc.umu.se/",
            # Common open-directory patterns
            f"https://index-of.co.uk/?q={encoded}",
            f"https://the-eye.eu/public/?q={encoded}",
        ]
        log.info(f"Total seed URLs: {len(seeds)}")
        return seeds

    # ── URL helpers ──────────────────────────────────────────────────────────

    def _normalize(self, url: str) -> str:
        p = urlparse(url)
        return p._replace(fragment="", query="").geturl()

    def _is_same_or_subdomain(self, url: str, base: str) -> bool:
        return urlparse(url).netloc == urlparse(base).netloc

    def _should_visit(self, url: str) -> bool:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        # Skip extremely large known binary paths
        skip_patterns = [".git", "/cgi-bin/", "mailto:", "javascript:",
                         "tel:", "?C=", "&C=", "?O=", "&O="]
        if any(p in url for p in skip_patterns):
            return False
        return True

    def _is_file_url(self, url: str) -> bool:
        path = urlparse(url).path.lower()
        return any(path.endswith(ext) for ext in self.extensions)

    # ── Match evaluation ─────────────────────────────────────────────────────

    def _evaluate_link(self, url: str, link_text: str = "") -> Optional[dict]:
        fname = filename_from_url(url)
        if not fname:
            return None

        score_url = fuzzy_score(self.query, fname)
        score_text = fuzzy_score(self.query, link_text) if link_text else 0
        score = max(score_url, score_text)

        if score < self.fuzzy_threshold:
            return None

        return {
            "filename": fname,
            "download_url": url,
            "match_score": score,
            "matched_on": "url" if score_url >= score_text else "link_text",
            "link_text": link_text.strip()[:120],
            "discovered_at": datetime.utcnow().isoformat(),
        }

    # ── Page fetcher ─────────────────────────────────────────────────────────

    def _fetch(self, url: str) -> Optional[str]:
        domain = urlparse(url).netloc
        self.throttle.wait(domain)
        try:
            resp = requests.get(
                url,
                headers=HEADERS,
                timeout=self.timeout,
                allow_redirects=True,
                stream=False,
            )
            ct = resp.headers.get("content-type", "")
            if "text/html" not in ct and "text/plain" not in ct:
                return None
            if resp.status_code == 200:
                return resp.text
        except requests.RequestException as e:
            log.debug(f"Fetch failed {url}: {e}")
        return None

    # ── Page parser ──────────────────────────────────────────────────────────

    def _parse(self, html: str, base_url: str, depth: int) -> list[str]:
        """Extract links from page. Returns new page URLs to enqueue."""
        soup = BeautifulSoup(html, "html.parser")
        new_pages = []

        for tag in soup.find_all("a", href=True):
            href = tag["href"].strip()
            if not href:
                continue
            abs_url = urljoin(base_url, href)
            abs_url = self._normalize(abs_url)

            if not self._should_visit(abs_url):
                continue

            link_text = tag.get_text(strip=True)

            # Direct file link
            if self._is_file_url(abs_url):
                match = self._evaluate_link(abs_url, link_text)
                if match:
                    match["source_page"] = base_url
                    self.store.add(match)
                continue

            # Page to crawl further
            if depth < self.max_depth:
                new_pages.append(abs_url)

        # Also scan raw text for file-like URLs (open directory listings)
        raw_links = re.findall(
            r'https?://[^\s"\'<>]+?'
            + r'(?:' + "|".join(re.escape(e) for e in self.extensions) + r')',
            html,
            re.IGNORECASE,
        )
        for raw in raw_links:
            raw = self._normalize(raw)
            match = self._evaluate_link(raw, "")
            if match:
                match["source_page"] = base_url
                self.store.add(match)

        return new_pages

    # ── Worker ───────────────────────────────────────────────────────────────

    def _worker(self):
        while not self._stop_event.is_set():
            self._queue_semaphore.acquire(timeout=2)
            if self._stop_event.is_set():
                break

            with self._queue_lock:
                if not self._queue:
                    continue
                url, depth = self._queue.popleft()

            with self._active_lock:
                self._active_workers += 1

            try:
                with self._visited_lock:
                    if url in self._visited:
                        continue
                    self._visited.add(url)

                if self.respect_robots and not self.robots.allowed(url):
                    log.debug(f"robots.txt blocked: {url}")
                    continue

                with self._visited_lock:
                    total = len(self._visited)
                if total >= self.max_urls:
                    self._stop_event.set()
                    break

                if total % 500 == 0:
                    log.info(
                        f"Progress: {total} URLs visited, "
                        f"{self.store.count()} files found"
                    )

                html = self._fetch(url)
                if html:
                    new_pages = self._parse(html, url, depth)
                    with self._queue_lock:
                        for page in new_pages:
                            with self._visited_lock:
                                if page not in self._visited:
                                    self._queue.append((page, depth + 1))
                                    self._queue_semaphore.release()

            except Exception as e:
                log.debug(f"Worker error on {url}: {e}")
            finally:
                with self._active_lock:
                    self._active_workers -= 1

    # ── Main runner ──────────────────────────────────────────────────────────

    def run(self):
        log.info(f"FileHunter starting")
        log.info(f"  Query      : {self.query}")
        log.info(f"  Extensions : {', '.join(sorted(self.extensions))}")
        log.info(f"  Depth      : {self.max_depth}")
        log.info(f"  Threads    : {self.threads}")
        log.info(f"  Fuzzy >= {self.fuzzy_threshold}")
        log.info(f"  Max URLs   : {self.max_urls}")
        log.info(f"  Robots.txt : {'ON' if self.respect_robots else 'OFF'}")

        # Seed the queue
        for seed in self.seeds:
            self._queue.append((seed, 0))
            self._queue_semaphore.release()

        workers = []
        for _ in range(self.threads):
            t = threading.Thread(target=self._worker, daemon=True)
            t.start()
            workers.append(t)

        try:
            for t in workers:
                t.join()
        except KeyboardInterrupt:
            log.info("Interrupted by user. Saving results...")
            self._stop_event.set()

        self._save_results()

    # ── Output ───────────────────────────────────────────────────────────────

    def _save_results(self):
        results = sorted(
            self.store.results,
            key=lambda r: r["match_score"],
            reverse=True,
        )

        # JSON
        json_path = f"{self.output_base}.json"
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2, ensure_ascii=False)

        # CSV
        csv_path = f"{self.output_base}.csv"
        if results:
            with open(csv_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=results[0].keys())
                writer.writeheader()
                writer.writerows(results)

        # Summary to stdout
        print("\n" + "=" * 70)
        print(f"  FileHunter Results — query: '{self.query}'")
        print("=" * 70)
        print(f"  Total URLs visited : {len(self._visited)}")
        print(f"  Files found        : {len(results)}")
        print(f"  Results saved to   : {json_path}")
        print(f"                       {csv_path}")
        print("=" * 70)

        if results:
            print("\n  Top 20 matches:\n")
            for r in results[:20]:
                print(
                    f"  [{r['match_score']:3d}]  {r['filename']}\n"
                    f"         {r['download_url']}\n"
                )
        else:
            print("\n  No matching files found. Try:\n"
                  "    - Lowering --fuzzy threshold\n"
                  "    - Adding more --seeds\n"
                  "    - Increasing --depth\n"
                  "    - Adding more --ext types\n")


# ── CLI entry point ──────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="FileHunter: web crawler for locating files by name",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    p.add_argument("--query", required=True,
                   help="Filename or keyword to search for")
    p.add_argument("--ext", nargs="+",
                   default=[".pdf", ".docx", ".xlsx", ".zip", ".csv", ".txt"],
                   help="File extensions to match")
    p.add_argument("--depth", type=int, default=3,
                   help="Max crawl depth from each seed URL (default: 3)")
    p.add_argument("--threads", type=int, default=15,
                   help="Concurrent worker threads (default: 15)")
    p.add_argument("--timeout", type=int, default=10,
                   help="Request timeout in seconds (default: 10)")
    p.add_argument("--delay", type=float, default=1.0,
                   help="Per-domain request delay in seconds (default: 1.0)")
    p.add_argument("--seeds", type=str, default=None,
                   help="Path to seeds file (one URL per line)")
    p.add_argument("--output", type=str, default="results",
                   help="Output file base name (default: results)")
    p.add_argument("--no-robots", action="store_true",
                   help="Disable robots.txt compliance")
    p.add_argument("--fuzzy", type=int, default=70,
                   help="Fuzzy match threshold 0-100 (default: 70)")
    p.add_argument("--max-urls", type=int, default=50000,
                   help="Max total URLs to visit (default: 50000)")
    return p


def main():
    parser = build_parser()
    args = parser.parse_args()

    # Validate
    if not args.query.strip():
        parser.error("--query cannot be empty")
    if not (0 <= args.fuzzy <= 100):
        parser.error("--fuzzy must be between 0 and 100")

    # Normalise extensions
    args.ext = [e if e.startswith(".") else f".{e}" for e in args.ext]

    hunter = FileHunter(args)
    hunter.run()


if __name__ == "__main__":
    main()
