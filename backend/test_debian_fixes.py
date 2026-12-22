"""Regressions: emails without a CV, broken PDFs, duplicate Keejob rows, a scan
countdown that restarted with the app, wizard targets, application statuses."""
import datetime
import json

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import ai_generator
import config
import database
import email_sender
import pdf_builder
import scheduler
import user_settings
from database import Application, Base, Job
from routes import applications, profile_routes
from routes.jobs import ApplyRequest, apply_to_job
from sources import keejob

NOW = datetime.datetime.now(datetime.UTC)
HOUR = datetime.timedelta(hours=1)


@pytest.fixture
def factory(monkeypatch, tmp_path):
    """In-memory DB, and a data/profile folder that isn't the real one."""
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setattr(user_settings, "SETTINGS_PATH", tmp_path / "data" / "settings.json")
    (tmp_path / "data").mkdir()
    (tmp_path / "profile").mkdir()
    return sessionmaker(bind=engine)


# ── Applying ──────────────────────────────────────────────────────────────────

@pytest.fixture
def draft(factory, monkeypatch):
    """A draft generated on Windows, its PDFs since moved here with the data folder."""
    db = factory()
    db.add(Job(id=7, url="u", title="Dev", company="Acme", status="new"))
    db.add(Application(job_id=7, cv_path=r"D:\jobhunter\data\generated\CV_job_7.pdf",
                       cover_letter_path=r"D:\jobhunter\data\generated\CL_job_7.pdf",
                       email_subject="s", email_body="b"))
    db.commit()
    for name in ("CV_job_7.pdf", "CL_job_7.pdf"):
        (config.settings.generated_dir / name).write_bytes(b"%PDF")
    config.settings.profile_path.write_text('{"name": "A"}')
    sent = []
    monkeypatch.setattr(email_sender, "_send", lambda msg, to: sent.append(msg))
    return db, sent


def test_apply_attaches_pdfs_generated_on_another_machine(draft):
    db, sent = draft
    apply_to_job(7, ApplyRequest(to_email="hr@acme.test"), db)
    assert [p.get_filename() for p in sent[0].get_payload()[1:]] == ["CV_A.pdf", "Cover_Letter_A.pdf"]
    with pytest.raises(HTTPException, match="already emailed"):
        apply_to_job(7, ApplyRequest(to_email="hr@acme.test"), db)
    assert len(sent) == 1


def test_apply_refuses_without_the_pdf(draft):
    db, sent = draft
    (config.settings.generated_dir / "CV_job_7.pdf").unlink()
    with pytest.raises(HTTPException) as exc:
        apply_to_job(7, ApplyRequest(to_email="hr@acme.test"), db)
    assert exc.value.status_code == 409 and not sent
    assert not db.query(Application).one().email_sent


# ── Tracking ──────────────────────────────────────────────────────────────────

def test_response_status_and_delete_keep_the_job_consistent(factory):
    db = factory()
    db.add(Job(id=1, url="u", status="applied", is_applied=True))
    db.add(Application(id=1, job_id=1))
    db.commit()
    for response, expected in (("interview", "interview"), ("pending", "applied")):
        applications.update_response_status(1, applications.StatusUpdate(response_status=response), db)
        assert db.get(Job, 1).status == expected
    applications.delete_application(1, db)
    assert (db.get(Job, 1).status, db.get(Job, 1).is_applied) == ("new", False)


# ── PDFs ──────────────────────────────────────────────────────────────────────

def test_pdfs_take_any_text_and_a_minimal_profile(tmp_path, monkeypatch):
    seen, real = [], pdf_builder.Paragraph
    monkeypatch.setattr(pdf_builder, "Paragraph", lambda t, s: (p := real(t, s), seen.append(p.getPlainText()))[0])
    nasty = "a <b>bold claim, List<String>, R&D"
    profile = {"name": "Łukasz", "education": [{}], "projects": [{"description": nasty}],
               "experience": [{"bullets": [nasty]}]}
    pdf_builder.build_cv_pdf(profile, {"summary": nasty, "tailored_projects": ["gone"]}, tmp_path / "cv.pdf")
    pdf_builder.build_cover_letter_pdf(profile, {"title": nasty}, nasty, tmp_path / "cl.pdf")
    assert sum(nasty in t for t in seen) == 5
    face = pdf_builder.pdfmetrics.getFont(pdf_builder.FONT).face
    assert all(ord(c) in face.charToGlyph for c in "ŁódźéçœğЖ•—≥")


@pytest.mark.anyio
async def test_email_leaves_out_missing_contact_fields():
    _, body = await ai_generator.generate_email({"name": "A", "email": "a@b.c"}, {}, "")
    assert body.rstrip().endswith("Best regards,\nA\na@b.c")


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_cv_name_does_not_overlap_the_line_below():
    name = pdf_builder._styles()["name"]
    assert name.leading > name.fontSize


def test_static_files_are_revalidated(tmp_path):
    from fastapi.testclient import TestClient
    from main import FreshStaticFiles
    (tmp_path / "index.html").write_text("old")
    client = TestClient(FreshStaticFiles(directory=tmp_path, html=True))
    first = client.get("/")
    again = client.get("/", headers={"If-None-Match": first.headers["etag"]})
    assert (first.status_code, again.status_code) == (200, 304)
    assert first.headers["cache-control"] == again.headers["cache-control"] == "no-cache"


# ── Keejob duplicates ─────────────────────────────────────────────────────────

def test_keejob_duplicates_merge_into_the_tracked_row(factory):
    db, base = factory(), "https://www.keejob.com/offres-emploi/"
    db.add_all([
        Job(id=1, source="keejob", url=base + "1/a/", status="new", feedback=1, created_at=NOW - 9 * HOUR, last_seen=NOW - 9 * HOUR),
        Job(id=2, source="keejob", url=base + "1/a/?source=search", status="applied", is_applied=True, ai_score=80, last_seen=NOW),
        Job(id=3, source="keejob", url=base + "2/b/?source=search"),              # no twin: just cleaned
        Job(id=4, source="keejob", url=base + "3/c/"), Job(id=5, source="keejob", url=base + "3/c/?source=search"),
        Job(id=6, source="linkedin", url="https://l/1?id=1"),                     # its query matters
        Application(job_id=2), Application(job_id=4), Application(job_id=5),
    ])
    db.commit()
    for _ in range(2):  # runs on every start
        database.create_tables()
    db = factory()
    assert {j.id: j.url for j in db.query(Job)} == {
        2: base + "1/a/", 3: base + "2/b/", 4: base + "3/c/", 5: base + "3/c/?source=search", 6: "https://l/1?id=1"}
    kept = db.get(Job, 2)
    assert (kept.is_applied, kept.feedback, kept.ai_score) == (True, 1, 80)
    assert kept.created_at < kept.last_seen
    assert db.query(Application).count() == 3


@pytest.mark.anyio
async def test_keejob_links_drop_the_query(monkeypatch):
    import httpx
    html = '<article><h2><a href="/offres-emploi/1/a/?source=search">Dev</a></h2></article>'

    async def get(self, url, **kw):
        return httpx.Response(200, text=html, request=httpx.Request("GET", url))
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    assert [j["url"] for j in await keejob.scrape_keejob("web")] == ["https://www.keejob.com/offres-emploi/1/a/"]


# ── Scan schedule ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("last_scan_h, due_in_h", [(None, 48), (40, 8), (500, 5 / 60)])
def test_next_scan_counts_from_the_last_one(factory, monkeypatch, last_scan_h, due_in_h):
    monkeypatch.setattr(scheduler, "SessionLocal", factory)
    if last_scan_h:
        db = factory()
        db.add(Job(url="u", last_seen=NOW - last_scan_h * HOUR))
        db.commit()
    fresh = scheduler.BackgroundScheduler(timezone="UTC")
    monkeypatch.setattr(scheduler, "scheduler", fresh)
    monkeypatch.setattr(scheduler, "load_user_settings", lambda: {"scan_interval_hours": 48})
    scheduler.start_scheduler(None)
    try:
        for _ in range(2):  # saving Settings must not restart the countdown either
            due = fresh.get_job("job_scan").next_run_time - datetime.datetime.now(datetime.UTC)
            assert abs(due / HOUR - due_in_h) < 0.02
            scheduler.reschedule_scan(48)
    finally:
        fresh.shutdown(wait=False)


# ── First setup ───────────────────────────────────────────────────────────────

def test_only_the_first_profile_save_sets_the_scan_targets(factory):
    profile_routes.update_profile({"name": "A", "target_roles": ["Nurse"], "target_locations": []})
    cfg = user_settings.load()
    assert cfg["search_terms"] == ["Nurse"]
    assert cfg["locations"] == user_settings.DEFAULT_LOCATIONS  # left empty in the wizard
    profile_routes.update_profile({"name": "A", "target_roles": ["Chef"]})
    assert user_settings.load()["search_terms"] == ["Nurse"]
    assert json.loads(config.settings.profile_path.read_text())["target_roles"] == ["Chef"]
