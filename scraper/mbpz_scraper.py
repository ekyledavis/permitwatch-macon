#!/usr/bin/env python3
"""
mbpz_scraper.py - Macon-Bibb P&Z hearing scraper with PDF result parsing
Compatible with Python 3.9+
Dependencies: pip install requests beautifulsoup4 pdfplumber
"""

import os, re, json, time, argparse, logging, io
from datetime import datetime, timedelta
from urllib.parse import urljoin
import requests
from bs4 import BeautifulSoup

try:
    import pdfplumber
    PDF_SUPPORT = True
except ImportError:
    PDF_SUPPORT = False
    print("WARNING: pdfplumber not installed. Run: /opt/homebrew/bin/pip3 install pdfplumber --break-system-packages")

LISTING = "https://mbpz.org/category/hearing/"
HEADERS = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"}

INTOWN = [
    # Boundary streets
    "coleman ave", "telfair st", "spring st", "new st",
    "riverside dr", "madison st", "hardeman ave", "monroe st",
    "forsyth st",

    # Coleman Hill (Zone 1)
    "rogers ave", "vineville ave", "walnut st", "college st",
    # Numbered streets appear in MBPZ listings spelled out ("First St"),
    # not as numerals ("1st St") — list both forms so the substring match
    # doesn't miss real addresses on either spelling.
    "1st st", "2nd st", "3rd st", "4th st", "5th st",
    "first st", "second st", "third st", "fourth st", "fifth st",

    # Washington Park (Zone 2)
    "washington ave", "magnolia st", "mulberry st", "cherry st",
    "poplar st", "craft st",

    # Daisy Park (Zone 3)
    "high st", "anderson ave", "holt ave", "orange st",
    "duncan ave",

    # Rose Park (Zone 4)
    "oglethorpe st", "ash st", "maple st", "cole st",
    "lee st", "hemlock st", "plum st",

    # Huguenin Heights / Tattnall Square (Zone 5)
    "tattnall st", "coleman ave", "adams st", "huguenin ave",
    "napier ave", "ingleside ave", "boulevard",

    # Beall's Hill (Zone 6)
    "beall", "anthony ave", "anthony st", "elm st",

    # Other intown streets
    "bond st", "cotton ave", "ross st", "jefferson ave",
    "jefferson ter", "highland ave", "holt ave",
]

TYPES = {
    "certificate of appropriateness": "Certificate of Appropriateness",
    "conditional use":                "Conditional Use",
    "rezoning":                       "Rezoning",
    "variance":                       "Variance",
    "special exception":              "Special Exception",
    "violation":                      "Violation / Revocation",
    "revocation":                     "Violation / Revocation",
    "subdivision":                    "Subdivision",
    "annexation":                     "Annexation",
    "text amendment":                 "Text Amendment",
    "planned development":            "Planned Development",
}

OUTCOME_MAP = {
    "approved":  "Approved",
    "denied":    "Denied",
    "withdrawn": "Withdrawn",
    "continued": "Continued",
    "tabled":    "Tabled",
    "no action": "No Action",
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("mbpz")


def clean(t):
    t = t.replace("\xa0", " ").replace("\u00a0", " ")
    return re.sub(r"\s+", " ", t).strip()


def ntype(t):
    l = t.lower()
    for k, v in TYPES.items():
        if k in l:
            return v
    return "Other"


# The Intown Macon Neighborhood Association's actual boundary ("InTown
# Macon Neighborhood Zone Map", Appendix B — Coleman Hill, Washington Park,
# Daisy Park, Rose Park, Huguenin Heights/Tattnall Square, Beall's Hill),
# traced and georeferenced the same way as src/App.jsx's INTOWN_BOUNDARY —
# keep the two in sync if this ever changes. Used as the authoritative check
# once an address is geocoded; INTOWN (substring match) is only a fallback
# for addresses that fail to geocode, since street names alone can't tell
# "1247 Vineville Ave" (intown) from "2713 Vineville Ave" (miles away) —
# Vineville Ave, Riverside Dr, Napier Ave, Holt Ave and Forsyth St all run
# well past the district's real edge.
INTOWN_BOUNDARY = [
    (32.84881, -83.63723),  # Riverside Dr / Madison St (north point)
    (32.84336, -83.62923),  # Riverside Dr ∩ Spring St
    (32.83747, -83.6315),   # Spring St bend
    (32.83548, -83.63627),  # corner near Lanier Park / US-41
    (32.83386, -83.63808),  # zigzag, Rose Park's east edge
    (32.83287, -83.63644),
    (32.83147, -83.63761),
    (32.83048, -83.63609),
    (32.82919, -83.63765),  # Telfair St ∩ 1st St
    (32.82456, -83.6429),   # Telfair St, south point (Beall's Hill)
    (32.82527, -83.64353),
    (32.82708, -83.64458),
    (32.82909, -83.64562),
    (32.83079, -83.64635),
    (32.83229, -83.64666),  # Coleman Ave, near Tattnall Square
    (32.83521, -83.64473),  # Forsyth St curve
    (32.83815, -83.64313),
    (32.84081, -83.64226),  # Hardeman Ave bend
    (32.84129, -83.64004),  # Hardeman Ave ∩ Madison St, near Mercer Law School
]


def point_in_intown_boundary(lat, lng):
    """Ray-casting point-in-polygon test against INTOWN_BOUNDARY."""
    inside = False
    n = len(INTOWN_BOUNDARY)
    j = n - 1
    for i in range(n):
        yi, xi = INTOWN_BOUNDARY[i]
        yj, xj = INTOWN_BOUNDARY[j]
        if (yi > lat) != (yj > lat) and lng < (xj - xi) * (lat - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def is_intown(a, lat=None, lng=None):
    if lat is not None and lng is not None:
        return point_in_intown_boundary(lat, lng)
    l = a.lower()
    return any(s in l for s in INTOWN)


def getpage(url, max_retries=4):
    """
    mbpz.org started intermittently 429-ing this scraper (observed on both
    2026-12-21 and 2026-12-22 runs, hitting ordinary agenda/detail pages as
    well as results pages) badly enough to silently drop ~50% of items on
    some runs. Retry with backoff - honoring Retry-After when the server
    sends one - instead of giving up on the first 429.
    """
    backoff = 5
    for attempt in range(max_retries + 1):
        try:
            r = requests.get(url, headers=HEADERS, timeout=20)
            if r.status_code in (429, 503):
                if attempt >= max_retries:
                    log.warning("Giving up on %s after %d retries (still %s)", url, max_retries, r.status_code)
                    return None
                wait = backoff
                retry_after = r.headers.get("Retry-After")
                if retry_after:
                    try:
                        wait = max(wait, float(retry_after))
                    except ValueError:
                        pass
                log.warning("%s from %s, waiting %.0fs before retry %d/%d", r.status_code, url, wait, attempt + 1, max_retries)
                time.sleep(wait)
                backoff = min(backoff * 2, 60)
                continue
            r.raise_for_status()
            time.sleep(1.2)
            return BeautifulSoup(r.text, "html.parser")
        except Exception as e:
            log.warning("Failed %s: %s", url, e)
            return None
    return None


def parsedate(t):
    m = re.search(r"(\d{1,2})[/\-](\d{1,2})[/\-](\d{4})", t)
    if m:
        try:
            return datetime(int(m.group(3)), int(m.group(1)), int(m.group(2)))
        except:
            return None
    return None


def find_pdf_url(results_page_url):
    """Find the PDF download link on a Hearing Results page."""
    soup = getpage(results_page_url)
    if not soup:
        return None
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if ".pdf" in href.lower() and "hearing-results" in href.lower():
            return urljoin(results_page_url, href)
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if ".pdf" in href.lower() and "download" in a.get_text().lower():
            return urljoin(results_page_url, href)
    for a in soup.find_all("a", href=True):
        if ".pdf" in a["href"].lower():
            return urljoin(results_page_url, a["href"])
    # The PDF might be embedded (iframe/object/embed) rather than a plain
    # <a> link - this is the kind of site-markup change that silently broke
    # every single one of the lookups above on 2026-12-21 (0/21 results
    # pages matched, despite every page fetching fine), so check these too.
    for tag in soup.find_all(["iframe", "embed", "object"]):
        src = tag.get("src") or tag.get("data")
        if src and ".pdf" in src.lower():
            return urljoin(results_page_url, src)
    # Last resort: scan the raw page source for a .pdf URL, in case it's
    # built by inline JS or sits in an attribute none of the above checks
    # look at. Observed in production: without the "result" filter this
    # matches an unrelated sidebar link present on every page
    # (Approved-2027-PZ-Meeting-Schedule.pdf), so require some indication
    # it's actually this page's results document rather than grabbing the
    # first .pdf URL anywhere on the page.
    for match in re.finditer(r'https?://[^\s"\'<>]+\.pdf', str(soup), re.IGNORECASE):
        if "result" in match.group(0).lower():
            return match.group(0)
    return None


def parse_results_pdf(pdf_url):
    if not PDF_SUPPORT:
        return {}
    outcomes = {}
    try:
        r = requests.get(pdf_url, headers=HEADERS, timeout=30)
        r.raise_for_status()
        time.sleep(1.0)
        with pdfplumber.open(io.BytesIO(r.content)) as pdf:
            full_text = ""
            for page in pdf.pages:
                text = page.extract_text()
                if text:
                    full_text += text + "\n"
        if not full_text.strip():
            log.warning("PDF has no extractable text: %s", pdf_url)
            return {}
        lines = [l.strip() for l in full_text.split("\n") if l.strip()]
        # Group lines into items - each numbered item starts with "N. Parcel Number"
        groups = []
        current = []
        for line in lines:
            if re.match(r"^\d+\.\s+Parcel\s+Number", line, re.IGNORECASE):
                if current:
                    groups.append(current)
                current = [line]
            elif current:
                current.append(line)
        if current:
            groups.append(current)
        # Parse each group for parcel numbers and outcome
        for group in groups:
            parcels = re.findall(r"[A-Z]\d{3}-\d{4}", group[0])
            if not parcels:
                continue
            # Join all lines in this item and check last 80 chars for outcome
            full = " ".join(group)
            full_lower = full.lower()
            outcome = None
            for keyword, status in OUTCOME_MAP.items():
                if keyword in full_lower[-80:]:
                    outcome = status
                    break
            # Also check last line standalone (e.g. "WITHDRAWN BY STAFF")
            if not outcome and len(group) > 1:
                last = group[-1].lower().strip()
                for keyword, status in OUTCOME_MAP.items():
                    if keyword in last:
                        outcome = status
                        break
            if outcome:
                for parcel in parcels:
                    outcomes[parcel] = outcome
                    log.info("    %s -> %s", parcel, outcome)
    except Exception as e:
        log.warning("Failed to parse PDF %s: %s", pdf_url, e)
    log.info("  Parsed %d outcomes from PDF", len(outcomes))
    return outcomes


def build_outcomes_lookup(results_posts):
    """
    Build master lookup of {parcel_number: outcome} from all Results PDFs.

    A single parcel can be reported on more than one Results page over time
    (continued at one hearing, decided at a later one) - e.g. parcel
    Q073-0373 was "Continued" per the 2026-03-23 results PDF and later
    "Approved" per the 2026-04-13 one. results_posts is newest-first, so a
    naive dict.update() per post lets whichever is processed *last* win -
    which is the *oldest* post, since we walk newest-to-oldest - silently
    overwriting a newer, more authoritative outcome with a stale one.
    Track each outcome's source post date and only let a newer source
    override an older one, so the result always reflects the most recent
    evidence regardless of iteration order or which pages happen to parse
    successfully in a given run.
    """
    best = {}  # parcel -> (post_date, outcome)
    for post in results_posts:
        log.info("Getting outcomes: %s", post["title"])
        pdf_url = find_pdf_url(post["url"])
        if not pdf_url:
            log.warning("  No PDF found for %s", post["url"])
            continue
        log.info("  PDF: %s", pdf_url)
        outcomes = parse_results_pdf(pdf_url)
        for parcel, outcome in outcomes.items():
            existing = best.get(parcel)
            if existing is None or post["date"] >= existing[0]:
                best[parcel] = (post["date"], outcome)
    all_outcomes = {parcel: outcome for parcel, (_, outcome) in best.items()}
    log.info("Total outcomes in lookup: %d", len(all_outcomes))
    return all_outcomes


def get_hearing_links(cutoff):
    """Paginate through listing and collect all hearing post links."""
    all_posts = {}
    for page in range(1, 50):
        url = LISTING if page == 1 else "{}?page={}".format(LISTING, page)
        log.info("Page %d", page)
        soup = getpage(url)
        if not soup:
            break
        found_on_page = 0
        hit_cutoff = False
        for a in soup.find_all("a", href=True):
            title = clean(a.get_text(strip=True))
            href = a["href"]
            if "mbpz.org/uncategorized/" not in href:
                continue
            if not re.search(r"\d{2}[/\-]\d{2}[/\-]\d{4}", title):
                continue
            d = parsedate(title)
            if not d:
                continue
            furl = urljoin("https://mbpz.org", href)
            if furl not in all_posts:
                if d < cutoff:
                    log.info("Cutoff at: %s", title)
                    hit_cutoff = True
                    break
                l = title.lower()
                if "result" in l:
                    ptype = "Hearing Result"
                elif "draft" in l:
                    ptype = "Draft Agenda"
                elif "design review" in l:
                    ptype = "Design Review Board"
                else:
                    ptype = "Hearing Agenda"
                all_posts[furl] = {"title": title, "url": furl, "date": d.strftime("%Y-%m-%d"), "post_type": ptype}
                log.info("  Found: %s", title)
                found_on_page += 1
        if hit_cutoff:
            break
        if found_on_page == 0:
            log.info("No new posts on page %d, done.", page)
            break
    result = list(all_posts.values())
    log.info("%d posts found total", len(result))
    return result



# ── Neighborhood Geocoding ────────────────────────────────────────────────────

GEOCODE_CACHE_FILE = "scraper/geocode_cache.json"

# Street-name fallback map for known Macon corridors
STREET_NEIGHBORHOOD_MAP = [
    # Intown historic neighborhoods
    (["vineville ave", "vineville rd"],                          "Vineville"),
    (["ingleside ave", "ingleside rd"],                          "Ingleside"),
    (["college st", "college ave"],                              "College Hill"),
    (["napier ave", "beall spring", "anthony ave"],              "Beall's Hill"),
    (["huguenin ave", "huguenin heights"],                       "Huguenin Heights"),
    (["rogers ave", "rogers rd"],                                "Rogers Avenue"),
    (["highland ave", "cherokee ave", "cherokee rd"],            "Cherokee Heights"),
    (["bond st", "bond ave"],                                    "Bond Street"),
    # Downtown / Midtown
    (["cherry st", "mulberry st", "poplar st", "cotton ave",
      "first st", "second st", "third st", "fourth st",
      "fifth st", "plum st", "new st"],                         "Downtown Macon"),
    (["forsyth st", "oglethorpe st", "spring st",
      "orange st", "washington ave", "monroe st"],               "Midtown Macon"),
    # Other Macon areas
    (["riverside dr", "riverside rd"],                           "Riverside"),
    (["shirley hills"],                                          "Shirley Hills"),
    (["mercer university", "columbus rd"],                        "North Macon"),
    (["hartley bridge", "hartley rd"],                           "South Macon"),
    (["bass rd", "bass lake"],                                   "North Macon"),
    (["arkwright rd", "arkwright"],                              "East Macon"),
    (["eisenhower pkwy", "eisenhower"],                          "Macon Mall Area"),
    (["houston ave", "houston rd"],                              "South Macon"),
    (["gray hwy", "gray highway"],                               "East Macon"),
    (["pio nono", "pio nono ave"],                               "South Macon"),
    (["jeffersonville rd"],                                      "North Macon"),
    (["log cabin dr", "log cabin"],                              "North Macon"),
    (["zebulon rd", "zebulon"],                                  "West Macon"),
    (["broadway", "broadway ave"],                               "South Macon"),
    (["hardeman ave", "hardeman"],                               "Hardeman Avenue"),
    (["walnut st", "walnut creek"],                              "Downtown Macon"),
    (["columbus rd", "columbus st"],                             "West Macon"),
    (["fulton mill", "fulton mill rd"],                          "East Macon"),
    (["hawkinsville rd", "hawkinsville"],                        "South Macon"),
    (["anthony rd", "anthony road"],                             "Anthony Road"),
    (["interstate", "i-75", "i-16"],                             "Macon"),
]

def load_geocache():
    if os.path.exists(GEOCODE_CACHE_FILE):
        try:
            with open(GEOCODE_CACHE_FILE) as f:
                return json.load(f)
        except:
            return {}
    return {}

def save_geocache(cache):
    os.makedirs(os.path.dirname(GEOCODE_CACHE_FILE), exist_ok=True)
    with open(GEOCODE_CACHE_FILE, "w") as f:
        json.dump(cache, f, indent=2)

def street_neighborhood(address):
    """Fast street-name based neighborhood lookup."""
    lower = address.lower()
    for streets, neighborhood in STREET_NEIGHBORHOOD_MAP:
        for street in streets:
            if street in lower:
                return neighborhood
    return None

def geocode_neighborhood(address, cache):
    """
    Look up neighborhood + coordinates for a Macon address using Nominatim.
    Returns (neighborhood, lat, lng). lat/lng are None if they couldn't be
    determined (e.g. Nominatim had no match and we fell back to a street
    name guess).

    Cache entries are dicts: {"neighborhood": ..., "lat": ..., "lng": ...}.
    Older caches stored a plain neighborhood string; those are treated as a
    known neighborhood with missing coordinates and re-geocoded once to
    backfill lat/lng, then cached in the new format going forward.
    """
    key = address.strip().lower()
    cached = cache.get(key)
    known_neighborhood = None
    if isinstance(cached, dict):
        if cached.get("lat") is not None and cached.get("lng") is not None:
            return cached.get("neighborhood"), cached.get("lat"), cached.get("lng")
        known_neighborhood = cached.get("neighborhood")
    elif isinstance(cached, str):
        known_neighborhood = cached

    # Try street name first (instant, no API call)
    street_result = street_neighborhood(address)

    query = "{}, Macon, GA".format(address)
    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": query, "format": "json", "limit": 1, "addressdetails": 1},
            headers={"User-Agent": "PermitWatch-INA/1.0"},
            timeout=10,
        )
        results = r.json()
        time.sleep(1.1)  # Nominatim rate limit

        if results:
            top = results[0]
            lat = float(top["lat"]) if top.get("lat") is not None else None
            lng = float(top["lon"]) if top.get("lon") is not None else None
            neighborhood = known_neighborhood
            if not neighborhood and top.get("address"):
                addr = top["address"]
                # Try these fields in order of specificity
                neighborhood = (
                    addr.get("neighbourhood") or
                    addr.get("suburb") or
                    addr.get("quarter") or
                    addr.get("residential") or
                    street_result or
                    addr.get("city_district") or
                    "Macon"
                )
            neighborhood = neighborhood or street_result or "Macon"
            cache[key] = {"neighborhood": neighborhood, "lat": lat, "lng": lng}
            save_geocache(cache)
            return neighborhood, lat, lng
    except Exception as e:
        log.warning("Geocode failed for %s: %s", address, e)
        time.sleep(1.1)

    # Fall back to street name match, no coordinates
    result = known_neighborhood or street_result or "Macon"
    cache[key] = {"neighborhood": result, "lat": None, "lng": None}
    save_geocache(cache)
    return result, None, None

def scrape_detail(post, outcomes_lookup=None, geocache=None):
    """Scrape a single hearing page, applying PDF outcomes where available."""
    log.info("Scraping: %s", post["title"])
    soup = getpage(post["url"])
    if not soup:
        return []

    lines = [clean(l) for l in soup.get_text(separator="\n").split("\n")]
    nonempty = [l for l in lines if l]
    items = []
    seen = set()

    for idx, line in enumerate(nonempty):
        if not re.match(r"^Parcel\s+Number\s+[A-Z]", line, re.IGNORECASE):
            continue
        nxt = nonempty[idx + 1] if idx + 1 < len(nonempty) else ""
        combined = line + " " + nxt if nxt.startswith("|") else line
        parts = [clean(p) for p in combined.split("|")]
        if len(parts) < 3:
            continue
        parcels = re.findall(r"[A-Z]\d{3}-\d{4}", parts[0])
        if not parcels:
            continue
        parcel = parcels[0]
        if parcel in seen:
            continue
        seen.add(parcel)

        address   = parts[1] if len(parts) > 1 else ""
        req       = parts[2] if len(parts) > 2 else ""
        desc      = parts[3] if len(parts) > 3 else ""
        zoning    = re.sub(r"\s*[Dd]istrict\s*$", "", parts[4] if len(parts) > 4 else "").strip()
        applicant = re.sub(r",?\s*applicant\s*$", "", parts[5] if len(parts) > 5 else "", flags=re.IGNORECASE).strip()

        if re.search(r"withdrawn", combined, re.IGNORECASE):
            snote = "Withdrawn"
        elif re.search(r"continued", combined, re.IGNORECASE):
            snote = "Continued"
        else:
            snote = ""

        if not address:
            continue

        # Status: PDF outcomes take priority
        if outcomes_lookup and parcel in outcomes_lookup:
            status = outcomes_lookup[parcel]
        elif "result" in post["post_type"].lower():
            status = "Decision Issued"
        elif snote == "Withdrawn":
            status = "Withdrawn"
        elif "draft" in post["post_type"].lower():
            status = "Pending Hearing"
        else:
            status = "Under Review"

        # The hearing date is known either way — a "results" post is just
        # the outcome of a hearing that already happened on post["date"].
        # Don't null it out once the decision is in; the frontend uses
        # status (not hearing-date presence) to tell past from upcoming.
        hearing_dt = post["date"] + "T13:30:00"
        item_id    = "MBPZ-{}-{}".format(post["date"], parcel)

        if geocache is not None:
            neighborhood, lat, lng = geocode_neighborhood(address, geocache)
        else:
            neighborhood, lat, lng = (street_neighborhood(address) or "Macon"), None, None

        items.append({
            "id":            item_id,
            "parcels":       parcels,
            "address":       address,
            "request_type":  ntype(req),
            "description":   desc,
            "zoning":        zoning,
            "applicant":     applicant,
            "status_note":   snote,
            "status":        status,
            "intown":        is_intown(address, lat, lng),
            "neighborhood":  neighborhood,
            "lat":           lat,
            "lng":           lng,
            "hearing_date":  post["date"],
            "hearing":       hearing_dt,
            "submitted":     post["date"],
            "hearing_title": post["title"],
            "hearing_url":   post["url"],
            "post_type":     post["post_type"],
            "reactions":     {"support": 0, "oppose": 0, "neutral": 0},
            "comments":      [],
        })

    log.info("  -> %d items", len(items))
    return items


# Statuses that come from confirmed hearing-results evidence (a posted PDF
# outcome, a "Hearing Result" post, or a textual withdrawal note) rather
# than just the default assumed from an agenda listing. An item should
# never silently fall back from one of these to an unresolved status on its
# own (same parcel+date id) between runs - if that happens, it's a scraping
# failure this run (e.g. 2026-12-21, when every single results page failed
# to yield a PDF link - see find_pdf_url), not a real-world reversal.
RESOLVED_STATUSES = {
    "Approved", "Denied", "Withdrawn", "Continued", "Tabled",
    "No Action", "Decision Issued",
}
UNRESOLVED_STATUSES = {"Under Review", "Pending Hearing"}


def load_previous_items(out_path):
    """{id: item} from the last committed output, for both guards below."""
    if not os.path.exists(out_path):
        return {}
    try:
        with open(out_path) as f:
            prev = json.load(f)
        return {
            item["id"]: item
            for item in prev.get("items", [])
            if item.get("id")
        }
    except Exception as e:
        log.warning("Couldn't load previous output for regression-guard: %s", e)
        return {}


def guard_against_status_regression(items, prev_items):
    """
    Keep an item's previously-resolved status if this run would otherwise
    revert it to an unresolved one. See RESOLVED_STATUSES docstring above -
    this only ever fires because of an upstream scraping failure, not a
    legitimate change, so there's no real case where overriding is wrong.
    """
    reverted = 0
    for item in items:
        prev_status = prev_items.get(item["id"], {}).get("status")
        if item["status"] in UNRESOLVED_STATUSES and prev_status in RESOLVED_STATUSES:
            log.warning(
                "Status regression guard: %s would drop from %r to %r - keeping %r",
                item["id"], prev_status, item["status"], prev_status,
            )
            item["status"] = prev_status
            reverted += 1
    if reverted:
        log.warning(
            "Status regression guard kept %d item(s) at their last known resolved status "
            "(this usually means a results PDF/page failed to parse this run - worth checking)",
            reverted,
        )


def carry_forward_missing_items(all_items, prev_items, cutoff):
    """
    mbpz.org has been intermittently 429-ing this scraper badly enough to
    drop ~50% of items on some runs (observed: total_items swinging
    412/428/177/418/213 week to week in Dec 2026) - a detail page that
    fails to fetch just silently vanishes that permit from the site. If a
    previously-known item is missing from this run's output, carry its old
    data forward instead, as long as it's still within the scrape window
    (so posts that genuinely age out past --months still drop normally).
    """
    seen_ids = {item["id"] for item in all_items}
    carried = 0
    for item_id, prev_item in prev_items.items():
        if item_id in seen_ids:
            continue
        date_str = prev_item.get("hearing_date") or prev_item.get("submitted")
        if not date_str:
            continue
        try:
            item_date = datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            continue
        if item_date < cutoff:
            continue  # legitimately aged out of the scrape window
        all_items.append(prev_item)
        carried += 1
    if carried:
        log.warning(
            "Carried forward %d item(s) missing from this run's scrape - "
            "likely rate-limited (see 429/503 warnings above), not actually gone",
            carried,
        )


def run(months=12, out="public/permitwatch_data.json", pretty=False):
    cutoff = datetime.now() - timedelta(days=months * 30)
    log.info("Scraping from %s to today", cutoff.strftime("%Y-%m-%d"))

    prev_items = load_previous_items(out)

    posts = get_hearing_links(cutoff)
    if not posts:
        log.error("No posts found.")
        return

    results_posts = [p for p in posts if p["post_type"] == "Hearing Result"]
    log.info("Building outcomes from %d results pages...", len(results_posts))
    outcomes_lookup = build_outcomes_lookup(results_posts)

    # Load geocoding cache
    geocache = load_geocache()
    log.info("Loaded %d cached geocodes", len(geocache))

    all_items = []
    seen = set()
    for post in posts:
        for item in scrape_detail(post, outcomes_lookup, geocache):
            if item["id"] not in seen:
                seen.add(item["id"])
                all_items.append(item)

    carry_forward_missing_items(all_items, prev_items, cutoff)
    all_items.sort(key=lambda x: x.get("hearing_date") or "", reverse=True)
    guard_against_status_regression(all_items, prev_items)

    tc = {}
    for i in all_items:
        tc[i["request_type"]] = tc.get(i["request_type"], 0) + 1

    sc = {}
    for i in all_items:
        sc[i["status"]] = sc.get(i["status"], 0) + 1

    ic = sum(1 for i in all_items if i["intown"])

    output = {
        "scraped_at":       datetime.now().isoformat(),
        "source":           LISTING,
        "months_back":      months,
        "total_items":      len(all_items),
        "intown_items":     ic,
        "type_breakdown":   tc,
        "status_breakdown": sc,
        "items":            all_items,
    }

    with open(out, "w") as f:
        json.dump(output, f, indent=2 if pretty else None, ensure_ascii=False)

    log.info("-" * 50)
    log.info("Done. %d items (%d intown) -> %s", len(all_items), ic, out)
    log.info("Types:")
    for t, c in sorted(tc.items(), key=lambda x: -x[1]):
        log.info("  %s: %d", t, c)
    log.info("Statuses:")
    for s, c in sorted(sc.items(), key=lambda x: -x[1]):
        log.info("  %s: %d", s, c)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--months", type=int, default=12)
    p.add_argument("--out", default="public/permitwatch_data.json")
    p.add_argument("--pretty", action="store_true")
    a = p.parse_args()
    run(a.months, a.out, a.pretty)
