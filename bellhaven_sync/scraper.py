from collections.abc import Callable
from dataclasses import dataclass
import re
from typing import Any
from bs4 import BeautifulSoup
import httpx

HttpFetcher = Callable[[str], str]

STREET_ABBREVS = {
    "alley": "aly", "avenue": "ave", "boulevard": "blvd", "circle": "cir",
    "court": "ct", "drive": "dr", "highway": "hwy", "lane": "ln",
    "parkway": "pkwy", "pike": "pk", "place": "pl", "road": "rd",
    "street": "st", "terrace": "ter", "way": "way",
    "north": "n", "south": "s", "east": "e", "west": "w",
    "northeast": "ne", "northwest": "nw", "southeast": "se", "southwest": "sw",
}

NAME_SYNONYMS = {
    "healthcare": "health care",
    "centre": "center",
    "rehab": "rehabilitation",
}


@dataclass
class WebsiteCommunity:
    slug: str
    url: str
    name: str
    street: str
    city: str
    state: str
    zip: str
    care_offerings: list[str]
    primary_care_type: str
    administrator: str
    phone: str
    discovered_from: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "url": self.url,
            "name": self.name,
            "street": self.street,
            "city": self.city,
            "state": self.state,
            "zip": self.zip,
            "careOfferings": self.care_offerings,
            "primaryCareType": self.primary_care_type,
            "administrator": self.administrator,
            "phone": self.phone,
            "discoveredFrom": self.discovered_from,
        }


def _collapse_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def normalize_text(value: str) -> str:
    s = re.sub(r"[^a-z0-9\s]", " ", value.lower().replace("&", " and "))
    return re.sub(r"\s+", " ", s).strip()


def normalize_facility_name(value: str) -> str:
    tokens = [
        part
        for tok in normalize_text(value).split()
        for part in NAME_SYNONYMS.get(tok, tok).split()
        if part != "the"
    ]
    return " ".join(tokens)


def normalize_street(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9\s]", " ", value.lower())
    return " ".join(STREET_ABBREVS.get(t, t) for t in cleaned.split() if t)


def is_po_box(street: str) -> bool:
    return bool(re.search(r"\bp\.?\s*o\.?\s*box\b", street, re.IGNORECASE))


def normalize_phone(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    return digits[1:] if len(digits) == 11 and digits.startswith("1") else digits


def map_care_offerings_to_crm(offerings: list[str]) -> str:
    lowered = [o.lower() for o in offerings]
    if any("rehabilitation" in o or "nursing" in o for o in lowered):
        return "Skilled Nursing"
    if any("assisted living" in o for o in lowered):
        return "Assisted Living"
    if any("memory" in o for o in lowered):
        return "Memory Care"
    if any("independent" in o for o in lowered):
        return "Independent Living"
    return offerings[0] if offerings else ""


def string_similarity(a: str, b: str) -> float:
    """Bigram Dice coefficient in [0, 1]."""
    if a == b:
        return 1.0
    if len(a) < 2 or len(b) < 2:
        return 0.0
    bigrams_a: dict[str, int] = {}
    for i in range(len(a) - 1):
        bg = a[i : i + 2]
        bigrams_a[bg] = bigrams_a.get(bg, 0) + 1
    matches = 0
    for i in range(len(b) - 1):
        bg = b[i : i + 2]
        if bigrams_a.get(bg, 0) > 0:
            bigrams_a[bg] -= 1
            matches += 1
    return (2.0 * matches) / ((len(a) - 1) + (len(b) - 1))


def default_fetch_text(url: str) -> str:
    with httpx.Client(
        timeout=15.0,
        headers={"User-Agent": "BellhavenCrmSync/1.0"},
        follow_redirects=True,
    ) as client:
        resp = client.get(url)
        resp.raise_for_status()
        return resp.text


def parse_city_state_zip(raw: str) -> tuple[str, str, str]:
    match = re.match(r"^(.*?),\s*([A-Z]{2})\s+(\d{5}(?:-\d{4})?)$", _collapse_ws(raw))
    if not match:
        return _collapse_ws(raw), "", ""
    return match.group(1).strip(), match.group(2).strip(), match.group(3).strip()


def parse_community_detail_html(
    html: str, slug: str, base_url: str, discovered_from: list[str]
) -> WebsiteCommunity:
    soup = BeautifulSoup(html, "lxml")
    h1 = soup.find("h1")
    name = _collapse_ws(h1.get_text()) if h1 else ""
    street = city = state = zip_code = administrator = phone = ""
    care_offerings: list[str] = []

    if dl := soup.find("dl", class_="detail"):
        for dt in dl.find_all("dt"):
            label = dt.get_text(strip=True).lower()
            dd = dt.find_next_sibling("dd")
            if not dd:
                continue
            if label == "address":
                parts = [
                    text
                    for chunk in re.split(r"<br\s*/?>", dd.decode_contents(), flags=re.IGNORECASE)
                    if (text := _collapse_ws(BeautifulSoup(chunk, "lxml").get_text()))
                ]
                street = parts[0] if parts else ""
                city, state, zip_code = parse_city_state_zip(parts[1] if len(parts) > 1 else "")
            elif label == "care offerings":
                care_offerings = [
                    text
                    for b in dd.find_all("span", class_="badge")
                    if (text := _collapse_ws(b.get_text()))
                ] or ([fb] if (fb := _collapse_ws(dd.get_text())) else [])
            elif label == "administrator":
                administrator = _collapse_ws(dd.get_text())
            elif label == "phone":
                phone = _collapse_ws(dd.get_text())

    clean_base = base_url.rstrip("/")
    return WebsiteCommunity(
        slug=slug,
        url=f"{clean_base}{slug}",
        name=name,
        street=street,
        city=city,
        state=state,
        zip=zip_code,
        care_offerings=care_offerings,
        primary_care_type=map_care_offerings_to_crm(care_offerings),
        administrator=administrator,
        phone=phone,
        discovered_from=discovered_from,
    )


def _collect_slugs(html: str, source: str, slug_sources: dict[str, set[str]]) -> BeautifulSoup:
    soup = BeautifulSoup(html, "lxml")
    for a in soup.select('a[href^="/communities/"]'):
        href = a.get("href")
        if isinstance(href, str):
            clean = href.split("?")[0].split("#")[0]
            if re.match(r"^/communities/[^/]+$", clean):
                slug_sources.setdefault(clean, set()).add(source)
    return soup


def scrape_bellhaven_communities(
    base_url: str, fetcher: HttpFetcher | None = None
) -> list[WebsiteCommunity]:
    """Crawls `/`, `/about`, and paginated `/communities?page=N` (so homepage-only communities are included)."""
    fetch = fetcher or default_fetch_text
    clean_base = base_url.rstrip("/")
    slug_sources: dict[str, set[str]] = {}

    for seed in ("/", "/about"):
        _collect_slugs(fetch(f"{clean_base}{seed}"), seed, slug_sources)

    visited: set[str] = set()
    next_path: str | None = "/communities"
    while next_path and next_path not in visited:
        visited.add(next_path)
        soup = _collect_slugs(fetch(f"{clean_base}{next_path}"), next_path, slug_sources)
        next_path = next(
            (
                href
                for a in soup.select('.pager a[href*="/communities?page="]')
                if isinstance((href := a.get("href")), str) and "next" in a.get_text().lower()
            ),
            None,
        )

    return [
        parse_community_detail_html(
            fetch(f"{clean_base}{slug}"), slug, clean_base, sorted(slug_sources[slug])
        )
        for slug in sorted(slug_sources)
    ]
