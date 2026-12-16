"""BookMyShow scraper for Hyderabad events.

Layered strategy, most-reliable-first:
  1. schema.org Event objects embedded as ld+json in the explore page
     (rich: name, venue, date, image, url).
  2. Anchor sweep over the server-rendered HTML: every /events/<slug>/ETxxxx
     link carries the event title. Reliable even on thin/cached responses.
  3. Optional enrichment: fetch individual event pages (ld+json there gives
     venue/date/image) for the top few events that lack details.
  HTTP 403 from GitHub's IPs is common; Playwright renders the same pages
  as a fallback so the cron can still refresh city.json.
"""

from __future__ import annotations

import html as htmllib
import json
import re
import sys
from datetime import datetime, timezone

import requests

EXPLORE_URL = "https://in.bookmyshow.com/explore/events-hyderabad"
EVENT_PAGE = "https://in.bookmyshow.com/events/{slug}/{etid}"

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9",
    "Referer": "https://in.bookmyshow.com/",
    "Cookie": "rgn=HYD",
}

CATEGORY_MAP = {
    "Music": "live-music",
    "Comedy": "comedy",
    "Theatre": "theatre",
    "Arts": "art",
    "Food & Drink": "food",
    "Workshops": "culture",
    "Exhibitions": "art",
    "Nightlife": "party",
}


def _looks_blocked(html: str) -> bool:
    if not html or len(html) < 2000:
        return True
    low = html.lower()
    return any(
        marker in low
        for marker in (
            "access denied",
            "just a moment",
            "cf-browser-verification",
            "request blocked",
        )
    )


def _get_http(url: str, timeout: int = 25) -> str:
    resp = requests.get(url, headers=BROWSER_HEADERS, timeout=timeout)
    resp.raise_for_status()
    html = resp.text
    if _looks_blocked(html):
        raise RuntimeError("thin or blocked HTML")
    return html


def _get_via_browser(url: str, timeout_ms: int = 45000) -> str:
    """Render a BookMyShow page in headless Chromium (used when HTTP is 403)."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=BROWSER_HEADERS["User-Agent"],
            locale="en-IN",
            viewport={"width": 1366, "height": 900},
            extra_http_headers={"Accept-Language": "en-IN,en;q=0.9"},
        )
        context.add_cookies(
            [
                {
                    "name": "rgn",
                    "value": "HYD",
                    "domain": ".bookmyshow.com",
                    "path": "/",
                }
            ]
        )
        page = context.new_page()
        page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
        page.wait_for_timeout(4000)
        html = page.content()
        browser.close()
    if _looks_blocked(html):
        raise RuntimeError(f"Browser also blocked {url}")
    return html


def _get(url: str, timeout: int = 25) -> str:
    """HTTP first; Playwright only for the explore listing (enrichment stays HTTP)."""
    try:
        return _get_http(url, timeout=timeout)
    except Exception:
        if url.rstrip("/") != EXPLORE_URL.rstrip("/"):
            raise
        return _get_via_browser(url)


def _extract_ldjson(html: str) -> list:
    blobs: list = []
    for match in re.finditer(
        r'<script[^>]*type="application/(?:json|ld\+json)"[^>]*>(.*?)</script>',
        html,
        re.DOTALL,
    ):
        raw = match.group(1).strip()
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, list):
            blobs.extend(parsed)
        else:
            blobs.append(parsed)
    return blobs


def _is_event_type(value) -> bool:
    """BookMyShow uses Event, MusicEvent, ComedyEvent, and similar."""
    if isinstance(value, list):
        return any(_is_event_type(item) for item in value)
    return isinstance(value, str) and (value == "Event" or value.endswith("Event"))


def _schema_events(blobs: list) -> list[dict]:
    """Flatten every schema.org event node out of the ld+json blobs."""
    found: list[dict] = []
    stack: list = list(blobs)
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if _is_event_type(node.get("@type")) and node.get("name"):
                found.append(node)
            else:
                stack.extend(v for v in node.values() if isinstance(v, (list, dict)))
        elif isinstance(node, list):
            stack.extend(node)
    return found


def _from_schema_event(node: dict) -> dict:
    location = node.get("location") or {}
    offers = node.get("offers") or {}
    image = node.get("image")
    if isinstance(image, list):
        image = image[0] if image else ""
    url = (
        str(offers.get("url", "") if isinstance(offers, dict) else "")
        or str(node.get("url") or "")
        or EXPLORE_URL
    )
    etid = ""
    match = re.search(r"/events/[^/]+/([A-Za-z0-9]+)/?$", url)
    if match:
        etid = match.group(1)
    return {
        "id": f"bms-{etid or str(node.get('name', 'x'))[:24]}",
        "title": htmllib.unescape(str(node.get("name", "")).strip()),
        "category": CATEGORY_MAP.get(str(node.get("eventType", "")), "culture"),
        "time": str(node.get("startDate", "")).strip(),
        "venue": str(location.get("name", "")).strip() if isinstance(location, dict) else "",
        "description": str(node.get("description", "")).strip()[:300],
        "editorial": "",
        "url": url,
        "image": str(image or ""),
        "_etid": etid,
    }


_OTHER_CITIES = (
    "mumbai",
    "bengaluru",
    "bangalore",
    "delhi",
    "chennai",
    "pune",
    "kolkata",
    "goa",
    "ahmedabad",
    "jaipur",
    "kochi",
)


def _is_hyderabad(event: dict) -> bool:
    """Keep listings that are actually in Hyderabad, not the national carousel."""
    venue = (event.get("venue") or "").lower()
    blob = " ".join(
        [venue, event.get("title") or "", event.get("url") or ""]
    ).lower()
    if any(city in venue for city in _OTHER_CITIES) and "hyderabad" not in venue:
        return False
    return "hyderabad" in blob or "gachibowli" in blob


_NEW_YEAR_RE = re.compile(r"new\s*year|\bnye\b|\b20\d\d\s+(?:blast|carnival|bash)", re.I)


def _is_other_hotel_new_year(event: dict) -> bool:
    """New Year celebrations are only ours to show; drop everyone else's."""
    blob = " ".join([event.get("title") or "", event.get("url") or ""])
    if not _NEW_YEAR_RE.search(blob):
        return False
    return "trident" not in (event.get("venue") or "").lower()


def _anchor_events(html: str) -> list[dict]:
    """Every /events/<slug>/<id> anchor with its title text."""
    cards = re.findall(
        r'href="/events/([a-z0-9\-]+)/([A-Za-z0-9]+)"[^>]*>([^<]+)</a>',
        html,
        re.I,
    )
    seen: dict[str, dict] = {}
    for slug, etid, title in cards:
        title = htmllib.unescape(title.strip())
        if etid in seen or len(title) < 3:
            continue
        seen[etid] = {
            "id": f"bms-{etid}",
            "title": title,
            "category": "culture",
            "time": "",
            "venue": "",
            "description": "",
            "editorial": "",
            "url": EVENT_PAGE.format(slug=slug, etid=etid),
            "image": "",
            "_slug": slug,
            "_etid": etid,
        }
    return list(seen.values())


def _parse_initial_state(html: str) -> dict | None:
    m = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html)
    if not m:
        return None
    try:
        state, _ = json.JSONDecoder().raw_decode(html[m.end():])
        return state
    except json.JSONDecodeError:
        return None


def _enrich(event: dict, timeout: int = 15) -> dict:
    """Fetch an event page and pull venue/date/image from its embedded state."""
    try:
        html = _get(event["url"], timeout=timeout)

        # Primary: seo.queries.<path>.data.ldSchema.eventSchema[0]
        state = _parse_initial_state(html)
        schema = None
        if state:
            queries = (state.get("seo", {}) or {}).get("queries", {}) or {}
            for q in queries.values():
                data = (q.get("data", {}) or {}) if isinstance(q, dict) else {}
                schemas = ((data.get("ldSchema", {}) or {}).get("eventSchema")) or []
                if schemas:
                    schema = schemas[0]
                    break

        if schema:
            location = schema.get("location") or {}
            image = schema.get("image")
            if isinstance(image, list):
                image = image[0] if image else ""
            event["time"] = event["time"] or str(schema.get("startDate", "")).strip()
            event["image"] = event["image"] or str(image or "")
            if isinstance(location, dict) and location.get("name"):
                event["venue"] = event["venue"] or str(location["name"]).strip()
            if schema.get("description"):
                event["description"] = str(schema["description"]).strip()[:300]

        # Fallback: meta_description usually reads "... happening at <Venue>: Hyderabad"
        if not event["venue"]:
            m = re.search(
                r'name="description"\s+content="([^"]*?)\s+happening at\s+([^"]*)"',
                html,
            )
            if m:
                event["venue"] = m.group(2).strip()[:120]
    except Exception:  # noqa: BLE001 - enrichment is best-effort
        pass
    return event


def _fit_sentences(text: str, budget: int = 170) -> str:
    """Keep only whole sentences that fit the budget - never cut mid-sentence."""
    out = ""
    for sentence in re.split(r"(?<=[.!?])\s+", text.strip()):
        sentence = sentence.strip()
        if not sentence:
            continue
        candidate = f"{out} {sentence}".strip()
        if candidate and len(candidate) > budget:
            break
        out = candidate
    return out


def _editorialise(event: dict) -> str:
    """Write the card's body copy in the concierge's voice, not BMS's.

    Drops the 'Book online tickets for X in Hyderabad on BookMyShow which is
    a workshops event' boilerplate and keeps any real description; otherwise
    composes a short recommendation from what we know. Only whole sentences
    are kept so the card never shows a cut-off line.
    """
    description = re.sub(
        r"Book online tickets for .*? on BookMyShow[^.]*\.?\s*",
        "",
        event.get("description", ""),
    ).strip()
    description = re.sub(r"#+\s*", "", description).strip()
    if len(description) >= 40:
        return _fit_sentences(description) or description

    venue = (event.get("venue") or "").split(":")[0].strip()
    title = (event.get("title") or "This one").strip()
    if venue:
        return f"We would happily send you to {title} at {venue} — book ahead, seats go fast."
    return f"We would happily send you to {title} — book ahead, seats go fast."


def _collect(html: str, limit: int = 8, enrich_top: int = 8) -> list[dict]:
    # Layer 1: schema.org events (Event, MusicEvent, …) in ld+json and page state.
    blobs = _extract_ldjson(html)
    state = _parse_initial_state(html)
    if state:
        blobs.append(state)
    events = [_from_schema_event(n) for n in _schema_events(blobs)]

    # Layer 2: anchors fill gaps (and usually dominate on cached pages).
    by_url = {e["url"].rstrip("/"): e for e in events}
    for anchor in _anchor_events(html):
        key = anchor["url"].rstrip("/")
        if key in by_url:
            existing = by_url[key]
            existing.setdefault("_etid", anchor["_etid"])
            continue
        events.append(anchor)

    # Dedupe by ET id where available, else title.
    unique: dict[str, dict] = {}
    for ev in events:
        key = ev.get("_etid") or ev["title"].lower()
        if key not in unique:
            unique[key] = ev

    ordered = list(unique.values())

    # Layer 3: fill venue/date/image for listings that may be in Hyderabad.
    enriched = 0
    for ev in ordered:
        if enriched >= enrich_top:
            break
        if ev["venue"] and ev["time"] and ev["image"]:
            continue
        if ev["venue"] and not _is_hyderabad(ev):
            continue
        _enrich(ev)
        enriched += 1

    # Drop past events, untitled entries, and internal keys.
    now = datetime.now(timezone.utc)
    final = []
    for e in ordered:
        if not e["title"]:
            continue
        if e["time"]:
            try:
                start = datetime.fromisoformat(e["time"])
                if start.tzinfo is None:
                    start = start.replace(tzinfo=timezone.utc)
                if start < now:
                    continue
            except ValueError:
                pass  # unparseable date - keep the event
        e["editorial"] = _editorialise(e)
        final.append({k: v for k, v in e.items() if not k.startswith("_")})

    def _start_key(event: dict) -> datetime:
        raw = event.get("time") or ""
        try:
            start = datetime.fromisoformat(raw)
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            return start
        except ValueError:
            return datetime.max.replace(tzinfo=timezone.utc)

    final.sort(key=_start_key)
    return [
        event
        for event in final
        if _is_hyderabad(event) and not _is_other_hotel_new_year(event)
    ][:limit]


def get_city_events(limit: int = 8, enrich_top: int = 8) -> list[dict]:
    html = _get(EXPLORE_URL)
    events = _collect(html, limit=limit, enrich_top=enrich_top)
    if events:
        return events
    # Datacenter responses are often a long page with no Hyderabad listings.
    # Render once before giving up, so a cron run cannot publish an empty feed.
    return _collect(_get_via_browser(EXPLORE_URL), limit=limit, enrich_top=enrich_top)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    found = get_city_events()
    print(json.dumps(found, indent=2, ensure_ascii=False))
    if not found:
        print("No events extracted - markup may have changed.", file=sys.stderr)
        sys.exit(1)