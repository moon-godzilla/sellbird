"""Prospect-list export — the list itself is the product.

Produces a CSV that drops straight into Instantly, Smartlead, or any
sequencer (email / first_name / last_name / company_name / personalization
columns), plus Sellbird's own quality columns (score, email_status, signals)
so a human can eyeball what they're getting.
"""

import csv
import io
import logging

from sellbird.gate import do_not_contact_match
from sellbird.state import StateManager

logger = logging.getLogger("sellbird.export")

# Column order chosen so the file imports cleanly into cold-email tools
# without remapping; extra columns are simply available as custom variables.
CSV_COLUMNS = [
    "email", "first_name", "last_name", "company_name", "title",
    "website", "linkedin_url", "industry", "personalization",
    "email_status", "score", "seniority", "source", "status", "created_at",
    # Company and verification detail, for a CRM (after the sequencer columns,
    # so a file that imported cleanly before still does).
    "company_phone", "company_address", "company_location", "company_postal_code",
    "facebook_url", "instagram_url", "linkedin_company_url", "other_social_urls",
    "email_verifier", "email_verifier_result", "email_verified_at",
    "company_id", "prospect_id", "company_discovered_at",
    # The company brief (brief.enabled): each value as the brief has it, and
    # every page it was read from. Lists are joined with "; ".
    "company_summary", "company_sectors", "company_markets_served", "company_milestones",
    "company_client_types", "company_apply_channels", "company_spanish_website",
    "company_year_founded", "company_years_in_business", "company_staff_size",
    "company_brief_sources", "company_analyzed_at", "company_analysis_version",
]

# Social platforms with a column of their own; the rest share other_social_urls.
_SOCIAL_COLUMNS = {"facebook": "facebook_url", "instagram": "instagram_url",
                   "linkedin": "linkedin_company_url"}

DEFAULT_EMAIL_STATUSES = ["verified", "risky"]


async def collect_prospects(
    state: StateManager,
    email_statuses: list[str] | None = None,
    min_score: int = 0,
    statuses: list[str] | None = None,
    include_all: bool = False,
    config=None,
) -> list[dict]:
    """Fetch prospects matching the filters as export-ready dicts.

    Default view is the *deliverable* list (verified + risky emails).
    Outreach exports exclude opted-out prospects even with explicit filters.
    ``include_all`` disables every filter for a full dump.
    """
    import aiosqlite

    from sellbird import storage

    where = []
    params: list = []
    if not include_all:
        # Opt-outs must not be reintroduced by an outreach filter. IS NOT also
        # preserves legacy NULL statuses; only known opt-outs are suppressed.
        where.append("status IS NOT ?")
        params.append("opted_out")
        wanted = email_statuses if email_statuses is not None else DEFAULT_EMAIL_STATUSES
        if wanted:
            placeholders = ",".join("?" for _ in wanted)
            where.append(f"email != '' AND email_status IN ({placeholders})")
            params.extend(wanted)
        if min_score > 0:
            where.append("score >= ?")
            params.append(min_score)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            where.append(f"status IN ({placeholders})")
            params.extend(statuses)

    sql = "SELECT * FROM prospects"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY score DESC, created_at DESC"

    async with storage.connect(state.db_path) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(sql, params) as cursor:
            rows = [dict(r) for r in await cursor.fetchall()]

    if not include_all:
        # A list for another sequencer is still contact: leave out anyone on
        # compliance.do_not_contact, as the send gate would.
        rows = [r for r in rows
                if not do_not_contact_match(r.get("email") or "", _do_not_contact(config))]

    companies, socials = await _company_detail(
        state, {r.get("company_id") or "" for r in rows} - {""})
    briefs: dict[str, dict] = {}
    if hasattr(state, "get_company_brief"):
        for company_id in companies:
            record = await state.get_company_brief(company_id)
            if record:
                briefs[company_id] = record
    verifications = {}
    if hasattr(state, "email_verifications"):
        verifications = await state.email_verifications([r.get("email") or "" for r in rows])

    out = []
    for r in rows:
        company = companies.get(r.get("company_id") or "", {})
        profiles = socials.get(r.get("company_id") or "", {})
        checked = verifications.get((r.get("email") or "").strip().lower(), {})
        out.append({
            "email": r.get("email", ""),
            "first_name": r.get("first_name", ""),
            "last_name": r.get("last_name", ""),
            "company_name": r.get("company", ""),
            "title": r.get("title", ""),
            "website": r.get("source_url", ""),
            "linkedin_url": r.get("linkedin_url", ""),
            "industry": r.get("industry", ""),
            "personalization": r.get("personalization_notes", ""),
            "email_status": r.get("email_status", ""),
            "score": r.get("score", 0),
            "seniority": r.get("seniority", ""),
            "source": r.get("source", ""),
            "status": r.get("status", ""),
            "created_at": r.get("created_at", ""),
            "company_phone": company.get("phone") or "",
            "company_address": company.get("address") or "",
            "company_location": company.get("location") or "",
            "company_postal_code": company.get("postal_code") or "",
            **{column: profiles.get(platform, "") for platform, column in _SOCIAL_COLUMNS.items()},
            "other_social_urls": " ".join(url for platform, url in sorted(profiles.items())
                                          if platform not in _SOCIAL_COLUMNS),
            "email_verifier": checked.get("verifier") or "",
            "email_verifier_result": checked.get("result") or "",
            "email_verified_at": checked.get("verified_at") or "",
            "company_id": r.get("company_id") or "",
            "prospect_id": r.get("id") or "",
            "company_discovered_at": company.get("created_at") or "",
            **_brief_columns(briefs.get(r.get("company_id") or "")),
        })
    return out


_BRIEF_COLUMNS = CSV_COLUMNS[CSV_COLUMNS.index("company_summary"):]


def _brief_value(brief: dict, key: str) -> str:
    value = (brief.get(key) or {}).get("value") if isinstance(brief.get(key), dict) else None
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return "; ".join(str(v) for v in value)
    return str(value)


def _brief_columns(record: dict | None) -> dict:
    """The export's brief columns for one company (blank without a brief)."""
    if not record:
        return dict.fromkeys(_BRIEF_COLUMNS, "")
    brief = record.get("brief") or {}
    milestones = "; ".join(
        (f"{m.get('date')}: " if m.get("date") else "") + f"{m.get('text')} ({m.get('source')})"
        for m in brief.get("milestones") or [] if isinstance(m, dict) and m.get("text"))
    return {
        "company_summary": _brief_value(brief, "summary"),
        "company_sectors": _brief_value(brief, "sectors"),
        "company_markets_served": _brief_value(brief, "markets_served"),
        "company_milestones": milestones,
        "company_client_types": _brief_value(brief, "client_types"),
        "company_apply_channels": _brief_value(brief, "apply_channels"),
        "company_spanish_website": _brief_value(brief, "spanish_website"),
        "company_year_founded": _brief_value(brief, "year_founded"),
        "company_years_in_business": _brief_value(brief, "years_in_business"),
        "company_staff_size": _brief_value(brief, "staff_size"),
        "company_brief_sources": " ".join(record.get("sources") or []),
        "company_analyzed_at": record.get("analyzed_at") or "",
        "company_analysis_version": record.get("version") or "",
    }


async def _company_detail(state: StateManager, company_ids: set[str]
                          ) -> tuple[dict[str, dict], dict[str, dict[str, str]]]:
    """Each company's row, and its latest social profile per platform."""
    if not company_ids:
        return {}, {}
    import aiosqlite

    from sellbird import storage

    ids = sorted(company_ids)
    companies: dict[str, dict] = {}
    socials: dict[str, dict[str, str]] = {}
    async with storage.connect(state.db_path) as db:
        db.row_factory = aiosqlite.Row
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            async with db.execute(
                f"SELECT * FROM companies WHERE id IN ({marks})", chunk
            ) as cursor:
                for row in await cursor.fetchall():
                    companies[row["id"]] = dict(row)
            # Oldest first, so the latest observation per platform wins.
            async with db.execute(
                f"""SELECT company_id, value_text, evidence_url FROM observations
                    WHERE signal_code = 'SOCIAL_PROFILE' AND company_id IN ({marks})
                    ORDER BY observed_at""", chunk,
            ) as cursor:
                for row in await cursor.fetchall():
                    if row["value_text"] and row["evidence_url"]:
                        socials.setdefault(row["company_id"], {})[row["value_text"]] = \
                            row["evidence_url"]
    return companies, socials


def _do_not_contact(config) -> list[str]:
    from sellbird.config import (
        ConfigError, ConfigFileNotFoundError, do_not_contact_from_file, live_do_not_contact,
    )
    if config is not None:
        return live_do_not_contact(config)
    try:
        return do_not_contact_from_file()
    except (ConfigFileNotFoundError, FileNotFoundError):
        return []
    except Exception as e:
        # Never export the people the list was meant to keep out.
        raise ConfigError(f"compliance.do_not_contact couldn't be read ({e}). "
                          "Fix it before exporting.") from e


def to_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buf.getvalue()


async def export_prospects_csv(
    state: StateManager,
    out_path: str | None = None,
    email_statuses: list[str] | None = None,
    min_score: int = 0,
    statuses: list[str] | None = None,
    include_all: bool = False,
    config=None,
) -> tuple[int, str]:
    """Export prospects to CSV. Returns (row_count, csv_text).

    Writes to ``out_path`` when given; caller handles printing/serving.
    """
    rows = await collect_prospects(
        state,
        email_statuses=email_statuses,
        min_score=min_score,
        statuses=statuses,
        include_all=include_all,
        config=config,
    )
    text = to_csv(rows)
    if out_path:
        with open(out_path, "w", newline="", encoding="utf-8") as f:
            f.write(text)
        logger.info(f"Exported {len(rows)} prospects to {out_path}")
    return len(rows), text
