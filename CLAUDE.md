# CLAUDE.md — Lead Generator (GMB Scraper)

Project notes for AI assistants working in this repo. Read before writing code so you
**reuse** the helpers below instead of re-implementing them.

## Project shape
- `app.py` — Flask server + Playwright (headless Chromium) scraper for Google Maps / GMB listings.
- `index.html` — single-page vanilla HTML/CSS/JS frontend: search form, results table, CSV export.
- No build step, no package manager manifest; run with `python app.py` → http://localhost:5000.

## Reusable Functions

Reuse these rather than writing new equivalents. Keep their security guarantees intact.

### Backend — `app.py`
| Function | Signature | What it does |
|---|---|---|
| `extract_email` | `extract_email(page) -> str` | Extracts a contact email from a Playwright page: scans `mailto:` hrefs first, then regex-scans the first ~1 MB of `page.content()`. Returns the first valid email or `"N/A"`. |
| `_is_valid_email` | `_is_valid_email(addr) -> bool` | Email validator. Requires `EMAIL_RE.fullmatch`, then rejects known junk **domains** (exact or subdomain match against `_EMAIL_JUNK`) and image/asset filenames (`_EMAIL_BAD_EXT`). Used by both the mailto and regex-scan paths so stored values are always clean. |
| `_is_safe_web_url` | `_is_safe_web_url(url) -> bool` | **SSRF egress guard** — call before navigating to any scraped/untrusted URL. Allows only `http`/`https`, resolves the host via `socket.getaddrinfo`, and rejects if **any** resolved IP is private / loopback / link-local / reserved / multicast / unspecified (blocks `127.0.0.1`, `169.254.169.254` metadata, RFC1918, etc.). Fail-closed. Residual: DNS-rebinding/TOCTOU not closed (accepted for a local tool). |
| `_place_key` | `_place_key(href) -> str` | Stable per-business dedupe key: the Google place CID (`0x…:0x…`) from the URL, else the `/maps/place/<name>` path. Use for deduping the same place across area tiles and across runs. |
| `_load_scraped_keys` | `_load_scraped_keys() -> set` | Place-keys already appended to `LEADS_FILE` in earlier runs (via each record's `Google Maps` field), for cross-run dedupe. Empty set if the file is absent/unreadable. |

Supporting constants in `app.py`: `EMAIL_RE` (compiled, linear-time, non-nested classes — do not add nested quantifiers), `_EMAIL_JUNK` (registrable junk domains), `_EMAIL_BAD_EXT` (asset extensions), `GRID`/`TILE_STEP`/`TILE_ZOOM` (area-tiling grid; `GRID=1` = single search), `CANARY_N` (empty-extraction bail-out threshold), `LEADS_FILE` (append-only NDJSON of every scraped business — delete to reset dedupe/history).

### Frontend — `index.html`
| Function | Signature | What it does |
|---|---|---|
| `escapeHtml` | `escapeHtml(s) -> string` | Escapes `& < > " '` for safe insertion into HTML/attributes. Use for **any** scraped value rendered via `innerHTML`. |
| `emailCell` | `emailCell(v) -> string` | Renders a results-table email cell safely: validates `v` against a strict email regex (forbids whitespace/`<>"'`), then `escapeHtml`s it before building a `mailto:` link. Returns `—` for `N/A`/malformed. Pattern to copy for any other scraped-data cell. |

## Conventions
- Missing values use the string `"N/A"` in backend dicts; the frontend renders those as `—`.
- The `biz` dict key order in `app.py` controls CSV column order (`exportCSV` is key-driven).
- Never interpolate scraped strings into `innerHTML` or `href` unescaped — route through `escapeHtml`/`emailCell`.

## Known pre-existing issues (not yet fixed — out of scope of the email feature)
- Stored XSS: columns other than Email still insert scraped values into `innerHTML` unescaped (`escapeHtml` exists — apply it).
- CSV formula injection: `exportCSV` does not neutralize leading `= + - @`.
- `app.run(debug=True)`: Werkzeug debugger RCE risk if ever bound beyond localhost.
- Extraction depends on Google's obfuscated CSS class names (`h1.DUwDvf`, `div.F7nice`, …) which rotate; a break yields all-`N/A`. Partially mitigated: a `CANARY_N`-listing canary in `scrape_google_maps` now emits a `{"type":"error"}` instead of silently returning empty rows — but the field selectors themselves still need manual updating when they rotate.
- Area tiling (`GRID`) runs `GRID×GRID` Google searches per scrape → higher block risk and longer runs than a single search; a mid-tiling `/sorry/` block keeps whatever was already collected rather than aborting.
