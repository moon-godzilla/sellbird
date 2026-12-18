"""The fuller company record: office address, social profiles, the ATS behind
the careers page, and which verifier graded each address.

Every business and person here is fictional.
"""

import os
import sqlite3
import tempfile
from contextlib import closing

import httpx
import pytest
import pytest_asyncio

import sellbird.collectors.discover as D
import sellbird.integrations.email_finder as ef
from sellbird.collectors.profile import ProfileCollector, social_profiles
from sellbird.config import load_config
from sellbird.export import CSV_COLUMNS, collect_prospects
from sellbird.integrations.email_finder import find_email
from sellbird.models.prospect import Prospect
from sellbird.signals import SIGNAL_CATALOG, seed_signal_catalog
from sellbird.state import StateManager


@pytest_asyncio.fixture
async def state():
    with tempfile.TemporaryDirectory() as tmp:
        sm = StateManager(os.path.join(tmp, "test.db"))
        await sm.init_db()
        await seed_signal_catalog(sm)
        for sig in SIGNAL_CATALOG:
            await sm.set_signal_status(sig["code"], "confirmed")
        yield sm


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    async def no_geocode(state, city, radius_km=40, client=None):
        return ""

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(D, "geocode_city", no_geocode)
    monkeypatch.setattr(D.asyncio, "sleep", no_sleep)


class FakeProvider(D.DiscoveryProvider):
    key = "fake"
    label = "Fake"
    cost_note = "free"

    def __init__(self, batches):
        self.batches = list(batches)

    def configured(self, env):
        return True

    def estimate(self, queries):
        return 0.0

    async def fetch(self, client, env, query):
        self.last_cost = 0.0
        return self.batches.pop(0) if self.batches else []


def _companies(state):
    with closing(sqlite3.connect(state.db_path)) as db:
        db.row_factory = sqlite3.Row
        return {r["domain"]: dict(r) for r in db.execute("SELECT * FROM companies")}


# ── Office address ──


@pytest.mark.parametrize("address,expected", [
    ("1400 Example Row, Springfield, IL 62701", "62701"),
    ("1400 Example Row, Springfield, IL 62701-1234, USA", "62701"),
    ("1400 Example Row, Springfield, IL 62701, United States", "62701"),
    ("12345 Example Row, Springfield, IL", ""),     # a street number is not a ZIP
    ("", ""),
])
def test_postal_code_comes_from_the_end_of_the_address(address, expected):
    assert D.postal_code_in(address) == expected


@pytest.mark.asyncio
async def test_dataforseo_listing_keeps_street_and_zip():
    payload = {"status_code": 20000, "cost": 0.0124, "tasks": [{
        "status_code": 20000, "result": [{"items": [{
            "title": "Example Event Staffing", "category": "Employment agency",
            "place_id": "ChIJexample1", "phone": "+15550100123",
            "url": "https://www.example.com/", "domain": "example.com",
            "address": "200 Sample Ave Suite 4, Springfield, IL 62701",
            "address_info": {"address": "200 Sample Ave Suite 4", "city": "Springfield",
                             "zip": "62701", "region": "Illinois"},
        }]}]}]}
    provider = D.DataForSEOListings()
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json=payload))) as client:
        (found,) = await provider.fetch(
            client, {"dataforseo_login": "u", "dataforseo_password": "p"},
            D.DiscoveryQuery(term="staffing agency", location="Springfield, IL",
                             coordinate="39.8,-89.6,30"))
    assert found.address == "200 Sample Ave Suite 4"
    assert found.postal_code == "62701"
    assert found.location == "Springfield, Illinois"


@pytest.mark.asyncio
async def test_discovery_stores_the_address_and_fills_it_in_later(state, monkeypatch):
    config = load_config()
    first = [
        D.Business(name="Example Staffing", domain="example.com", provider="fake"),
        D.Business(name="Sample Staffing", domain="example.net", provider="fake",
                   address="9 Sample St", postal_code="62702", phone="+15550100999"),
    ]
    again = [
        # Found again by a richer source: the empty fields fill in...
        D.Business(name="Example Staffing", domain="example.com", provider="fake",
                   address="200 Sample Ave", postal_code="62701", phone="+15550100123"),
        # ...but a recorded address is never overwritten.
        D.Business(name="Sample Staffing", domain="example.net", provider="fake",
                   address="1 Other Rd", postal_code="99999"),
    ]
    monkeypatch.setitem(D.PROVIDERS, "fake", FakeProvider([first, again]))
    q = [D.DiscoveryQuery(term="staffing agency", location="Springfield")]

    await D.run_discovery(state, config, "fake", q)
    rows = _companies(state)
    assert rows["example.net"]["address"] == "9 Sample St"
    assert rows["example.net"]["postal_code"] == "62702"
    assert rows["example.com"]["address"] == ""

    await D.run_discovery(state, config, "fake", q)
    rows = _companies(state)
    assert rows["example.com"]["address"] == "200 Sample Ave"
    assert rows["example.com"]["postal_code"] == "62701"
    assert rows["example.com"]["phone"] == "+15550100123"
    assert rows["example.net"]["address"] == "9 Sample St"
    assert rows["example.net"]["postal_code"] == "62702"


# ── Social profiles ──


def test_social_profiles_are_the_business_own_pages():
    html = """
    <header><a href="https://www.facebook.com/examplestaffing/">Facebook</a>
      <a href="https://instagram.com/examplestaffing?hl=en">Instagram</a>
      <a href="https://www.linkedin.com/company/example-staffing/">LinkedIn</a>
      <a href="https://x.com/examplestaff">X</a>
      <a href="https://www.tiktok.com/@examplestaffing">TikTok</a>
      <a href="https://www.youtube.com/@examplestaffing">YouTube</a></header>
    """
    assert social_profiles(html) == {
        "facebook": "https://www.facebook.com/examplestaffing",
        "instagram": "https://www.instagram.com/examplestaffing",
        "linkedin": "https://www.linkedin.com/company/example-staffing",
        "x": "https://x.com/examplestaff",
        "tiktok": "https://www.tiktok.com/@examplestaffing",
        "youtube": "https://www.youtube.com/@examplestaffing",
    }


def test_share_buttons_pixels_and_posts_are_not_profiles():
    html = """
    <a href="https://www.facebook.com/sharer/sharer.php?u=https://example.com">Share</a>
    <a href="https://www.facebook.com/tr?id=123&ev=PageView">pixel</a>
    <a href="https://twitter.com/intent/tweet?url=https://example.com">Tweet</a>
    <a href="https://www.linkedin.com/shareArticle?url=https://example.com">Share</a>
    <a href="https://www.linkedin.com/in/some-person">A person</a>
    <a href="https://www.instagram.com/p/AbC123/">A post</a>
    <a href="mailto:hello@example.com">Email</a>
    """
    assert social_profiles(html) == {}


def test_a_facebook_page_without_a_vanity_name_keeps_its_id():
    html = '<a href="https://m.facebook.com/profile.php?id=100012345&ref=foot">Facebook</a>'
    assert social_profiles(html) == {
        "facebook": "https://www.facebook.com/profile.php?id=100012345"}


@pytest.mark.asyncio
async def test_profile_records_social_profiles_and_the_careers_page_ats(state, monkeypatch):
    home = """<html><body><nav><a href="/careers">Careers</a></nav>
      <footer><a href="https://www.facebook.com/examplestaffing">Facebook</a>
      <a href="https://www.instagram.com/examplestaffing/">Instagram</a></footer>
      """ + "<p>Example Staffing places banquet servers.</p>" * 20 + "</body></html>"
    careers = ("<html><body><h1>Join our team</h1>"
               '<a href="https://examplestaffing.applytojob.com/apply">See open jobs</a>'
               + "<p>We hire event staff every week.</p>" * 20 + "</body></html>")
    fetched = []

    async def fake_resolve(self, domain):
        return f"https://{domain}", home

    async def fake_get(self, url):
        fetched.append(url)
        return careers if url.endswith("/careers") else ""

    async def fake_first(self, site, paths):
        return "", ""

    monkeypatch.setattr(ProfileCollector, "_resolve_site", fake_resolve)
    monkeypatch.setattr(ProfileCollector, "_get", fake_get)
    monkeypatch.setattr(ProfileCollector, "_first_present", fake_first)

    async with ProfileCollector(state, {"TECH_STACK", "SOCIAL_PROFILE", "OPEN_ROLES"}) as c:
        obs = await c.profile_company("c1", "example.com")

    socials = {o["value_text"]: o["evidence_url"] for o in obs
               if o["signal_code"] == "SOCIAL_PROFILE"}
    assert socials == {"facebook": "https://www.facebook.com/examplestaffing",
                       "instagram": "https://www.instagram.com/examplestaffing"}
    ats = [o for o in obs if o["signal_code"] == "TECH_STACK"]
    assert [(o["value_text"], o["evidence_url"]) for o in ats] == [
        ("JazzHR", "https://example.com/careers")]
    # The ATS check and the open-roles check share one fetch of the careers page.
    assert fetched.count("https://example.com/careers") == 1


@pytest.mark.asyncio
async def test_no_careers_fetch_when_the_homepage_already_names_the_ats(state, monkeypatch):
    home = ('<a href="/careers">Careers</a><a href="https://hire.myavionte.com/x">Apply</a>'
            + "<p>filler</p>" * 100)
    fetched = []

    async def fake_resolve(self, domain):
        return f"https://{domain}", home

    async def fake_get(self, url):
        fetched.append(url)
        return ""

    monkeypatch.setattr(ProfileCollector, "_resolve_site", fake_resolve)
    monkeypatch.setattr(ProfileCollector, "_get", fake_get)
    async with ProfileCollector(state, {"TECH_STACK"}) as c:
        obs = await c.profile_company("c1", "example.com")
    assert [o["value_text"] for o in obs if o["signal_code"] == "TECH_STACK"] == ["Avionte"]
    assert fetched == []


# ── Which verifier graded the address ──


class Env:
    def __init__(self, **kw):
        self.reoon_api_key = kw.get("reoon", "")
        self.zerobounce_api_key = kw.get("zerobounce", "")


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,status", [
    ({"status": "safe", "catch_all": False}, "verified"),
    ({"status": "catch_all", "catch_all": True}, "risky"),
    ({"status": "disposable", "catch_all": False}, "invalid"),
    ({"status": "unknown", "catch_all": False}, "guess"),
])
async def test_the_verifier_answer_is_kept_with_the_address(state, monkeypatch, answer, status):
    async def google_mx(domain):
        return "aspmx.l.google.com"

    async def fake_reoon(email, key):
        return answer

    monkeypatch.setattr(ef, "get_mx_host", google_mx)
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "")
    monkeypatch.setattr(ef, "verify_reoon", fake_reoon)

    result = await find_email("Jane", "Doe", "example.com", env=Env(reoon="k"), state=state)
    assert result.status == status
    record = (await state.email_verifications([result.email]))[result.email]
    assert (record["verifier"], record["result"], record["status"]) == (
        "reoon", answer["status"], status)
    assert record["verified_at"]


@pytest.mark.asyncio
async def test_nothing_is_recorded_without_a_verifier(state, monkeypatch):
    async def google_mx(domain):
        return "aspmx.l.google.com"

    monkeypatch.setattr(ef, "get_mx_host", google_mx)
    monkeypatch.setattr(ef, "_hunter_api_key", lambda: "")
    result = await find_email("Jane", "Doe", "example.com", env=Env(), state=state)
    assert result.status == "guess"
    assert await state.email_verifications([result.email]) == {}


# ── The export carries all of it ──


@pytest.mark.asyncio
async def test_export_carries_address_socials_and_verification(state):
    from sellbird.models.company import Company

    cid = await state.add_company(Company(
        name="Example Staffing", domain="example.com", phone="+15550100123",
        location="Springfield, Illinois", address="200 Sample Ave", postal_code="62701"))
    await state.add_observations([
        {"signal_code": "SOCIAL_PROFILE", "company_id": cid, "collector": "profile",
         "value_text": "facebook", "evidence_url": "https://www.facebook.com/examplestaffing"},
        {"signal_code": "SOCIAL_PROFILE", "company_id": cid, "collector": "profile",
         "value_text": "tiktok", "evidence_url": "https://www.tiktok.com/@examplestaffing"},
    ])
    await state.add_prospect(Prospect(
        first_name="Jane", last_name="Doe", email="jane@example.com",
        email_status="verified", email_verified=True, company="Example Staffing",
        company_id=cid))
    await state.record_email_verification("jane@example.com", "verified", "reoon", "safe")

    (row,) = await collect_prospects(state)
    assert set(row) == set(CSV_COLUMNS)
    assert CSV_COLUMNS[:15] == [
        "email", "first_name", "last_name", "company_name", "title",
        "website", "linkedin_url", "industry", "personalization",
        "email_status", "score", "seniority", "source", "status", "created_at"]
    assert row["company_address"] == "200 Sample Ave"
    assert row["company_postal_code"] == "62701"
    assert row["company_phone"] == "+15550100123"
    assert row["company_location"] == "Springfield, Illinois"
    assert row["facebook_url"] == "https://www.facebook.com/examplestaffing"
    assert row["instagram_url"] == ""
    assert row["other_social_urls"] == "https://www.tiktok.com/@examplestaffing"
    assert (row["email_verifier"], row["email_verifier_result"]) == ("reoon", "safe")
    assert row["email_verified_at"]
    assert row["company_id"] == cid and row["prospect_id"]
    assert row["company_discovered_at"]
