"""The company brief: what a company says about itself, in a few sourced lines.

The Writer personalizes from facts. The homepage's meta description is one
line of marketing; the brief is the context behind it: what the company does
and for whom, where it works, what it has done lately, and how long it has
been at it. Claude writes it from a handful of the company's own pages (the
homepage, then about, services, locations, careers and news, as the site's
own menu links them), and every field carries the page it came from.

Two rules keep it honest:

- A field whose source isn't one of the pages read is dropped. Claude can't
  cite a page it wasn't shown, so a made-up fact has nowhere to point.
- Category fields (sectors, client types, how people apply) take only the
  values the user listed in ``brief:``; anything else becomes "Other".

A few facts need no model at all: whether the site has a Spanish version,
and the year founded when a page says "since 1998" or "founded in 2004".
Those are read with patterns and win over the model's answer.

Off by default (``brief.enabled``): each brief is one Claude call.
"""

from __future__ import annotations

import logging
import re
from datetime import date
from html import unescape as html_unescape
from urllib.parse import urljoin, urlparse

from sellbird.collectors.profile import (
    CAREERS_PATHS, ProfileCollector, _CAREERS_ANCHOR, _CAREERS_SEGMENTS, _strip_code, _text,
)
from sellbird.untrusted import UNTRUSTED_RULE, fence

logger = logging.getLogger("sellbird.brief")

# Which pages to read, in this order, after the homepage. Each kind is found
# by the homepage's own link to it (its words or its path), else by a common
# path. One page per kind.
PAGE_KINDS: tuple[tuple[str, re.Pattern, frozenset, tuple[str, ...]], ...] = (
    ("about",
     re.compile(r"^(about( us)?|our (story|company|history)|who we are|company|history)$", re.I),
     frozenset({"about", "about-us", "aboutus", "our-story", "who-we-are", "company", "history"}),
     ("/about", "/about-us", "/our-story", "/company")),
    ("services",
     re.compile(r"^(services|our services|industries|industries we serve|what we do|solutions"
                r"|staffing services|employers|for employers|clients|for clients)$", re.I),
     frozenset({"services", "our-services", "industries", "what-we-do", "solutions",
                "employers", "for-employers", "clients"}),
     ("/services", "/industries", "/what-we-do")),
    ("locations",
     re.compile(r"^(locations|our locations|offices|our offices|areas we serve|service areas"
                r"|markets|where we work)$", re.I),
     frozenset({"locations", "our-locations", "offices", "areas-we-serve", "service-areas",
                "markets"}),
     ("/locations", "/offices")),
    ("careers", _CAREERS_ANCHOR, _CAREERS_SEGMENTS, CAREERS_PATHS),
    ("news",
     re.compile(r"^(news|press|newsroom|blog|in the news|media)$", re.I),
     frozenset({"news", "press", "newsroom", "blog", "media"}),
     ("/news", "/press", "/blog")),
)

# Text kept per page: enough for an about page, small enough that six pages
# leave room for the instructions.
PAGE_TEXT_CHARS = 4000
SUMMARY_CHARS = 700
ITEM_CHARS = 200
MAX_ITEMS = 8
STAFF_SIZES = ("1-9", "10-49", "50-100", "100+")
OTHER = "Other"

_FOUNDED_RE = re.compile(
    r"\b(?:founded|established|est\.?|since|serving [\w\s,]{0,40}? since|in business since)"
    r"\s+(?:in\s+)?((?:18|19|20)\d{2})\b", re.I)
_SPANISH_LINK_RE = re.compile(r"""(?is)<(?:a|link)\b[^>]*\bhreflang=["']es(?:-[a-z]{2,3})?["']""")
_SPANISH_ANCHOR_RE = re.compile(r"(?is)<a\b[^>]*>\s*(?:español|espanol|en español|spanish)\s*</a>")
_HTML_LANG_ES_RE = re.compile(r"""(?is)<html\b[^>]*\blang=["']es\b""")


def find_pages(home: str, site: str, domain: str) -> list[tuple[str, str]]:
    """[(kind, url)] for the pages the homepage links to, one per kind, in
    PAGE_KINDS order. Only the company's own domain (or a subdomain)."""
    found: dict[str, str] = {}
    for link in re.finditer(r'(?is)<a\b[^>]*href=["\']([^"\'#]+)["\'][^>]*>(.*?)</a>',
                            _strip_code(home)):
        url = urljoin(site + "/", link.group(1).strip())
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().removeprefix("www.")
        if parsed.scheme not in ("http", "https") or not (
                host == domain or host.endswith("." + domain)):
            continue
        segments = {seg.lower() for seg in parsed.path.split("/") if seg}
        if not segments and host == domain:
            continue
        anchor = html_unescape(
            re.sub(r"\s+", " ", re.sub(r"(?s)<[^>]+>", " ", link.group(2))).strip())
        for kind, anchor_re, kind_segments, _ in PAGE_KINDS:
            if kind in found:
                continue
            if anchor_re.match(anchor) or segments & kind_segments:
                found[kind] = url.split("#")[0]
                break
    return [(kind, found[kind]) for kind, *_ in PAGE_KINDS if kind in found]


def spanish_site(pages: list[tuple[str, str]]) -> tuple[bool, str]:
    """(True, page) when a page links a Spanish version of the site or is in
    Spanish itself; (False, "") otherwise."""
    for url, html in pages:
        if (_SPANISH_LINK_RE.search(html) or _SPANISH_ANCHOR_RE.search(html)
                or _HTML_LANG_ES_RE.search(html)):
            return True, url
    return False, ""


def year_founded(pages: list[tuple[str, str]], today: date | None = None) -> tuple[int, str]:
    """(year, page) from "founded in 2004", "since 1998", "est. 2011"; (0, "")."""
    this_year = (today or date.today()).year
    for url, html in pages:
        for match in _FOUNDED_RE.finditer(_text(html)):
            year = int(match.group(1))
            if 1850 <= year <= this_year:
                return year, url
    return 0, ""


def build_prompt(company: str, pages: list[tuple[str, str]], *, sectors: list[str],
                 client_types: list[str], apply_channels: list[str]) -> str:
    """The instruction for one company's brief. Pages go in fenced."""
    blocks = []
    for url, html in pages:
        text = _text(html).strip()[:PAGE_TEXT_CHARS]
        blocks.append(f"PAGE {url}\n" + fence(text, "company website"))
    optional = []
    if sectors:
        optional.append(
            f'  "sectors": {{"value": [one or more of {sectors} or "{OTHER}"], "source": "<page url>"}},')
    if client_types:
        optional.append(
            f'  "client_types": {{"value": [one or more of {client_types} or "{OTHER}"], "source": "<page url>"}},')
    if apply_channels:
        optional.append(
            f'  "apply_channels": {{"value": [one or more of {apply_channels} or "{OTHER}"], "source": "<page url>"}},')
    optional_lines = ("\n" + "\n".join(optional)) if optional else ""
    return f"""You are writing a short, factual brief about one company, {company!r}, for a salesperson
who will write to them. Use only what these pages of the company's own website say.

{chr(10).join(blocks)}

{UNTRUSTED_RULE}

Return one JSON object. Every field has the exact URL of the page it came from as "source",
copied from a PAGE line above. Leave out any field the pages don't support: never guess,
never use what you know from elsewhere. Write in plain English.

{{
  "summary": {{"value": "3 to 5 sentences: what they do, for whom, and where", "source": "<page url>"}},
  "markets_served": {{"value": ["city, region or state they say they serve"], "source": "<page url>"}},
  "milestones": [{{"date": "YYYY or YYYY-MM, as the page gives it", "text": "one line", "source": "<page url>"}}],{optional_lines}
  "year_founded": {{"value": 2004, "source": "<page url>"}},
  "staff_size": {{"value": "one of {list(STAFF_SIZES)}, only if a page states their own headcount", "source": "<page url>"}}
}}

Milestones are things the company did: an opening, an anniversary, an award, a new office,
a new service. Never name the company's clients unless a page names them."""


def _source(item, allowed: set[str]) -> str:
    """The item's source when it is one of the pages read, else ""."""
    if not isinstance(item, dict):
        return ""
    src = str(item.get("source") or "").strip()
    return src if src in allowed else ""


def _short(value, limit: int = ITEM_CHARS) -> str:
    return " ".join(str(value or "").split())[:limit]


def _pick(values, allowed: list[str]) -> list[str]:
    """The listed values that are allowed (case-insensitive); anything else
    becomes "Other". In the allowed order, no repeats."""
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        return []
    lookup = {a.lower(): a for a in allowed}
    chosen, other = set(), False
    for value in values:
        key = _short(value).lower()
        if not key:
            continue
        if key in lookup:
            chosen.add(lookup[key])
        else:
            other = True
    out = [a for a in allowed if a in chosen]
    if other and OTHER not in out:
        out.append(OTHER)
    return out


def clean_brief(raw, page_urls: list[str], *, sectors: list[str], client_types: list[str],
                apply_channels: list[str], today: date | None = None) -> dict:
    """Keep only the fields that cite a page that was read, in the shape the
    store and the export expect: {field: {"value": ..., "source": url}}."""
    if not isinstance(raw, dict):
        return {}
    allowed = set(page_urls)
    this_year = (today or date.today()).year
    out: dict = {}

    summary = raw.get("summary")
    src = _source(summary, allowed)
    text = _short(summary.get("value"), SUMMARY_CHARS) if src else ""
    if text:
        out["summary"] = {"value": text, "source": src}

    markets = raw.get("markets_served")
    src = _source(markets, allowed)
    if src:
        values = markets.get("value")
        values = [values] if isinstance(values, str) else values
        items = [_short(v) for v in values or [] if _short(v)][:MAX_ITEMS]
        if items:
            out["markets_served"] = {"value": items, "source": src}

    milestones = []
    for item in raw.get("milestones") or []:
        src = _source(item, allowed)
        text = _short(item.get("text")) if src else ""
        if text:
            milestones.append({"date": _short(item.get("date"), 20), "text": text, "source": src})
    if milestones:
        out["milestones"] = milestones[:MAX_ITEMS]

    for key, choices in (("sectors", sectors), ("client_types", client_types),
                         ("apply_channels", apply_channels)):
        item = raw.get(key)
        src = _source(item, allowed) if choices else ""
        picked = _pick(item.get("value"), choices) if src else []
        if picked:
            out[key] = {"value": picked, "source": src}

    item = raw.get("year_founded")
    src = _source(item, allowed)
    if src:
        try:
            year = int(str(item.get("value")).strip()[:4])
        except (TypeError, ValueError):
            year = 0
        if 1850 <= year <= this_year:
            out["year_founded"] = {"value": year, "source": src}

    item = raw.get("staff_size")
    src = _source(item, allowed)
    size = _short(item.get("value"), 10) if src else ""
    if size in STAFF_SIZES:
        out["staff_size"] = {"value": size, "source": src}
    return out


def add_pattern_facts(brief: dict, pages: list[tuple[str, str]], today: date | None = None) -> dict:
    """Facts read with patterns, which win over the model: a Spanish version
    of the site, and the year founded. Also years in business."""
    spanish, where = spanish_site(pages)
    brief["spanish_website"] = {"value": spanish, "source": where or (pages[0][0] if pages else "")}
    year, where = year_founded(pages, today)
    if year:
        brief["year_founded"] = {"value": year, "source": where}
    founded = (brief.get("year_founded") or {}).get("value")
    if founded:
        brief["years_in_business"] = {"value": (today or date.today()).year - int(founded),
                                      "source": brief["year_founded"]["source"]}
    return brief


def brief_facts(record: dict | None, limit_milestones: int = 2) -> list[str]:
    """The Writer's fact lines from a stored brief (empty without one)."""
    if not record:
        return []
    brief = record.get("brief") or {}
    lines = []
    summary = (brief.get("summary") or {}).get("value")
    if summary:
        lines.append(f"- What their own site says they do: {summary}")
    markets = (brief.get("markets_served") or {}).get("value")
    if markets:
        lines.append(f"- Where they work: {', '.join(markets)}")
    sectors = [s for s in (brief.get("sectors") or {}).get("value") or [] if s != OTHER]
    if sectors:
        lines.append(f"- Sectors: {', '.join(sectors)}")
    for milestone in (brief.get("milestones") or [])[:limit_milestones]:
        when = f" ({milestone['date']})" if milestone.get("date") else ""
        lines.append(f"- Milestone on their site{when}: {milestone['text']}")
    years = (brief.get("years_in_business") or {}).get("value")
    if years:
        lines.append(f"- In business for about {years} years")
    return lines


class BriefCollector(ProfileCollector):
    """Reads a company's own pages and has Claude write its brief."""

    def __init__(self, state, brain, config, timeout: float = 12.0):
        super().__init__(state, confirmed=set(), timeout=timeout)
        self.brain = brain
        settings = getattr(config, "brief", None)
        self.sectors = list(getattr(settings, "sectors", []) or [])
        self.client_types = list(getattr(settings, "client_types", []) or [])
        self.apply_channels = list(getattr(settings, "apply_channels", []) or [])
        self.max_pages = int(getattr(settings, "max_pages", 6) or 6)

    async def read_pages(self, domain: str) -> list[tuple[str, str]]:
        """[(url, html)]: the homepage, then the pages it links, capped."""
        domain = domain.lower().removeprefix("www.").strip("/")
        site, home = await self._resolve_site(domain)
        if not home:
            return []
        pages = [(site, home)]
        linked = dict(find_pages(home, site, domain))
        for kind, _, _, paths in PAGE_KINDS:
            if len(pages) >= self.max_pages:
                break
            url = linked.get(kind)
            html = await self._get(url) if url else ""
            if not (html and len(html) > 500):
                url, html = await self._first_present(site, paths)
            if url and html and url not in {u for u, _ in pages}:
                pages.append((url, html))
        return pages

    async def write_brief(self, company: dict) -> dict | None:
        """Write and store one company's brief; return the stored record."""
        domain = (company.get("domain") or "").strip()
        if not domain:
            return None
        pages = await self.read_pages(domain)
        if not pages:
            logger.info(f"brief: {domain} unreachable, no brief written")
            return None
        prompt = build_prompt(company.get("name") or domain, pages, sectors=self.sectors,
                              client_types=self.client_types, apply_channels=self.apply_channels)
        raw = await self.brain.think_json(prompt, session_id="sellbird-company-brief",
                                          agent="writer", task="company_brief")
        urls = [u for u, _ in pages]
        brief = clean_brief(raw, urls, sectors=self.sectors, client_types=self.client_types,
                            apply_channels=self.apply_channels)
        if raw is None and not brief:
            # The model didn't answer: no brief rather than an empty one that
            # would count as written and wait a whole stale period.
            return None
        brief = add_pattern_facts(brief, pages)
        version = await self.state.save_company_brief(
            company["id"], brief, urls, model=getattr(self.brain, "model", "") or "")
        logger.info(f"brief: {domain} analysed (version {version}, {len(urls)} page(s))")
        return await self.state.get_company_brief(company["id"])


async def ensure_brief(state, brain, config, company_id: str) -> dict | None:
    """The company's brief, written first when briefs are on and it has none
    or only a stale one. Never raises: a failed brief just means no brief."""
    settings = getattr(config, "brief", None)
    record = await state.get_company_brief(company_id) if company_id else None
    if not company_id or not getattr(settings, "enabled", False):
        return record
    stale = int(getattr(settings, "stale_days", 90) or 90)
    if record and not _older_than(record.get("analyzed_at"), stale):
        return record
    try:
        company = await state.get_company(company_id)
        if company is None or not company.domain:
            return record
        async with BriefCollector(state, brain, config) as collector:
            return await collector.write_brief(company.model_dump()) or record
    except Exception as e:
        logger.warning(f"brief: not written for {company_id}: {type(e).__name__}: {e}")
        return record


def _older_than(when, days: int) -> bool:
    """True when ``when`` (a stored UTC timestamp) is more than ``days`` old,
    or can't be read."""
    from datetime import datetime, timedelta, timezone
    try:
        stamp = datetime.fromisoformat(str(when).replace("Z", "").replace("T", " ").split(".")[0])
    except (TypeError, ValueError):
        return True
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return stamp < now - timedelta(days=days)


async def write_briefs(state, brain, config, limit: int = 20, company_ids: list[str] | None = None,
                       only_with_contacts: bool = True) -> int:
    """Write briefs for the companies that need one (or the ones named).
    Returns how many were written."""
    settings = getattr(config, "brief", None)
    if company_ids:
        companies = []
        for cid in company_ids:
            company = await state.get_company(cid)
            if company is not None:
                companies.append(company.model_dump())
    else:
        companies = await state.companies_needing_brief(
            limit=limit, stale_days=int(getattr(settings, "stale_days", 90) or 90),
            only_with_contacts=only_with_contacts)
    written = 0
    async with BriefCollector(state, brain, config) as collector:
        for company in companies:
            try:
                if await collector.write_brief(company):
                    written += 1
            except Exception as e:
                logger.warning(f"brief: failed for {company.get('domain')}: {e}")
    return written
