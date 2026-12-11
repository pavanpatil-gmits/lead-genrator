from flask import Flask, request, jsonify, send_from_directory, Response, stream_with_context
from playwright.sync_api import sync_playwright
from urllib.parse import urlparse
import time, re, socket, ipaddress, sys, json, threading, queue, csv, os

# Windows consoles default to cp1252, which can't encode the emoji in the
# status prints below → UnicodeEncodeError crashes the server at startup.
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

app = Flask(__name__, static_folder=".")


class ScraperBlocked(Exception):
    """Raised when Google serves its 'unusual traffic' / sorry page."""


@app.route("/")
def index():
    return send_from_directory(".", "index.html")


_CATEGORIES = None   # cached list of official Google Business Profile category names

def _load_categories():
    """Read the official GBP category names from the bundled CSV (once, cached).
    Returns [] if the file is missing so the dropdown just falls back to free text."""
    global _CATEGORIES
    if _CATEGORIES is None:
        path = os.path.join(os.path.dirname(__file__),
                            "google-business-profile-categories-us-en.csv")
        names = []
        try:
            with open(path, encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    name = (row.get("Category") or "").strip()
                    if name:
                        names.append(name)
        except FileNotFoundError:
            pass
        _CATEGORIES = names
    return _CATEGORIES


@app.route("/categories")
def categories():
    return jsonify(_load_categories())

@app.route("/scrape", methods=["POST"])
def scrape():
    body     = request.get_json(silent=True) or {}
    keyword  = body.get("keyword", "restaurants")
    location = body.get("location", "Ahmedabad")

    # Stream newline-delimited JSON (NDJSON) so the browser renders each business
    # the moment it's scraped, instead of waiting for the whole (slow) run.
    def generate():
        count = 0
        try:
            for event in scrape_google_maps(keyword, location):
                if event.get("type") == "result":
                    count += 1
                yield json.dumps(event) + "\n"
        except ScraperBlocked as e:
            yield json.dumps({"type": "error", "message": str(e)}) + "\n"
            return
        yield json.dumps({"type": "done", "count": count}) + "\n"

    return Response(stream_with_context(generate()),
                    mimetype="application/x-ndjson")


# ── Email extraction helpers ─────────────────────────────────────────────
# Standard "good enough for contact scraping" email pattern. Only simple
# character classes with single `+` quantifiers (no nesting) → linear-time,
# not catastrophically backtracking; extract_email also length-caps its input.
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

# Registrable junk DOMAINS that mark an address as noise rather than a real
# contact email (analytics/error tracking, site-builder internals,
# placeholders, CDNs). Matched against the domain part only — domain == junk
# or domain.endswith("." + junk) — so real leads like mydomain.com or
# x@myemail.company are NOT wrongly rejected.
_EMAIL_JUNK = (
    "sentry.io", "wixpress.com", "example.com", "example.org", "example.net",
    "placeholder.com", "yourdomain.com", "domain.com", "email.com",
    "test.com", "wix.com", "schema.org", "w3.org", "googleapis.com",
    "gstatic.com", "cloudflare.com", "jquery.com", "bootstrapcdn.com",
)
# Extensions that reveal the "@" match is actually an asset filename
# (e.g. logo@2x.png, sprite@3x.webp) or inlined code, not an address.
_EMAIL_BAD_EXT = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp",
    ".ico", ".css", ".js", ".json", ".woff", ".woff2",
)


def _is_valid_email(addr):
    """Reject image filenames, tracking/placeholder addresses, and other
    false positives. Returns True only for a plausible contact email.

    EMAIL_RE.fullmatch is enforced here so BOTH the mailto: and regex-scan
    paths are validated identically — malformed inputs like
    'John Doe <john@x.com>' and short-TLD 'foo@bar.c' are rejected. The
    retina-asset case (logo@2x.png) is caught by the _EMAIL_BAD_EXT check,
    so no standalone @\\d+x test is needed (it wrongly dropped info@2xtech.com)."""
    if not addr or not EMAIL_RE.fullmatch(addr):
        return False
    addr_l = addr.lower()
    if addr_l.endswith(_EMAIL_BAD_EXT):
        return False
    local, _, domain = addr_l.partition("@")
    if not local or "." not in domain:
        return False
    # Junk filter matches the DOMAIN only (not a substring of the whole address).
    if any(domain == junk or domain.endswith("." + junk) for junk in _EMAIL_JUNK):
        return False
    return True


def _decode_cfemail(enc):
    """Decode a Cloudflare email-protection token (data-cfemail hex string).
    First byte is the XOR key; each following byte XOR key = one ASCII char.
    Returns "" on any malformed input."""
    try:
        enc = (enc or "").strip()
        key = int(enc[:2], 16)
        return "".join(chr(int(enc[i:i + 2], 16) ^ key) for i in range(2, len(enc), 2))
    except:
        return ""


# Obfuscation patterns: info [at] acme [dot] com  →  info@acme.com. Only the
# bracketed/parenthesised forms (rare in normal prose) are normalised, so we
# don't turn ordinary "meet at noon" text into bogus addresses.
_OBF_AT  = re.compile(r"\s*[\[({<]\s*at\s*[\])}>]\s*", re.I)
_OBF_DOT = re.compile(r"\s*[\[({<]\s*dot\s*[\])}>]\s*", re.I)


def extract_email(page):
    """Find a business contact email from the website page.

    In order of signal strength: mailto: hrefs, Cloudflare-obfuscated addresses
    (data-cfemail), a plain regex scan, then a scan after de-obfuscating
    [at]/[dot] and &#64; style tricks. Every candidate passes _is_valid_email().
    Returns the first good email or "N/A"."""
    try:
        mailtos = page.eval_on_selector_all(
            "a[href^='mailto:']",
            "els => els.map(e => e.getAttribute('href') || '')"
        )
        for href in mailtos:
            addr = href.split("mailto:", 1)[-1].split("?")[0].strip()
            if _is_valid_email(addr):
                return addr
    except:
        pass

    # Cloudflare email protection — the address is a hex blob, not visible text.
    try:
        encs = page.eval_on_selector_all(
            "[data-cfemail]", "els => els.map(e => e.getAttribute('data-cfemail') || '')")
        for e in encs:
            addr = _decode_cfemail(e)
            if _is_valid_email(addr):
                return addr
    except:
        pass

    try:
        # Cap the scanned HTML (~1 MB) to bound regex work on hostile/huge pages.
        content = page.content()[:1_000_000]
        for m in EMAIL_RE.findall(content):
            if _is_valid_email(m):
                return m

        # Second pass over a de-obfuscated copy (only if an obfuscation marker is present).
        low = content.lower()
        if "&#" in content or any(mk in low for mk in ("[at]", "(at)", "{at}", "<at>", "&commat;")):
            deob = _OBF_AT.sub("@", content)
            deob = _OBF_DOT.sub(".", deob)
            deob = (deob.replace("&#64;", "@").replace("&#064;", "@").replace("&commat;", "@")
                        .replace("&#46;", ".").replace("&#046;", ".").replace("&period;", "."))
            if deob != content:
                for m in EMAIL_RE.findall(deob):
                    if _is_valid_email(m):
                        return m
    except:
        pass
    return "N/A"


def _is_safe_web_url(url):
    """SSRF egress guard for the scraped website href (untrusted input).

    Allows only http/https to a publicly-routable host: parses the host,
    resolves it via socket.getaddrinfo, and rejects if ANY resolved IP is
    private / loopback / link-local / reserved / multicast / unspecified
    (covers 127.0.0.1, 10.0.0.0/8, 172.16/12, 192.168/16, and the
    169.254.169.254 cloud-metadata endpoint). Returns False on a missing
    host or any resolution error. Known residual limit: DNS-rebinding /
    TOCTOU between this check and the goto is not closed — acceptable for a
    local, single-user dev tool."""
    try:
        if not url or not url.strip().lower().startswith(("http://", "https://")):
            return False
        host = urlparse(url.strip()).hostname
        if not host:
            return False
        infos = socket.getaddrinfo(host, None)
        if not infos:
            return False
        for info in infos:
            ip = ipaddress.ip_address(info[4][0])
            if (ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
                return False
        return True
    except:
        return False


def _registrable(host):
    """Last two labels of a host — a cheap 'same site' key.
    shortcut: treats bbc.co.uk as co.uk (ignores multi-part TLDs); fine for a
    best-effort same-site contact-page check, upgrade to a PSL lib if it matters."""
    host = (host or "").lower()
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def _contact_links(page):
    """Up to 2 same-site Contact/About page URLs linked from the current page —
    where a business email usually lives when the homepage has none."""
    try:
        links = page.eval_on_selector_all(
            "a[href]",
            "els => els.map(e => ({href: e.href, text: (e.textContent||'').trim().toLowerCase()}))"
        )
    except:
        return []
    base = _registrable(urlparse(page.url).hostname or "")
    # Global contact pages: EN + common legally-required ones (DE impressum/kontakt,
    # FR mentions-legales, ES contacto) where businesses worldwide put their email.
    keys_href = ("contact", "about", "reach", "get-in-touch", "connect",
                 "impressum", "kontakt", "imprint", "legal", "mentions-legales",
                 "contacto", "contato", "support", "team")
    keys_text = ("contact", "about", "reach us", "get in touch",
                 "impressum", "kontakt", "imprint", "legal notice", "support", "team")
    out, seen = [], set()
    for l in links:
        href = l.get("href") or ""
        if not href.lower().startswith(("http://", "https://")):
            continue
        if _registrable(urlparse(href).hostname or "") != base:
            continue   # same site only — never wander off to an external link
        text = l.get("text") or ""
        if any(k in href.lower() for k in keys_href) or any(k in text for k in keys_text):
            if href not in seen:
                seen.add(href)
                out.append(href)
        if len(out) >= 2:
            break
    return out


def extract_social(page):
    """Find Instagram, Facebook, LinkedIn, Twitter/X links from the business page."""
    instagram = facebook = linkedin = twitter = "N/A"
    try:
        all_links = page.eval_on_selector_all("a[href]", "els => els.map(e => e.href)")
        for link in all_links:
            link = link.lower()
            if "instagram.com" in link and instagram == "N/A":
                instagram = link
            if "facebook.com" in link and "sharer" not in link and facebook == "N/A":
                facebook = link
            if "linkedin.com" in link and linkedin == "N/A":
                linkedin = link
            if ("twitter.com" in link or "x.com" in link) and twitter == "N/A":
                twitter = link
    except:
        pass
    return instagram, facebook, linkedin, twitter


# Append every scraped business here as NDJSON the moment it's found, so a crash
# / closed tab / block mid-run never loses the businesses already collected, and
# re-runs can skip businesses we already have. Grows unbounded — delete it to reset.
LEADS_FILE = os.path.join(os.path.dirname(__file__), "leads.ndjson")

# Google place CID (0x…:0x…) — stable per business, present in both the search-result
# href and the visited listing URL, so it dedupes the same place across tiles and runs.
_PLACE_CID = re.compile(r"0x[0-9a-fA-F]+:0x[0-9a-fA-F]+")


def _place_key(href):
    """Stable dedupe key for a business: its Google place CID when present,
    else the /maps/place/<name> path. Returns '' for empty input."""
    if not href:
        return ""
    m = _PLACE_CID.search(href)
    if m:
        return m.group(0).lower()
    try:
        parts = urlparse(href).path.split("/")   # ['', 'maps', 'place', '<name>', …]
        return "/".join(parts[:4]).lower() or href.split("?")[0].lower()
    except:
        return href.split("?")[0].lower()


def _load_scraped_keys():
    """Place-keys already saved to LEADS_FILE in previous runs (for cross-run
    dedupe). Returns an empty set if the file is absent or unreadable."""
    keys = set()
    try:
        with open(LEADS_FILE, encoding="utf-8") as f:
            for line in f:
                try:
                    k = _place_key(json.loads(line).get("Google Maps", ""))
                except:
                    continue
                if k:
                    keys.add(k)
    except FileNotFoundError:
        pass
    except:
        pass
    return keys


def _extract_listing(browser, listing_url, ua):
    """Scrape one Google Maps listing on its own page. Returns a biz dict, or
    None when the page has no business name. Runs inside a worker thread."""
    page = browser.new_page(user_agent=ua, viewport={"width": 1280, "height": 800})
    page.set_extra_http_headers({"Accept-Language": "en-US,en;q=0.9"})

    def txt(sel):
        try:
            el = page.query_selector(sel)
            return el.inner_text().strip() if el else "N/A"
        except:
            return "N/A"

    try:
        page.goto(listing_url, wait_until="domcontentloaded")
        # Wait only until the business name is present, instead of a blind sleep:
        # faster when the page is ready, and never reads a half-rendered page.
        try:
            page.wait_for_selector("h1.DUwDvf, h1.fontHeadlineLarge", timeout=6000)
        except:
            pass  # unknown/slow layout — proceed; field reads fall back to N/A

        name     = txt("h1.DUwDvf, h1.fontHeadlineLarge")
        category = txt("button.DkEaL")
        rating   = txt("div.F7nice > span > span[aria-hidden='true']")
        reviews  = txt("div.F7nice > span > span[aria-label]")
        address  = txt("button[data-item-id='address'] .Io6YTe")
        phone    = txt("button[data-item-id*='phone'] .Io6YTe")
        website  = txt("a[data-item-id='authority'] .Io6YTe")
        status   = txt("span.ZDu9vd span")
        price    = txt("span.mgr77e")

        # Opening hours
        hours_rows = page.query_selector_all("table.eK4R0e tr")
        hours_list = []
        for row in hours_rows:
            d = row.query_selector("td:first-child")
            t = row.query_selector("td:last-child")
            if d and t:
                hours_list.append(f"{d.inner_text().strip()}: {t.inner_text().strip()}")
        hours = " | ".join(hours_list) if hours_list else txt("div.t39EBf")

        # Social media — check GMB page links
        instagram, facebook, linkedin, twitter = extract_social(page)
        email = "N/A"  # emails live on the business website, not the GMB listing

        # If website found, also check the website for socials + email
        website_url = ""
        try:
            w_el = page.query_selector("a[data-item-id='authority']")
            if w_el:
                website_url = w_el.get_attribute("href") or ""
        except:
            pass

        # Visit the business website (SSRF-guarded) for email + any missing socials.
        # Visiting every site is the intended, inherent cost of email extraction.
        if _is_safe_web_url(website_url):
            page2 = None
            try:
                page2 = browser.new_page()
                page2.goto(website_url, wait_until="domcontentloaded", timeout=8000)
                time.sleep(1.5)
                ig2, fb2, li2, tw2 = extract_social(page2)
                if instagram == "N/A": instagram = ig2
                if facebook  == "N/A": facebook  = fb2
                if linkedin  == "N/A": linkedin  = li2
                if twitter   == "N/A": twitter   = tw2
                if email == "N/A":
                    email = extract_email(page2)
                # Homepage had no email → follow a Contact/About page (where emails
                # usually live). Collect links while still on the homepage, then visit.
                if email == "N/A":
                    for curl in _contact_links(page2):
                        if not _is_safe_web_url(curl):
                            continue
                        try:
                            page2.goto(curl, wait_until="domcontentloaded", timeout=8000)
                            time.sleep(1)
                            email = extract_email(page2)
                            if email != "N/A":
                                break
                        except:
                            continue
            except:
                pass
            finally:
                # Always close page2 so an error mid-visit never leaks pages.
                if page2 is not None:
                    try:
                        page2.close()
                    except:
                        pass

        if not name or name == "N/A":
            return None

        return {
            "Name":        name,
            "Category":    category,
            "Rating":      rating,
            "Reviews":     reviews.replace("(", "").replace(")", "").strip(),
            "Status":      status,
            "Price":       price,
            "Address":     address,
            "Phone":       phone,
            "Email":       email,
            "Website":     website,
            "Instagram":   instagram,
            "Facebook":    facebook,
            "LinkedIn":    linkedin,
            "Twitter/X":   twitter,
            "Hours":       hours if hours else "N/A",
            "Google Maps": page.url,
        }
    finally:
        try:
            page.close()
        except:
            pass


def _scrape_worker(work_q, result_q, ua, stop_event):
    """Worker thread: owns one browser (sync Playwright is single-thread, so each
    worker needs its own), pulls listing URLs off work_q, and pushes
    (index, biz_or_None) onto result_q. Exits on a None sentinel. Once
    stop_event is set (canary bail-out), it drains the queue without scraping."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            while True:
                item = work_q.get()
                if item is None:
                    break
                i, listing_url = item
                if stop_event.is_set():
                    result_q.put((i, None))   # bail-out: drain fast, don't scrape
                    continue
                try:
                    print(f"[{i+1}] Scraping...")
                    biz = _extract_listing(browser, listing_url, ua)
                except Exception as e:
                    print(f"  ❌ Error on listing {i+1}: {e}")
                    biz = None
                result_q.put((i, biz))
        finally:
            browser.close()


def _parallel_extract(listing_urls, ua, workers, stop_event):
    """Yield (index, biz_or_None) for every listing, scraped across `workers`
    threads. Yields in completion order, not input order. Setting stop_event
    makes the remaining listings return None quickly instead of scraping."""
    work_q, result_q = queue.Queue(), queue.Queue()
    for item in enumerate(listing_urls):
        work_q.put(item)
    for _ in range(workers):
        work_q.put(None)   # one stop sentinel per worker

    threads = [threading.Thread(target=_scrape_worker,
                                args=(work_q, result_q, ua, stop_event),
                                daemon=True) for _ in range(workers)]
    for t in threads:
        t.start()
    for _ in range(len(listing_urls)):
        yield result_q.get()
    for t in threads:
        t.join()


def _collect_listing_urls(page, seen, listing_urls):
    """Scroll the current Maps results feed, appending new unique place URLs
    (deduped by place key via `seen`). Yields {"type":"status",…} as it goes.
    Stops after 3 scrolls with nothing new, or Google's end-of-list marker."""
    no_new = 0
    while True:
        try:
            links = page.eval_on_selector_all(
                'a[href*="/maps/place/"]', 'els => els.map(e => e.href)')
        except:
            links = []
        before = len(listing_urls)
        for link in links:
            key = _place_key(link)
            if key and key not in seen:
                seen.add(key)
                listing_urls.append(link)
        new_found = len(listing_urls) - before
        print(f"  → {len(listing_urls)} listings collected (+{new_found} new)")
        yield {"type": "status", "phase": "collect",
               "message": f"Finding businesses… {len(listing_urls)} found",
               "found": len(listing_urls)}

        if new_found == 0:
            no_new += 1
        else:
            no_new = 0

        try:   # Google's explicit "end of list" marker → stop promptly
            for el in page.query_selector_all("p.fontBodyMedium span"):
                if "end of list" in el.inner_text().lower():
                    no_new = 99
        except:
            pass

        if no_new >= 3:
            break

        feed = page.query_selector('div[role="feed"]')
        if feed:
            feed.evaluate("el => el.scrollBy(0, 1500)")
        else:
            page.keyboard.press("End")
        time.sleep(2)


# Area tiling — Google Maps search returns at most ~120 results per query no
# matter how far you scroll. Splitting the area into a GRID×GRID of smaller
# searches around the map centre and deduping (by place CID) breaks that cap.
# GRID = 1 restores the old single-search behaviour.
GRID      = 3
TILE_STEP = 0.03   # shortcut: ~3 km degree step — good for a city/metro; widen for rural, shrink for dense downtowns
TILE_ZOOM = 14

# Canary: if the first CANARY_N listings all yield no business name, extraction
# is broken (IP blocked mid-run, or Google rotated the CSS class names) — stop
# instead of grinding through every listing producing empty rows.
CANARY_N = 6


def scrape_google_maps(keyword, location, workers=3):
    """Generator: yields {"type":"status",...} progress events while collecting
    listings (across a GRID×GRID area tiling), then one {"type":"result","data":biz}
    per business as it's scraped (fanned out across `workers` threads), so the
    frontend streams rows in live. Each business is also appended to LEADS_FILE,
    and businesses saved in earlier runs are skipped. Raises ScraperBlocked when
    Google's sorry page appears before anything is collected; emits a canary
    {"type":"error"} if detail extraction yields nothing."""
    count = 0
    query = f"{keyword} in {location}"
    q     = query.replace(" ", "+")

    prior_keys   = _load_scraped_keys()   # cross-run dedupe
    seen         = set(prior_keys)
    listing_urls = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        # Google serves fuller data (review counts, hours) to "Chrome" than to
        # headless "HeadlessChrome", so advertise the non-headless UA token.
        probe = browser.new_page()
        ua    = probe.evaluate("() => navigator.userAgent").replace("HeadlessChrome", "Chrome")
        probe.close()
        page  = browser.new_page(user_agent=ua, viewport={"width": 1280, "height": 800})
        page.set_extra_http_headers({"Accept-Language": "en-US,en;q=0.9"})

        # Initial load: discover the resolved map centre so we can tile around it.
        print(f"🔍 Opening: {query}")
        page.goto(f"https://www.google.com/maps/search/{q}", wait_until="domcontentloaded")
        try:
            page.wait_for_selector('a[href*="/maps/place/"]', timeout=8000)
        except:
            time.sleep(3)

        if "/sorry/" in page.url:   # Google's unusual-traffic / CAPTCHA redirect
            browser.close()
            raise ScraperBlocked(
                "Google is rate-limiting this IP (unusual traffic). Wait a few "
                "minutes, run fewer searches, or try a different network."
            )

        # Build the tile list from the centre @lat,lng Google put in the URL.
        tiles = [None]   # None = scrape the already-loaded initial view (GRID==1 / no centre)
        m = re.search(r"@(-?\d+\.\d+),(-?\d+\.\d+)", page.url)
        if GRID > 1 and m:
            clat, clng = float(m.group(1)), float(m.group(2))
            r = GRID // 2
            tiles = [(clat + dy * TILE_STEP, clng + dx * TILE_STEP)
                     for dy in range(-r, r + 1) for dx in range(-r, r + 1)]

        for idx, tile in enumerate(tiles):
            if tile is not None:
                tlat, tlng = tile
                try:
                    page.goto(
                        f"https://www.google.com/maps/search/{q}/@{tlat},{tlng},{TILE_ZOOM}z",
                        wait_until="domcontentloaded")
                    page.wait_for_selector('a[href*="/maps/place/"]', timeout=8000)
                except:
                    pass
                if "/sorry/" in page.url:
                    if not listing_urls:
                        browser.close()
                        raise ScraperBlocked(
                            "Google is rate-limiting this IP (unusual traffic). "
                            "Wait a few minutes or try a different network.")
                    break   # blocked mid-tiling — keep what we already collected
                time.sleep(1)   # gentle pacing between area searches (lowers block risk)

            yield from _collect_listing_urls(page, seen, listing_urls)
            if GRID > 1:
                yield {"type": "status", "phase": "collect",
                       "message": f"Area {idx + 1}/{len(tiles)} · "
                                  f"{len(listing_urls)} new businesses found",
                       "found": len(listing_urls)}

        total = len(listing_urls)
        skipped = f" ({len(prior_keys)} already saved earlier skipped)" if prior_keys else ""
        print(f"\n✅ Total new listings to scrape: {total}\n")
        yield {"type": "status", "phase": "extract",
               "message": f"Found {total} businesses — extracting details…{skipped}",
               "total": total}

        browser.close()

    # ── STEP 2: visit each listing IN PARALLEL, persist + stream results ───────
    # Detail extraction is I/O-bound (each listing = a page load + a website
    # visit), so fan it out across `workers` threads. Each business is appended
    # to LEADS_FILE as it's found (crash-safe), and a canary stops the run if the
    # first CANARY_N listings all come back empty.
    stop_event = threading.Event()
    processed  = 0
    blocked    = False
    with open(LEADS_FILE, "a", encoding="utf-8") as lf:
        for i, biz in _parallel_extract(listing_urls, ua, workers, stop_event):
            processed += 1
            if biz and not blocked:
                count += 1
                lf.write(json.dumps(biz, ensure_ascii=False) + "\n")
                lf.flush()
                yield {"type": "result", "data": biz,
                       "done": processed, "total": total}
            if not blocked and count == 0 and processed >= CANARY_N:
                blocked = True
                stop_event.set()
                yield {"type": "error",
                       "message": "Extracted 0 businesses from the first several listings — "
                                  "Google may be blocking this IP or changed its page layout. "
                                  "Try again later or from another network."}

    if not blocked and count == 0 and listing_urls:
        yield {"type": "error",
               "message": "Found listings but extracted no details — Google may have changed "
                          "its page layout (the field selectors need updating)."}

    print(f"\n🎉 Done — {count} businesses scraped.")


if __name__ == "__main__":
    print("🚀 GMB Scraper UI → http://localhost:5000")
    app.run(debug=True, port=5000)