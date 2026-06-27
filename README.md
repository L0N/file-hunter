# FileHunter

A multi-threaded web crawler that locates files by name or keyword across publicly indexable pages and open directories. Supports fuzzy matching, robots.txt compliance, per-domain rate limiting, and outputs results as JSON and CSV.

## Features

- **Fuzzy matching** — finds files even when names are slightly different (via `rapidfuzz` or stdlib `difflib`)
- **Concurrent crawling** — configurable thread pool for fast parallel fetching
- **robots.txt compliance** — respects crawl rules by default (disable with `--no-robots`)
- **Per-domain rate limiting** — polite delay between requests to the same domain
- **Customisable seeds** — supply a seeds file or rely on built-in open-directory defaults
- **Dual output** — saves results as both `results.json` and `results.csv`, sorted by match score
- **Live logging** — progress updates to stdout and `file_hunter.log`

## Requirements

- Python 3.10+

Install dependencies:

```bash
pip install -r requirements.txt
```

| Package | Purpose |
|---|---|
| `requests` | HTTP fetching |
| `beautifulsoup4` | HTML parsing |
| `rapidfuzz` | Fast fuzzy string matching (optional but recommended) |
| `lxml` | Faster HTML parser backend for BeautifulSoup |

> `rapidfuzz` is optional. If missing, the crawler falls back to `difflib`, and if that is unavailable, uses a simple substring check.

## Usage

```bash
python file_hunter.py --query "annual_report_2025.pdf" --seeds seeds.txt
python file_hunter.py --query "budget" --ext .xlsx .csv --depth 4 --threads 20
python file_hunter.py --query "network_diagram" --ext .pdf .vsd --no-robots
```

### Options

| Flag | Default | Description |
|---|---|---|
| `--query` | *(required)* | Filename or keyword to search for |
| `--ext` | `.pdf .docx .xlsx .zip .csv .txt` | File extensions to match |
| `--depth` | `3` | Max crawl depth from each seed URL |
| `--threads` | `15` | Number of concurrent worker threads |
| `--timeout` | `10` | Request timeout in seconds |
| `--delay` | `1.0` | Per-domain delay between requests (seconds) |
| `--seeds` | — | Path to a seeds file (one URL per line) |
| `--output` | `results` | Base name for output files |
| `--no-robots` | off | Disable robots.txt compliance |
| `--fuzzy` | `70` | Match threshold 0–100 (100 = exact match only) |
| `--max-urls` | `50000` | Maximum total URLs to visit |

## Seeds File

Create or edit `seeds.txt` to control where the crawler starts. Lines beginning with `#` are ignored.

```
# My target sites
https://example.com/documents/
https://data.gov/
```

The crawler also appends query-derived search URLs automatically (archive.org, Marginalia, Wiby, FTP mirrors).

## Output

After a run, two files are written to the current directory:

- `results.json` — full records sorted by match score (descending)
- `results.csv` — same data in spreadsheet-friendly format
- `file_hunter.log` — full crawl log

Each result record contains:

```json
{
  "filename": "annual_report_2025.pdf",
  "download_url": "https://example.com/docs/annual_report_2025.pdf",
  "match_score": 95,
  "matched_on": "url",
  "link_text": "Annual Report 2025",
  "source_page": "https://example.com/docs/",
  "discovered_at": "2025-06-01T12:34:56.789000"
}
```

## Responsible Use

- robots.txt is respected by default. Use `--no-robots` only on sites you are authorised to crawl.
- The default delay of 1 second per domain keeps request rates polite.
- Do not use this tool for mass scraping of sites that prohibit it in their terms of service.

## License

MIT
