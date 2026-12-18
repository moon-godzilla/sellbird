"""The company brief (a sourced summary of each company, read off its own
site) and the re-check of an address before its first email.

Every business and person here is fictional.
"""

import os
import tempfile
from datetime import date
from types import SimpleNamespace

import pytest
import pytest_asyncio

import sellbird.collectors.brief as B
import sellbird.integrations.email_finder as ef
from sellbird.agents.sender import REVERIFY_INVALID, REVERIFY_RISKY, Sender
from sellbird.config import BriefConfig, EnvConfig
from sellbird.export import CSV_COLUMNS, collect_prospects
from sellbird.models.company import Company
from sellbird.models.prospect import Prospect
from sellbird.state import StateManager

SITE = "https://example.com"
HOME = f"""<html lang="en"><head>
<link rel="alternate" hreflang="es" href="{SITE}/es/"></head><body>
<nav><a href="/">Home</a> <a href="/about-us">About Us</a> <a href="/what-we-do">Services</a>
<a href="https://jobs.example.com/openings">Careers</a> <a href="/press">Press</a>
<a href="https://www.facebook.com/example">Facebook</a> <a href="https://other.example.org/about">About them</a></nav>
<p>Example Staffing has placed event and banquet staff since 1998.</p></body></html>"""
ABOUT = "<html><body>" + "<p>Example Staffing opened its second office in 2023.</p>" * 20 + "</body></html>"

ALLOWED = dict(sectors=["Events", "Banquets", "Hotels"], client_types=["Hotels", "Venues"],
               apply_channels=["Web Form", "ATS", "Text"])


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmp:
        sm = StateManager(os.path.join(tmp, "test.db"))
        await sm.init_db()
        yield sm


def test_pages_come_from_the_site_own_menu():
    pages = B.find_pages(HOME, SITE, "example.com")
    assert pages == [
        ("about", f"{SITE}/about-us"),
        ("services", f"{SITE}/what-we-do"),
        ("careers", "https://jobs.example.com/openings"),
        ("news", f"{SITE}/press"),
    ]


def test_pattern_facts_spanish_site_and_year_founded():
    pages = [(SITE, HOME), (f"{SITE}/about-us", ABOUT)]
    brief = B.add_pattern_facts({}, pages, today=date(2026, 6, 1))
    assert brief["spanish_website"] == {"value": True, "source": SITE}
    assert brief["year_founded"] == {"value": 1998, "source": SITE}
    assert brief["years_in_business"]["value"] == 28
    assert B.spanish_site([(SITE, "<html><body><a href='/x'>Contact</a></body></html>")]) == (False, "")


def test_a_field_citing_a_page_not_read_is_dropped():
    raw = {
        "summary": {"value": "Places event staff across one state.", "source": SITE},
        "markets_served": {"value": ["Springfield"], "source": "https://elsewhere.example.net"},
        "milestones": [
            {"date": "2023", "text": "Opened a second office.", "source": f"{SITE}/about-us"},
            {"date": "2020", "text": "An award nobody can find.", "source": "https://made.up/"},
        ],
        "sectors": {"value": ["events", "Cleaning"], "source": SITE},
        "client_types": {"value": ["Hotels"], "source": "not a url"},
        "apply_channels": {"value": "ATS", "source": SITE},
        "year_founded": {"value": "3020", "source": SITE},
        "staff_size": {"value": "about 40", "source": SITE},
    }
    brief = B.clean_brief(raw, [SITE, f"{SITE}/about-us"], today=date(2026, 6, 1), **ALLOWED)
    assert brief["summary"]["value"] == "Places event staff across one state."
    assert "markets_served" not in brief
    assert [m["text"] for m in brief["milestones"]] == ["Opened a second office."]
    assert brief["sectors"]["value"] == ["Events", "Other"]
    assert "client_types" not in brief
    assert brief["apply_channels"]["value"] == ["ATS"]
    assert "year_founded" not in brief and "staff_size" not in brief
    assert B.clean_brief("not json", [SITE], **ALLOWED) == {}


def test_category_fields_are_left_out_when_no_values_are_configured():
    raw = {"sectors": {"value": ["Events"], "source": SITE}}
    assert B.clean_brief(raw, [SITE], sectors=[], client_types=[], apply_channels=[]) == {}
    prompt = B.build_prompt("Example Staffing", [(SITE, HOME)],
                            sectors=[], client_types=[], apply_channels=[])
    assert '"sectors"' not in prompt and "<untrusted" in prompt


@pytest.mark.asyncio
async def test_briefs_are_versioned_and_only_companies_with_a_contact_need_one(state):
    with_contact = await state.add_company(Company(name="Example Staffing", domain="example.com"))
    without = await state.add_company(Company(name="Sample Temps", domain="sample.example"))
    await state.add_prospect(Prospect(first_name="Jane", last_name="Doe", email="jane@example.com",
                                      email_status="verified", company_id=with_contact))
    needing = await state.companies_needing_brief()
    assert [c["id"] for c in needing] == [with_contact]
    assert {c["id"] for c in await state.companies_needing_brief(only_with_contacts=False)} == {
        with_contact, without}

    assert await state.save_company_brief(with_contact, {"summary": {"value": "a"}}, [SITE]) == 1
    assert await state.save_company_brief(with_contact, {"summary": {"value": "b"}}, [SITE]) == 2
    record = await state.get_company_brief(with_contact)
    assert record["brief"]["summary"]["value"] == "b" and record["sources"] == [SITE]
    assert record["version"] == 2 and record["analyzed_at"]
    assert await state.companies_needing_brief() == []
    assert await state.get_company_brief(without) is None


class FakeBrain:
    model = "test-model"

    def __init__(self, answer):
        self.answer = answer
        self.calls = 0

    async def think_json(self, prompt, **kwargs):
        self.calls += 1
        return self.answer


@pytest.mark.asyncio
async def test_ensure_brief_writes_once_when_on_and_never_when_off(state, monkeypatch):
    cid = await state.add_company(Company(name="Example Staffing", domain="example.com"))

    async def pages(self, domain):
        return [(SITE, HOME), (f"{SITE}/about-us", ABOUT)]

    monkeypatch.setattr(B.BriefCollector, "read_pages", pages)
    brain = FakeBrain({
        "summary": {"value": "Places event and banquet staff.", "source": SITE},
        "milestones": [{"date": "2023", "text": "Opened a second office.",
                        "source": f"{SITE}/about-us"}],
        "markets_served": {"value": ["Springfield", "Shelbyville"], "source": SITE},
    })
    off = SimpleNamespace(brief=BriefConfig())
    assert await B.ensure_brief(state, brain, off, cid) is None
    assert brain.calls == 0

    on = SimpleNamespace(brief=BriefConfig(enabled=True, **ALLOWED))
    record = await B.ensure_brief(state, brain, on, cid)
    assert record["version"] == 1 and brain.calls == 1
    assert record["brief"]["spanish_website"]["value"] is True
    assert record["brief"]["year_founded"]["value"] == 1998
    await B.ensure_brief(state, brain, on, cid)
    assert brain.calls == 1     # fresh: not written again

    lines = B.brief_facts(record)
    assert lines[0] == "- What their own site says they do: Places event and banquet staff."
    assert "- Where they work: Springfield, Shelbyville" in lines
    assert "- Milestone on their site (2023): Opened a second office." in lines


@pytest.mark.asyncio
async def test_no_brief_is_stored_when_the_model_does_not_answer(state, monkeypatch):
    cid = await state.add_company(Company(name="Example Staffing", domain="example.com"))

    async def pages(self, domain):
        return [(SITE, HOME)]

    monkeypatch.setattr(B.BriefCollector, "read_pages", pages)
    on = SimpleNamespace(brief=BriefConfig(enabled=True))
    assert await B.ensure_brief(state, FakeBrain(None), on, cid) is None
    assert await state.get_company_brief(cid) is None


@pytest.mark.asyncio
async def test_export_carries_the_brief(state):
    cid = await state.add_company(Company(name="Example Staffing", domain="example.com"))
    await state.add_prospect(Prospect(first_name="Jane", last_name="Doe", email="jane@example.com",
                                      email_status="verified", email_verified=True,
                                      company="Example Staffing", company_id=cid))
    (blank,) = await collect_prospects(state)
    assert set(blank) == set(CSV_COLUMNS) and blank["company_summary"] == ""

    await state.save_company_brief(cid, {
        "summary": {"value": "Places event staff.", "source": SITE},
        "sectors": {"value": ["Events", "Banquets"], "source": SITE},
        "milestones": [{"date": "2023", "text": "Second office.", "source": f"{SITE}/about-us"}],
        "spanish_website": {"value": False, "source": SITE},
        "year_founded": {"value": 1998, "source": SITE},
    }, [SITE, f"{SITE}/about-us"])
    (row,) = await collect_prospects(state)
    assert row["company_summary"] == "Places event staff."
    assert row["company_sectors"] == "Events; Banquets"
    assert row["company_milestones"] == f"2023: Second office. ({SITE}/about-us)"
    assert row["company_spanish_website"] == "no"
    assert row["company_year_founded"] == "1998"
    assert row["company_brief_sources"] == f"{SITE} {SITE}/about-us"
    assert row["company_analysis_version"] == 1 and row["company_analyzed_at"]


# ── Re-check before the first email ──


def _sender(state, days=30, allow_risky=False):
    config = SimpleNamespace(channels=SimpleNamespace(email=SimpleNamespace(
        reverify_after_days=days, provider="smtp", send_to_risky=allow_risky)))
    sender = Sender.__new__(Sender)
    sender.config, sender.state, sender.env = config, state, EnvConfig()
    return sender


async def _person(state, email="jane@example.com"):
    pid = await state.add_prospect(Prospect(first_name="Jane", last_name="Doe", email=email,
                                            email_status="verified", email_verified=True))
    return await state.get_prospect(pid)


async def _age_check(state, email, days):
    import aiosqlite
    async with aiosqlite.connect(state.db_path) as db:
        await db.execute("UPDATE email_verifications SET verified_at = datetime('now', ?) "
                         "WHERE email = ?", (f"-{days} days", email))
        await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, expected, status", [
    ("invalid", ("cancelled", REVERIFY_INVALID), "invalid"),
    ("risky", ("cancelled", REVERIFY_RISKY), "risky"),
    ("verified", None, "verified"),
    (None, None, "verified"),          # no verifier could tell: earlier grade stands
])
async def test_an_old_check_is_redone_before_the_first_email(state, monkeypatch, answer,
                                                             expected, status):
    person = await _person(state)
    await state.record_email_verification("jane@example.com", "verified", "reoon", "safe")
    await _age_check(state, "jane@example.com", 45)
    calls = []

    async def recheck(email, env=None, state=None):
        calls.append(email)
        return answer

    monkeypatch.setattr(ef, "reverify_address", recheck)
    item = {"to_email": "jane@example.com", "kind": "sequence", "step": 1}
    assert await _sender(state)._reverify(item, person, allow_risky=False) == expected
    assert calls == ["jane@example.com"]
    assert (await state.get_prospect(person.id)).email_status == status


@pytest.mark.asyncio
async def test_a_recent_check_or_a_switched_off_setting_sends_as_is(state, monkeypatch):
    person = await _person(state)
    await state.record_email_verification("jane@example.com", "verified", "reoon", "safe")
    await _age_check(state, "jane@example.com", 10)

    async def recheck(email, env=None, state=None):
        raise AssertionError("no re-check expected")

    monkeypatch.setattr(ef, "reverify_address", recheck)
    item = {"to_email": "jane@example.com", "kind": "sequence", "step": 1}
    assert await _sender(state)._reverify(item, person, allow_risky=False) is None
    await _age_check(state, "jane@example.com", 400)
    assert await _sender(state, days=0)._reverify(item, person, allow_risky=False) is None
    # A catch-all is fine again when send_to_risky is on.
    monkeypatch.setattr(ef, "reverify_address", lambda *a, **k: _answer("risky"))
    assert await _sender(state, allow_risky=True)._reverify(item, person, allow_risky=True) is None


async def _answer(value):
    return value


@pytest.mark.asyncio
async def test_a_person_found_recently_without_a_record_is_not_rechecked(state, monkeypatch):
    person = await _person(state)

    async def recheck(email, env=None, state=None):
        raise AssertionError("no re-check expected")

    monkeypatch.setattr(ef, "reverify_address", recheck)
    item = {"to_email": "jane@example.com", "kind": "sequence", "step": 1}
    assert await _sender(state)._reverify(item, person, allow_risky=False) is None


@pytest.mark.asyncio
async def test_reverify_records_a_domain_with_no_mail_server_as_invalid(state, monkeypatch):
    async def no_mx(domain):
        return None

    monkeypatch.setattr(ef, "get_mx_host", no_mx)
    assert await ef.reverify_address("jane@example.com", EnvConfig(), state) == "invalid"
    record = (await state.email_verifications(["jane@example.com"]))["jane@example.com"]
    assert (record["status"], record["verifier"], record["result"]) == ("invalid", "dns", "no_mx")
