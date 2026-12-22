import asyncio
import json
import httpx
import openai
from types import SimpleNamespace
from time import time
from pathlib import Path

import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.ai.answer_generator import generate_answer
from backend.ai.errors import AIServiceError, describe_provider_error
from backend.ai.client import GROQ_BASE_URL
from backend.ai.job_analyzer import _groq_json, analyze_job
from backend.ai.job_matcher import match_job
from backend.applications.tracker import list_applications, refresh_application_matches
from backend.config import ROOT_DIR, _localhost_host, settings
from backend.database import Base, get_db
from backend.main import _normalize_url, app
from backend.models import Application, Profile
from backend.profile.profile_manager import save_resume


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def test_init_db_migrates_match_fields_for_existing_sqlite_databases(monkeypatch, tmp_path):
    from backend import database

    engine = create_engine(f"sqlite:///{tmp_path / 'legacy-schema.db'}")
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE applications (id VARCHAR(36) PRIMARY KEY)")
        connection.exec_driver_sql("CREATE TABLE profile (id INTEGER PRIMARY KEY)")
    monkeypatch.setattr(database, "engine", engine)

    database.init_db()

    inspector = inspect(engine)
    application_columns = {column["name"] for column in inspector.get_columns("applications")}
    profile_columns = {column["name"] for column in inspector.get_columns("profile")}
    assert {
        "mandatory_skills", "preferred_skills", "matched_preferred_skills",
        "missing_preferred_skills", "partial_skill_matches", "partial_preferred_matches",
        "match_category", "match_explanation", "score_breakdown",
    }.issubset(application_columns)
    assert "experience_years" in profile_columns
    assert {"education_entries", "work_experience"}.issubset(profile_columns)
    engine.dispose()


def test_profile_update_api_merges_fields_and_preserves_data_after_validation_errors(monkeypatch, tmp_path):
    from backend import main

    engine = create_engine(
        f"sqlite:///{tmp_path / 'profile-patch.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    test_session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override_db():
        with test_session() as session:
            yield session

    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(main, "SessionLocal", test_session)
    app.dependency_overrides.clear()
    app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(app) as client:
            initial = client.put(
                "/api/profile",
                json={
                    "full_name": "Synthetic Candidate",
                    "email": "candidate@example.test",
                    "skills": ["Python"],
                    "internships": [{"role": "Engineer"}],
                    "projects": [{"name": "Synthetic Tracker"}],
                },
            )
            assert initial.status_code == 200
            assert initial.json()["internships"] == [{"role": "Engineer"}]

            edited = client.put(
                "/api/profile",
                json={
                    "full_name": "Updated Candidate",
                    "email": None,
                    "skills": [],
                    "projects": [],
                },
            )
            assert edited.status_code == 200
            assert edited.json()["full_name"] == "Updated Candidate"
            assert edited.json()["email"] == "candidate@example.test"
            assert edited.json()["skills"] == ["Python"]
            assert edited.json()["projects"] == [{"name": "Synthetic Tracker"}]

            partial_entry = client.put(
                "/api/profile",
                json={"internships": [{"role": "Updated role"}]},
            )
            assert partial_entry.status_code == 200
            assert partial_entry.json()["internships"] == [{"role": "Updated role"}]
            assert partial_entry.json()["projects"] == [{"name": "Synthetic Tracker"}]

            explicitly_cleared = client.put("/api/profile", json={"clear_fields": ["projects"]})
            assert explicitly_cleared.status_code == 200
            assert explicitly_cleared.json()["projects"] == []
            assert explicitly_cleared.json()["internships"] == [{"role": "Updated role"}]

            malformed = client.put(
                "/api/profile",
                content='{"internships":[{"role":',
                headers={"Content-Type": "application/json"},
            )
            assert malformed.status_code == 422
            wrong_shape = client.put("/api/profile", json={"internships": {"role": "Not a list"}})
            assert wrong_shape.status_code == 422

            reloaded = client.get("/api/profile")
            assert reloaded.status_code == 200
            saved = reloaded.json()
            assert saved["full_name"] == "Updated Candidate"
            assert saved["email"] == "candidate@example.test"
            assert saved["skills"] == ["Python"]
            assert saved["internships"] == [{"role": "Updated role"}]
            assert saved["projects"] == []
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_profile_update_rolls_back_a_failed_database_commit(db_session):
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    from backend.profile.profile_manager import update_profile
    from backend.schemas import ProfileUpdate

    db_session.add(Profile(id=1, full_name="Before", email="before@example.test"))
    db_session.commit()
    db_session.execute(text(
        "CREATE TRIGGER reject_profile_update BEFORE UPDATE ON profile "
        "BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END"
    ))
    db_session.commit()

    with pytest.raises(IntegrityError, match="synthetic write failure"):
        update_profile(db_session, ProfileUpdate(full_name="After"))

    saved = db_session.get(Profile, 1)
    assert saved.full_name == "Before"
    assert saved.email == "before@example.test"


def test_profile_api_persists_across_backend_process_restarts(tmp_path):
    import socket
    import subprocess
    import sys
    from time import sleep
    from urllib.error import HTTPError, URLError
    from urllib.request import Request, urlopen

    database_path = tmp_path / "backend-restart-profile.db"
    database_url = f"sqlite:///{database_path.as_posix()}"
    runner = (
        "import sys; "
        "from backend.config import settings; "
        "settings.database_url = sys.argv[1]; "
        "import uvicorn; "
        "uvicorn.run('backend.main:app', host='127.0.0.1', port=int(sys.argv[2]), "
        "log_level='critical')"
    )

    def unused_port():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def start_backend():
        port = unused_port()
        process = subprocess.Popen(
            [sys.executable, "-c", runner, database_url, str(port)],
            cwd=ROOT_DIR,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
        base_url = f"http://127.0.0.1:{port}"
        deadline = time() + 10
        while time() < deadline:
            if process.poll() is not None:
                pytest.fail("Isolated backend exited before becoming ready.")
            try:
                request_json(base_url, "GET", "/api/health")
                return process, base_url
            except (URLError, TimeoutError):
                sleep(0.1)
        process.terminate()
        process.wait(timeout=5)
        pytest.fail("Isolated backend did not become ready in time.")

    def stop_backend(process):
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=10)

    def request_json(base_url, method, path, body=None, raw=None):
        if raw is not None:
            data = raw.encode()
        elif body is not None:
            data = json.dumps(body).encode()
        else:
            data = None
        request = Request(
            base_url + path,
            data=data,
            headers={"Content-Type": "application/json"} if data is not None else {},
            method=method,
        )
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, json.loads(response.read())
        except HTTPError as error:
            return error.code, json.loads(error.read())

    process, base_url = start_backend()
    try:
        initial = {
            "full_name": "Synthetic Durable Candidate",
            "email": "durable@example.test",
            "skills": ["Python", "SQLite"],
            "internships": [{"role": "Synthetic Intern"}],
            "projects": [{"name": "Durable Synthetic Project"}],
        }
        status, saved = request_json(base_url, "PUT", "/api/profile", initial)
        assert status == 200
        assert saved["full_name"] == initial["full_name"]
        assert saved["projects"] == initial["projects"]

        status, updated = request_json(
            base_url,
            "PUT",
            "/api/profile",
            {
                "full_name": "Synthetic Updated Candidate",
                "email": None,
                "skills": [],
                "projects": [],
            },
        )
        assert status == 200
        assert updated["full_name"] == "Synthetic Updated Candidate"
        assert updated["email"] == initial["email"]
        assert updated["skills"] == initial["skills"]
        assert updated["projects"] == initial["projects"]

        malformed_status, _ = request_json(
            base_url,
            "PUT",
            "/api/profile",
            raw='{"projects":[',
        )
        wrong_shape_status, _ = request_json(
            base_url,
            "PUT",
            "/api/profile",
            {"projects": {"name": "Not a list"}},
        )
        assert malformed_status == 422
        assert wrong_shape_status == 422
        status, after_invalid = request_json(base_url, "GET", "/api/profile")
        assert status == 200
        assert after_invalid["full_name"] == updated["full_name"]
        assert after_invalid["projects"] == initial["projects"]
    finally:
        stop_backend(process)

    process, base_url = start_backend()
    try:
        status, after_restart = request_json(base_url, "GET", "/api/profile")
        assert status == 200
        assert after_restart["full_name"] == "Synthetic Updated Candidate"
        assert after_restart["email"] == initial["email"]
        assert after_restart["skills"] == initial["skills"]
        assert after_restart["internships"] == initial["internships"]
        assert after_restart["projects"] == initial["projects"]

        status, cleared = request_json(
            base_url,
            "PUT",
            "/api/profile",
            {"clear_fields": ["projects"]},
        )
        assert status == 200
        assert cleared["projects"] == []
        assert cleared["internships"] == initial["internships"]
    finally:
        stop_backend(process)

    process, base_url = start_backend()
    try:
        status, after_clear_restart = request_json(base_url, "GET", "/api/profile")
        assert status == 200
        assert after_clear_restart["projects"] == []
        assert after_clear_restart["internships"] == initial["internships"]
        assert after_clear_restart["email"] == initial["email"]
    finally:
        stop_backend(process)


def test_normalize_url_canonicalizes_host_and_trailing_slash():
    assert _normalize_url(" HTTPS://Example.COM/jobs/42/ ") == "https://example.com/jobs/42"


@pytest.mark.parametrize(
    "url",
    ["file:///etc/passwd", "http://localhost/admin", "http://127.0.0.1:8000/", "http://example.test:bad/"],
)
def test_normalize_url_rejects_non_web_and_private_destinations(url):
    with pytest.raises(ValueError):
        _normalize_url(url)


def test_host_configuration_cannot_bind_to_a_public_interface(monkeypatch):
    monkeypatch.setenv("HOST", "0.0.0.0")
    assert _localhost_host() == "127.0.0.1"
    monkeypatch.setenv("HOST", "::1")
    assert _localhost_host() == "::1"


def test_matcher_only_scores_explicit_required_skills():
    profile = SimpleNamespace(
        full_name="A Person", email=None, phone=None, location=None, education="BSc Computer Science",
        college=None, graduation_year=2024, skills=["Python"], programming_languages=[],
        frameworks=["FastAPI"], databases=[], internships=[], projects=[], certifications=[],
        employment_status=None, notice_period=None, expected_salary=None, resume_text=None,
    )
    result = match_job(
        {"required_skills": ["Python", "SQL"], "experience_requirements": None, "education_requirements": None},
        profile,
    )
    assert result["match_score"] == 50
    assert result["match_category"] == "Partial Match"
    assert result["matching_skills"] == ["Python"]
    assert result["missing_skills"] == ["SQL"]
    assert "50/100" in result["match_explanation"]


def test_matcher_uses_explicit_project_technologies_and_explains_empty_profile():
    profile = Profile(
        id=1,
        skills=["Python"],
        projects=[{"name": "Synthetic app", "description": "A demo", "technologies": ["SQLite"]}],
    )
    result = match_job({"required_skills": ["Python", "SQLite"]}, profile)
    assert result["match_score"] == 100
    assert result["matching_skills"] == ["Python", "SQLite"]

    empty_profile = Profile(
        id=2,
        skills=[],
        projects=[{"name": "Python demo", "description": "Built with Python"}],
    )
    empty_result = match_job({"required_skills": ["Python"]}, empty_profile)
    assert empty_result["match_score"] == 0
    assert empty_result["missing_skills"] == ["Python"]
    assert "No candidate skills were saved" in empty_result["match_explanation"]


def test_five_synthetic_jobs_score_explain_and_rank_consistently(db_session):
    profile = {
        "skills": ["Python", "React", "SQL", "FastAPI", "Docker"],
        "programming_languages": ["Python"],
        "frameworks": ["FastAPI", "React"],
        "databases": ["PostgreSQL"],
        "education": "B.S. Computer Science",
        "college": None,
        "experience_years": 3,
        "resume_text": "Synthetic resume mentions Kubernetes and Go in an unrelated paragraph.",
    }
    jobs = [
        (
            "excellent",
            {"mandatory_skills": ["Python", "SQL"], "preferred_skills": ["Docker"],
             "education_requirements": "Bachelor's degree in Computer Science",
             "experience_requirements": "At least two years of experience"},
        ),
        (
            "good-partial-skill",
            {"mandatory_skills": ["Python", "React Native"], "preferred_skills": ["Docker"],
             "education_requirements": "Bachelor's degree in Computer Science",
             "experience_requirements": "2 years required"},
        ),
        (
            "partial-mismatch",
            {"mandatory_skills": ["Python", "Kubernetes"], "preferred_skills": [],
             "education_requirements": "Master's degree in Computer Science",
             "experience_requirements": "2 years required"},
        ),
        (
            "poor-mismatch",
            {"mandatory_skills": ["Go", "Kubernetes"], "preferred_skills": [],
             "education_requirements": "Master's degree in Computer Science",
             "experience_requirements": "5 years required"},
        ),
        (
            "good-focused",
            {"mandatory_skills": ["Python"], "preferred_skills": ["AWS"],
             "education_requirements": None, "experience_requirements": None},
        ),
    ]

    scores = {}
    for application_id, job in jobs:
        result = match_job(job, profile)
        scores[application_id] = result["match_score"]
        application = Application(
            id=application_id,
            url=f"https://jobs.example.test/{application_id}",
            normalized_url=f"https://jobs.example.test/{application_id}",
            job_description=f"Fictional description for {application_id}.",
            required_skills=job["mandatory_skills"] + job["preferred_skills"],
        )
        for key, value in result.items():
            setattr(application, key, value)
        db_session.add(application)

    db_session.commit()
    ranked = list_applications(db_session)

    assert scores == {
        "excellent": 100,
        "good-partial-skill": 84,
        "partial-mismatch": 50,
        "poor-mismatch": 0,
        "good-focused": 81,
    }
    assert [item.id for item in ranked] == [
        "excellent", "good-partial-skill", "good-focused", "partial-mismatch", "poor-mismatch"
    ]
    assert [match_job(job, profile)["match_category"] for _, job in jobs] == [
        "Excellent Match", "Good Match", "Partial Match", "Poor Match", "Good Match"
    ]

    partial = match_job(jobs[1][1], profile)
    assert partial["partial_skill_matches"] == [
        {"required_skill": "React Native", "candidate_skill": "React"}
    ]
    assert partial["matching_skills"] == ["Python", "React Native"]

    mismatch = match_job(jobs[2][1], profile)
    assert mismatch["missing_skills"] == ["Kubernetes"]
    assert mismatch["education_compatibility"].startswith("Mismatch")
    assert mismatch["experience_compatibility"].startswith("Compatible")

    poor = match_job(jobs[3][1], profile)
    assert poor["missing_skills"] == ["Go", "Kubernetes"]
    assert poor["education_compatibility"].startswith("Mismatch")
    assert poor["experience_compatibility"].startswith("Mismatch")
    assert "Kubernetes" in poor["missing_skills"]


def test_applications_api_exposes_ranked_match_explanations(monkeypatch, tmp_path):
    from backend import main

    engine = create_engine(
        f"sqlite:///{tmp_path / 'ranked-applications.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    test_session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override_db():
        with test_session() as session:
            yield session

    profile = {
        "skills": ["Python"],
        "programming_languages": [],
        "frameworks": [],
        "databases": [],
        "education": None,
        "college": None,
        "experience_years": None,
    }
    with test_session() as session:
        for application_id, skill in (("lower", "Go"), ("higher", "Python")):
            application = Application(
                id=application_id,
                url=f"https://jobs.example.test/{application_id}",
                normalized_url=f"https://jobs.example.test/{application_id}",
                job_description=f"Synthetic {skill} job.",
                required_skills=[skill],
            )
            result = match_job({"required_skills": [skill]}, profile)
            for key, value in result.items():
                setattr(application, key, value)
            session.add(application)
        session.commit()

    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(main, "SessionLocal", test_session)
    app.dependency_overrides.clear()
    app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(app) as client:
            response = client.get("/api/applications")
        assert response.status_code == 200
        applications = response.json()
        assert [item["id"] for item in applications] == ["higher", "lower"]
        assert applications[0]["match_category"] == "Excellent Match"
        assert applications[0]["matching_skills"] == ["Python"]
        assert "65%" in applications[0]["match_explanation"]
        assert applications[0]["score_breakdown"]["scored_weight"] == 65
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_reprocess_existing_duplicate_uses_saved_profile_without_network_or_data_loss(monkeypatch, tmp_path):
    from datetime import datetime

    from backend import main

    engine = create_engine(
        f"sqlite:///{tmp_path / 'reprocess-existing.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    test_session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override_db():
        with test_session() as session:
            yield session

    created_at = datetime(2026, 1, 2)
    processed_at = datetime(2026, 1, 3)
    with test_session() as session:
        session.add(Profile(
            id=1,
            skills=["Python"],
            projects=[{"name": "Synthetic portal", "technologies": ["SQLite"]}],
        ))
        session.add(Application(
            id="saved-synthetic-job",
            url="https://jobs.example.test/saved-job",
            normalized_url="https://jobs.example.test/saved-job",
            status="NOT_MATCHED",
            company="Synthetic Company",
            job_title="Synthetic Analyst",
            job_description="Saved synthetic description remains unchanged.",
            required_skills=["Python", "SQLite"],
            mandatory_skills=["Python", "SQLite"],
            matching_skills=[],
            missing_skills=["Python", "SQLite"],
            match_score=0,
            created_at=created_at,
            processed_at=processed_at,
            answers=[{"question": "Synthetic question", "answer": None}],
            entered_data={"synthetic_field": "preserve"},
        ))
        session.commit()

    def must_not_schedule(_application_id):
        pytest.fail("Local match reprocessing must not schedule browser or network work.")

    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(main, "SessionLocal", test_session)
    monkeypatch.setattr(main, "refresh_application_matches", lambda *_args: None)
    monkeypatch.setattr(main, "schedule_application", must_not_schedule)
    app.dependency_overrides.clear()
    app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(app) as client:
            duplicate = client.post(
                "/api/jobs/bulk",
                json={"urls": ["https://jobs.example.test/saved-job"]},
            )
            assert duplicate.status_code == 200
            assert duplicate.json()["created"] == []
            assert duplicate.json()["duplicates"] == ["https://jobs.example.test/saved-job"]

            response = client.post("/api/applications/saved-synthetic-job/reprocess")
            assert response.status_code == 200
            result = response.json()
            assert result["id"] == "saved-synthetic-job"
            assert result["status"] == "MATCHED"
            assert result["match_score"] == 100
            assert result["matching_skills"] == ["Python", "SQLite"]
            assert result["job_description"] == "Saved synthetic description remains unchanged."
            assert result["created_at"].startswith("2026-01-02")
            assert result["processed_at"].startswith("2026-01-03")
            assert result["answers"] == [{"question": "Synthetic question", "answer": None}]
            assert result["entered_data"] == {"synthetic_field": "preserve"}

            with test_session() as session:
                assert session.query(Application).count() == 1
                saved = session.get(Application, "saved-synthetic-job")
                assert saved.job_description == "Saved synthetic description remains unchanged."
                assert saved.created_at == created_at
                assert saved.processed_at == processed_at
                assert saved.answers == [{"question": "Synthetic question", "answer": None}]

            with test_session() as session:
                saved = session.get(Application, "saved-synthetic-job")
                saved.status = "WAITING_FOR_APPROVAL"
                saved.approved = True
                session.commit()
            blocked = client.post("/api/applications/saved-synthetic-job/reprocess")
            assert blocked.status_code == 409
            with test_session() as session:
                saved = session.get(Application, "saved-synthetic-job")
                assert saved.status == "WAITING_FOR_APPROVAL"
                assert saved.approved is True
                assert saved.job_description == "Saved synthetic description remains unchanged."
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_refreshing_profile_recalculates_stored_match_and_derived_status(db_session):
    profile = {
        "skills": ["Python"],
        "programming_languages": [],
        "frameworks": [],
        "databases": [],
        "education": None,
        "college": None,
        "experience_years": None,
    }
    application = Application(
        id="stored-job",
        url="https://jobs.example.test/stored-job",
        normalized_url="https://jobs.example.test/stored-job",
        job_description="Synthetic saved job description.",
        required_skills=["Python"],
        status="NOT_MATCHED",
        match_score=10,
    )
    db_session.add(application)
    db_session.commit()

    refresh_application_matches(db_session, profile)

    db_session.refresh(application)
    assert application.match_score == 100
    assert application.match_category == "Excellent Match"
    assert application.status == "MATCHED"


def test_answer_generator_requests_user_input_for_missing_facts(monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "")
    facts = {
        "full_name": None, "email": None, "phone": None, "location": None, "education": None,
        "college": None, "graduation_year": None, "skills": [], "programming_languages": [],
        "frameworks": [], "databases": [], "internships": [], "projects": [], "certifications": [],
        "employment_status": None, "notice_period": None, "expected_salary": None, "resume_text": "",
    }
    result = generate_answer("Describe your internship", facts)
    assert result["answer"] is None
    assert result["needs_user_input"] is True
    assert "internship or employment details" in result["missing_information"]


def test_demo_job_analysis_uses_page_text_without_fabricating_requirements(monkeypatch):
    monkeypatch.setattr(settings, "groq_api_key", "")
    result = analyze_job("Backend Engineer | Example", "Backend Engineer\nWe are hiring a backend engineer. Apply now?")
    assert result["job_title"] == "Backend Engineer | Example"
    assert "We are hiring" in result["description"]
    assert result["required_skills"] == []
    assert result["application_questions"] == ["We are hiring a backend engineer. Apply now?"]


def test_mocked_groq_request_uses_configured_key_model_and_endpoint(monkeypatch):
    requests = []
    responses = [
        {"ok": True},
        {
            "company": "Example Labs",
            "job_title": "Python Engineer",
            "description": "Build Python services.",
            "required_skills": ["Python", "FastAPI"],
            "mandatory_skills": ["Python"],
            "preferred_skills": ["FastAPI"],
            "experience_requirements": "Two years",
            "education_requirements": None,
            "location": "Remote",
            "application_questions": ["Describe a project?"],
        },
    ]

    class FakeCompletions:
        def create(self, **kwargs):
            requests.append(kwargs)
            content = json.dumps(responses.pop(0))
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    class FakeOpenAI:
        def __init__(self, *, api_key, base_url):
            assert api_key == "test-key-not-a-real-secret"
            assert base_url == GROQ_BASE_URL
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    monkeypatch.setattr(settings, "groq_api_key", "test-key-not-a-real-secret")
    monkeypatch.setattr(settings, "groq_model", "mock-supported-model")

    assert _groq_json("Return a JSON object.") == {"ok": True}
    analysis = analyze_job("Python Engineer", "Build Python services.")

    assert analysis["company"] == "Example Labs"
    assert analysis["required_skills"] == ["Python", "FastAPI"]
    assert analysis["mandatory_skills"] == ["Python"]
    assert analysis["preferred_skills"] == ["FastAPI"]
    assert analysis["application_questions"] == ["Describe a project?"]
    assert len(requests) == 2
    assert all(request["model"] == "mock-supported-model" for request in requests)
    assert all(request["response_format"] == {"type": "json_object"} for request in requests)


def test_mocked_answer_generation_uses_profile_facts_and_flags_unknowns(monkeypatch):
    requests = []
    responses = [
        {
            "answer": "I built a budgeting app using Python.",
            "needs_user_input": False,
            "missing_information": [],
            "grounded_in": ["projects"],
        },
        {
            "answer": None,
            "needs_user_input": True,
            "missing_information": ["verified internship details"],
            "grounded_in": [],
        },
        {
            "answer": "I completed an internship.",
            "needs_user_input": False,
            "missing_information": [],
            "grounded_in": ["unverified_internship"],
        },
    ]

    class FakeCompletions:
        def create(self, **kwargs):
            requests.append(kwargs)
            content = json.dumps(responses.pop(0))
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    class FakeOpenAI:
        def __init__(self, *, api_key, base_url):
            assert api_key == "mock-key"
            assert base_url == GROQ_BASE_URL
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    monkeypatch.setattr(settings, "groq_api_key", "mock-key")
    monkeypatch.setattr(settings, "groq_model", "mock-model")
    profile = {
        "full_name": "Casey Example",
        "email": None,
        "phone": None,
        "location": None,
        "education": None,
        "college": None,
        "graduation_year": None,
        "skills": ["Python"],
        "programming_languages": ["Python"],
        "frameworks": [],
        "databases": [],
        "internships": [],
        "projects": [{"name": "Budgeting app", "description": "Built with Python."}],
        "certifications": [],
        "employment_status": None,
        "notice_period": None,
        "expected_salary": None,
        "resume_text": "",
    }

    known = generate_answer("Describe a project you built.", profile)
    unknown = generate_answer("Describe your internship.", profile)
    ungrounded = generate_answer("Describe your internship.", profile)

    assert known["answer"] == "I built a budgeting app using Python."
    assert known["needs_user_input"] is False
    assert known["grounded_in"] == ["projects"]
    assert unknown["answer"] is None
    assert unknown["needs_user_input"] is True
    assert "verified internship details" in unknown["missing_information"]
    assert ungrounded["answer"] is None
    assert ungrounded["needs_user_input"] is True
    assert ungrounded["grounded_in"] == []
    sent_profile = json.loads(requests[0]["messages"][1]["content"].split("Profile facts: ", 1)[1])
    assert sent_profile["projects"] == profile["projects"]
    assert sent_profile["internships"] == []
    system_prompt = requests[0]["messages"][0]["content"].lower()
    assert "do not present a project as job or internship experience" in system_prompt
    assert "do not infer missing facts, proficiency, years, impact, or employment" in system_prompt
    assert "do not add purpose, implementation details, role, outcomes, or impact" in system_prompt


def test_unstructured_resume_text_does_not_create_candidate_skills():
    profile = SimpleNamespace(
        full_name=None, email=None, phone=None, location=None, education=None, college=None,
        graduation_year=None, skills=[], programming_languages=[], frameworks=[], databases=[],
        internships=[], projects=[], certifications=[], employment_status=None, notice_period=None,
        expected_salary=None, resume_text="Hands-on SQL and PostgreSQL development",
    )
    result = match_job(
        {"required_skills": ["SQL", "PostgreSQL"], "experience_requirements": None, "education_requirements": None},
        profile,
    )
    assert result["matching_skills"] == []
    assert result["missing_skills"] == ["SQL", "PostgreSQL"]
    assert result["match_score"] == 0


def test_health_response_does_not_expose_configured_api_key(monkeypatch):
    from backend.main import health

    monkeypatch.setattr(settings, "groq_api_key", "test-secret-must-not-be-returned")
    monkeypatch.setattr(settings, "groq_model", "mock-model")
    response = health()
    assert response == {"status": "ok", "mode": "AI enabled", "model": "mock-model"}
    assert "test-secret-must-not-be-returned" not in json.dumps(response)


def test_frontend_does_not_contain_provider_credentials():
    script = (ROOT_DIR / "frontend" / "script.js").read_text(encoding="utf-8")
    assert "GROQ_API_KEY" not in script
    assert "sk-test-secret" not in script


def test_resume_upload_extracts_text_and_saves_profile(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "resume_dir", tmp_path)
    document = fitz.open()
    page = document.new_page()
    page.insert_text((72, 72), "Python developer with FastAPI experience")
    content = document.tobytes()
    document.close()
    profile, filename = save_resume(db_session, "candidate.pdf", content)
    assert filename == "candidate.pdf"
    assert profile.resume_path
    assert "Python developer" in profile.resume_text


def test_synthetic_pdf_and_docx_extraction_and_local_missing_fields():
    from docx import Document
    from io import BytesIO

    from backend.ai.resume_analyzer import extract_resume_profile
    from backend.profile.profile_manager import extract_resume_document

    text = (
        "Alex Example\nalex@example.test\nPhone: +1 555 010 2233\n"
        "Skills\nPython, FastAPI\nEducation\nB.S. Computer Science\n"
    )
    pdf = fitz.open()
    pdf.new_page().insert_text((72, 72), text)
    pdf_content = pdf.tobytes()
    pdf.close()
    pdf_type, pdf_text = extract_resume_document("synthetic.pdf", pdf_content)
    assert pdf_type == "pdf"
    assert "alex@example.test" in pdf_text

    parsed = extract_resume_profile(pdf_text, use_ai=False)
    assert parsed["fields"]["email"] == "alex@example.test"
    assert parsed["fields"]["phone"] == "+1 555 010 2233"
    assert parsed["fields"]["skills"] == ["Python", "FastAPI"]
    assert parsed["fields"]["full_name"] is None
    assert {"Candidate name", "Education", "Work experience", "Projects", "Certifications"}.issubset(
        parsed["missing_fields"]
    )
    assert parsed["ai_used"] is False

    doc = Document()
    doc.add_paragraph("Synthetic DOCX Candidate")
    doc.add_paragraph("Skills")
    doc.add_paragraph("Python, SQLite")
    table = doc.add_table(rows=1, cols=1)
    table.cell(0, 0).text = "Project: Synthetic Tracker"
    buffer = BytesIO()
    doc.save(buffer)
    docx_type, docx_text = extract_resume_document("synthetic.docx", buffer.getvalue())
    assert docx_type == "docx"
    assert "Synthetic Tracker" in docx_text
    docx_profile = extract_resume_profile(docx_text, use_ai=False)
    assert docx_profile["fields"]["skills"] == ["Python", "SQLite"]


def test_resume_upload_validation_rejects_bad_types_corruption_and_passwords():
    from io import BytesIO

    from backend.profile.profile_manager import MAX_RESUME_BYTES, ResumeFileError, extract_resume_document

    with pytest.raises(ResumeFileError, match="PDF or DOCX"):
        extract_resume_document("resume.rtf", b"not a supported file")
    with pytest.raises(ResumeFileError, match="signature"):
        extract_resume_document("resume.pdf", b"not a PDF")
    with pytest.raises(ResumeFileError, match="15 MB"):
        extract_resume_document("resume.pdf", b"%PDF" + b"x" * MAX_RESUME_BYTES)
    with pytest.raises(ResumeFileError, match="corrupted"):
        extract_resume_document("resume.pdf", b"%PDF corrupted document")
    with pytest.raises(ResumeFileError, match="signature"):
        extract_resume_document("resume.docx", b"not a DOCX")
    with pytest.raises(ResumeFileError, match="Password-protected DOCX"):
        extract_resume_document("locked.docx", bytes.fromhex("D0CF11E0A1B11AE1"))
    with pytest.raises(ResumeFileError, match="corrupted"):
        extract_resume_document("resume.docx", b"PK\x03\x04 corrupted zip data")

    protected = fitz.open()
    protected.new_page().insert_text((72, 72), "Synthetic protected resume")
    encrypted = BytesIO()
    protected.save(
        encrypted,
        encryption=fitz.PDF_ENCRYPT_AES_256,
        owner_pw="synthetic-owner",
        user_pw="synthetic-password",
    )
    protected.close()
    with pytest.raises(ResumeFileError, match="Password-protected"):
        extract_resume_document("protected.pdf", encrypted.getvalue())


def test_groq_resume_extraction_is_grounded_and_reports_missing_fields(monkeypatch):
    from backend.ai.resume_analyzer import extract_resume_profile

    source = (
        "Alex Example alex@example.test B.S. Computer Science Fictional University 2024. "
        "Python FastAPI. Data Engineer at Synthetic Labs from 2021. Built Synthetic ETL."
    )
    response_data = {
        "full_name": "Alex Example",
        "email": "alex@example.test",
        "phone": "+1 555 019 9933",
        "education": "B.S. Computer Science",
        "college": "Fictional University",
        "graduation_year": 2024,
        "education_entries": [{
            "degree": "B.S.",
            "field": "Computer Science",
            "institution": "Fictional University",
            "graduation_year": 2024,
        }],
        "skills": ["Python", "FastAPI", "FabricatedSkill"],
        "programming_languages": ["Python"],
        "frameworks": ["FastAPI"],
        "databases": [],
        "work_experience": [{
            "title": "Data Engineer",
            "company": "Synthetic Labs",
            "start_date": "2021",
            "description": "Fabricated project impact",
        }],
        "projects": [{"name": "Synthetic ETL", "description": "Built Synthetic ETL.", "technologies": ["Python"]}],
        "certifications": ["Not listed certificate"],
    }

    class FakeCompletions:
        def create(self, **kwargs):
            assert kwargs["model"] == "mock-resume-model"
            assert "Alex Example" in kwargs["messages"][1]["content"]
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(response_data)))]
            )

    monkeypatch.setattr("backend.ai.resume_analyzer.create_groq_client", lambda: SimpleNamespace(
        chat=SimpleNamespace(completions=FakeCompletions())
    ))
    monkeypatch.setattr(settings, "groq_model", "mock-resume-model")

    result = extract_resume_profile(source, use_ai=True)
    fields = result["fields"]
    assert fields["full_name"] == "Alex Example"
    assert fields["education"] == "B.S. Computer Science"
    assert fields["skills"] == ["Python", "FastAPI"]
    assert fields["work_experience"] == [{
        "title": "Data Engineer",
        "company": "Synthetic Labs",
        "start_date": "2021",
    }]
    assert fields["projects"] == [{
        "name": "Synthetic ETL",
        "description": "Built Synthetic ETL.",
        "technologies": ["Python"],
    }]
    assert "Phone" in result["missing_fields"]
    assert "Work experience" not in result["missing_fields"]
    assert "Certifications" in result["missing_fields"]
    assert result["ai_used"] is True


def test_resume_ai_opt_in_fails_clearly_without_groq_key(monkeypatch):
    from backend.ai.errors import AIServiceError
    from backend.ai.resume_analyzer import extract_resume_profile

    monkeypatch.setattr(settings, "groq_api_key", "")
    with pytest.raises(AIServiceError, match="GROQ_API_KEY is not configured"):
        extract_resume_profile("Synthetic Candidate", use_ai=True)


def test_resume_save_merges_reviewed_skills_and_replaces_active_file(db_session, tmp_path, monkeypatch):
    from docx import Document
    from io import BytesIO

    from backend.profile.profile_manager import stage_resume_file, save_staged_resume
    from backend.schemas import ProfileUpdate

    monkeypatch.setattr(settings, "resume_dir", tmp_path)
    old_pdf = fitz.open()
    old_pdf.new_page().insert_text((72, 72), "Old synthetic resume")
    old_content = old_pdf.tobytes()
    old_pdf.close()
    old_profile, _ = save_resume(db_session, "old.pdf", old_content)
    old_path = Path(old_profile.resume_path)

    doc = Document()
    doc.add_paragraph("Synthetic candidate resume")
    doc.add_paragraph("Python")
    buffer = BytesIO()
    doc.save(buffer)
    staged_id = stage_resume_file("docx", buffer.getvalue())
    reviewed = ProfileUpdate(
        full_name="Synthetic Candidate",
        skills=["Python"],
        work_experience=[{"title": "Engineer", "company": "Fictional Labs"}],
    )

    profile = save_staged_resume(db_session, staged_id, reviewed)

    assert profile.full_name == "Synthetic Candidate"
    assert profile.skills == ["Python"]
    assert profile.work_experience == [{"title": "Engineer", "company": "Fictional Labs"}]
    assert "Synthetic candidate resume" in profile.resume_text
    assert Path(profile.resume_path).suffix == ".docx"
    assert Path(profile.resume_path).is_file()
    assert not old_path.exists()


def test_resume_review_api_saves_edited_fields_and_refreshes_job_match(monkeypatch, tmp_path, caplog):
    from backend import main
    from backend.profile.profile_manager import MAX_RESUME_BYTES

    engine = create_engine(
        f"sqlite:///{tmp_path / 'resume-review.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    test_session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override_db():
        with test_session() as session:
            yield session

    with test_session() as session:
        session.add(Application(
            id="synthetic-resume-job",
            url="https://jobs.example.test/resume-job",
            normalized_url="https://jobs.example.test/resume-job",
            job_description="Fictional Python role.",
            required_skills=["Python"],
            status="NOT_MATCHED",
            match_score=0,
        ))
        session.commit()

    pdf = fitz.open()
    pdf.new_page().insert_text(
        (72, 72),
        "Synthetic Candidate\nsynthetic@example.test\nPhone: +1 555 010 2200\nSkills\nPython, FastAPI",
    )
    content = pdf.tobytes()
    pdf.close()

    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(main, "SessionLocal", test_session)
    monkeypatch.setattr(settings, "resume_dir", tmp_path / "resumes")
    app.dependency_overrides.clear()
    app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(app) as client:
            unsupported_response = client.post(
                "/api/profile/resume/parse",
                files={"file": ("synthetic.txt", b"synthetic text", "text/plain")},
            )
            assert unsupported_response.status_code == 400
            oversized_response = client.post(
                "/api/profile/resume/parse",
                files={"file": ("oversized.pdf", b"%PDF" + b"x" * MAX_RESUME_BYTES, "application/pdf")},
            )
            assert oversized_response.status_code == 413
            parsed_response = client.post(
                "/api/profile/resume/parse",
                data={"use_ai": "false"},
                files={"file": ("synthetic.pdf", content, "application/pdf")},
            )
            assert parsed_response.status_code == 200
            parsed = parsed_response.json()
            assert parsed["fields"]["email"] == "synthetic@example.test"
            assert parsed["fields"]["skills"] == ["Python", "FastAPI"]
            assert parsed["missing_fields"]

            with test_session() as session:
                assert session.get(Profile, 1) is None

            fields = parsed["fields"]
            fields["full_name"] = "Synthetic Candidate"
            saved_response = client.post(
                "/api/profile/resume/save",
                json={"staged_id": parsed["staged_id"], "profile": fields},
            )
            assert saved_response.status_code == 200
            saved = saved_response.json()
            assert saved["full_name"] == "Synthetic Candidate"
            assert saved["skills"] == ["Python", "FastAPI"]
            assert "Synthetic Candidate" in saved["resume_text"]
            assert saved["resume_filename"].endswith(".pdf")
            jobs = client.get("/api/applications").json()
            assert jobs[0]["match_score"] == 100
            assert jobs[0]["status"] == "MATCHED"
            assert not (settings.resume_dir / ".staged" / f"{parsed['staged_id']}.pdf").exists()
            assert "Synthetic Candidate" not in caplog.text
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_task_queue_keeps_independent_tasks_running():
    async def run_queue():
        from backend.applications.task_queue import TaskQueue

        queue = TaskQueue()
        completed = []
        active = 0
        max_active = 0

        async def processor(task_id):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.01)
            if task_id == "bad":
                active -= 1
                raise RuntimeError("expected isolated task error")
            completed.append(task_id)
            active -= 1

        task_ids = ["bad", "one", "two", "three", "four"]
        for task_id in task_ids:
            queue.schedule(task_id, processor)
        await queue.wait()
        return completed, max_active

    completed, max_active = asyncio.run(run_queue())
    assert completed == ["one", "two", "three", "four"]
    assert max_active <= settings.max_concurrency


def test_invalid_groq_key_gets_actionable_safe_message(monkeypatch):
    response = httpx.Response(
        401,
        request=httpx.Request("POST", f"{GROQ_BASE_URL}/chat/completions"),
    )
    auth_error = openai.AuthenticationError(
        "invalid key sk-test-secret-must-not-leak",
        response=response,
        body={"error": "unauthorized"},
    )

    class FakeCompletions:
        def create(self, **_kwargs):
            raise auth_error

    class FakeOpenAI:
        def __init__(self, *, api_key, base_url):
            assert api_key == "sk-test-secret-must-not-leak"
            assert base_url == GROQ_BASE_URL
            self.chat = SimpleNamespace(completions=FakeCompletions())

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    monkeypatch.setattr(settings, "groq_api_key", "sk-test-secret-must-not-leak")
    with pytest.raises(AIServiceError) as caught:
        analyze_job("Test", "job text")
    assert "GROQ_API_KEY" in str(caught.value)
    assert "sk-test-secret-must-not-leak" not in str(caught.value)
    answer_result = generate_answer("Why this role?", {"full_name": "Morgan"})
    assert answer_result["needs_user_input"] is True
    assert "GROQ_API_KEY" in answer_result["missing_information"][0]


def test_groq_rate_limit_is_retryable_and_does_not_expose_secret():
    response = httpx.Response(
        429,
        request=httpx.Request("POST", f"{GROQ_BASE_URL}/chat/completions"),
    )
    provider_error = openai.RateLimitError(
        "rate limited with gsk-test-secret-must-not-leak",
        response=response,
        body={"error": "rate_limit_exceeded"},
    )

    translated = describe_provider_error(provider_error)

    assert translated.retryable is True
    assert "Groq rate limit or quota" in str(translated)
    assert "gsk-test-secret-must-not-leak" not in str(translated)


def test_process_application_retries_temporary_failures_and_saves_result(monkeypatch, tmp_path):
    from backend.applications import bulk_processor

    engine = create_engine(
        f"sqlite:///{tmp_path / 'retry.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    test_session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with test_session() as session:
        session.add(Application(
            id="retry-task",
            url="https://example.test/jobs/retry",
            normalized_url="https://example.test/jobs/retry",
            status="PENDING",
        ))
        session.add(Profile(id=1, skills=["Python"]))
        session.commit()

    attempts = 0

    async def read_job_page(_url):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient browser error")
        return "Test Engineer", "Test description"

    monkeypatch.setattr(bulk_processor, "SessionLocal", test_session)
    monkeypatch.setattr(bulk_processor.browser_agent, "read_job_page", read_job_page)
    monkeypatch.setattr(bulk_processor, "analyze_job", lambda *_args: {
        "company": "Test Company",
        "job_title": "Test Engineer",
        "description": "Test description",
        "required_skills": ["Python"],
        "experience_requirements": None,
        "education_requirements": "Bachelor's degree",
        "location": "Remote",
        "application_questions": [],
    })
    monkeypatch.setattr(settings, "max_retries", 2)

    asyncio.run(bulk_processor.process_application("retry-task"))

    with test_session() as session:
        application = session.get(Application, "retry-task")
        assert application.status == "MATCHED"
        assert application.retries == 1
        assert application.company == "Test Company"
        assert application.job_title == "Test Engineer"
        assert application.job_description == "Test description"
        assert application.required_skills == ["Python"]
        assert application.experience_requirements is None
        assert application.education_requirements == "Bachelor's degree"
        assert application.job_location == "Remote"
        assert application.match_score == 100
    assert attempts == 2
    engine.dispose()


def test_bulk_endpoint_queues_one_valid_url_and_reports_duplicate_and_invalid(monkeypatch, tmp_path):
    from backend import main

    engine = create_engine(
        f"sqlite:///{tmp_path / 'single-bulk.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    test_session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override_db():
        with test_session() as session:
            yield session

    scheduled = []
    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(main, "SessionLocal", test_session)
    monkeypatch.setattr(main, "schedule_application", scheduled.append)
    app.dependency_overrides.clear()
    app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/jobs/bulk",
                json={"urls": [
                    "https://jobs.example.test/listing/42",
                    "HTTPS://JOBS.EXAMPLE.TEST/listing/42/",
                    "not-a-job-url",
                ]},
            )
        assert response.status_code == 200
        result = response.json()
        assert len(result["created"]) == 1
        assert len(result["duplicates"]) == 1
        assert len(result["invalid"]) == 1
        assert scheduled == result["created"]
        with test_session() as session:
            task = session.get(Application, result["created"][0])
            assert task.url == "https://jobs.example.test/listing/42"
            assert task.status == "PENDING"
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_inaccessible_job_page_retries_then_needs_manual_action(monkeypatch, tmp_path):
    from backend.applications import bulk_processor
    from backend.browser.browser_agent import BrowserNavigationError

    engine = create_engine(
        f"sqlite:///{tmp_path / 'inaccessible.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    test_session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with test_session() as session:
        session.add(Application(
            id="inaccessible-task",
            url="https://missing.example.test/jobs/1",
            normalized_url="https://missing.example.test/jobs/1",
        ))
        session.commit()

    attempts = 0

    async def read_job_page(_url):
        nonlocal attempts
        attempts += 1
        raise BrowserNavigationError("The job host could not be resolved.", retryable=True)

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(bulk_processor, "SessionLocal", test_session)
    monkeypatch.setattr(bulk_processor.browser_agent, "read_job_page", read_job_page)
    monkeypatch.setattr(bulk_processor.asyncio, "sleep", no_wait)
    monkeypatch.setattr(settings, "max_retries", 1)

    asyncio.run(bulk_processor.process_application("inaccessible-task"))

    with test_session() as session:
        task = session.get(Application, "inaccessible-task")
        assert task.status == "NEEDS_MANUAL_ACTION"
        assert task.error_details == "The job host could not be resolved."
        assert task.retries == 1
    assert attempts == 2
    engine.dispose()


def test_login_gated_job_page_is_not_sent_for_analysis(monkeypatch):
    from backend.browser.browser_agent import BrowserAgent, BrowserNavigationError

    class FakeLocator:
        async def inner_text(self, **_kwargs):
            return "Sign in to view this job. Enter your email and password to continue."

    class FakePage:
        url = "https://careers.example.test/jobs/42"
        closed = False

        async def title(self):
            return "Sign in"

        def locator(self, _selector):
            return FakeLocator()

        async def close(self):
            self.closed = True

    class FakeContext:
        def __init__(self):
            self.page = FakePage()

        async def new_page(self):
            return self.page

    agent = BrowserAgent()
    context = FakeContext()

    async def ensure_context():
        return context

    async def goto(_page, _url):
        return None

    monkeypatch.setattr(agent, "_ensure_context", ensure_context)
    monkeypatch.setattr(agent, "_goto", goto)

    with pytest.raises(BrowserNavigationError, match="requires sign-in") as caught:
        asyncio.run(agent.read_job_page("https://careers.example.test/jobs/42"))
    assert caught.value.retryable is False
    assert context.page.closed is True


def test_reads_title_and_text_from_synthetic_job_page(monkeypatch):
    from backend.browser.browser_agent import BrowserAgent

    synthetic_text = (
        "Cedar Demo Systems is hiring a Cloud Support Engineer in Sample City. "
        "Required skills include Linux, Python, and AWS."
    )

    class FakeLocator:
        async def inner_text(self, **_kwargs):
            return synthetic_text

    class FakePage:
        url = "https://careers.example.test/jobs/42"
        closed = False

        async def title(self):
            return "Cloud Support Engineer - Cedar Demo Systems"

        def locator(self, _selector):
            return FakeLocator()

        async def close(self):
            self.closed = True

    class FakeContext:
        def __init__(self):
            self.page = FakePage()

        async def new_page(self):
            return self.page

    agent = BrowserAgent()
    context = FakeContext()

    async def ensure_context():
        return context

    async def goto(_page, _url):
        return None

    monkeypatch.setattr(agent, "_ensure_context", ensure_context)
    monkeypatch.setattr(agent, "_goto", goto)

    title, text = asyncio.run(agent.read_job_page("https://careers.example.test/jobs/42"))
    assert title == "Cloud Support Engineer - Cedar Demo Systems"
    assert text == synthetic_text
    assert context.page.closed is True


def test_startup_recovers_tasks_and_invalidates_volatile_approval(monkeypatch, tmp_path):
    from backend import main
    from fastapi import FastAPI

    engine = create_engine(
        f"sqlite:///{tmp_path / 'restart.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    test_session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    statuses = ["PENDING", "ANALYZING", "FILLING_FORM", "WAITING_FOR_APPROVAL", "SUBMITTED"]
    with test_session() as session:
        for index, status in enumerate(statuses):
            session.add(Application(
                id=f"restart-{index}",
                url=f"https://example.test/jobs/{index}",
                normalized_url=f"https://example.test/jobs/{index}",
                status=status,
                approved=status == "WAITING_FOR_APPROVAL",
            ))
        session.commit()

    scheduled = []
    monkeypatch.setattr(main, "SessionLocal", test_session)
    monkeypatch.setattr(main, "init_db", lambda: None)
    monkeypatch.setattr(main, "schedule_application", scheduled.append)

    async def noop():
        return None

    monkeypatch.setattr(main.task_queue, "close", noop)
    monkeypatch.setattr(main.browser_agent, "close", noop)

    async def restart():
        async with main.lifespan(FastAPI()):
            with test_session() as session:
                rows = {item.id: item for item in session.query(Application).all()}
                assert rows["restart-0"].status == "PENDING"
                assert rows["restart-1"].status == "PENDING"
                assert rows["restart-2"].status == "NEEDS_MANUAL_ACTION"
                assert rows["restart-3"].status == "NEEDS_MANUAL_ACTION"
                assert rows["restart-3"].approved is False
                assert rows["restart-4"].status == "SUBMITTED"

    asyncio.run(restart())
    assert set(scheduled) == {"restart-0", "restart-1"}
    engine.dispose()

def test_playwright_fills_supported_test_form_only(monkeypatch, tmp_path):
    async def exercise_form():
        from playwright.async_api import async_playwright

        from backend.browser.browser_agent import BrowserAgent
        from backend.browser.form_detector import detect_form_fields
        from backend.browser.form_filler import find_unfilled_fields, fill_supported_fields
        from backend.browser.resume_uploader import upload_resume

        profile = SimpleNamespace(full_name="Morgan Example", email="morgan@example.test", phone=None, location=None, notice_period=None, expected_salary=None)
        pdf = fitz.open()
        pdf.new_page().insert_text((72, 72), "Local test resume")
        resume_path = tmp_path / "test-resume.pdf"
        pdf.save(resume_path)
        pdf.close()
        agent = BrowserAgent()
        monkeypatch.setattr(settings, "headless", True)
        monkeypatch.setattr(settings, "browser_profile_dir", tmp_path / "browser-profile")
        monkeypatch.setattr(settings, "screenshots_dir", tmp_path / "screenshots")
        try:
            context = await agent._ensure_context()
            page = await context.new_page()
            await page.set_content(
                '<form><label>Full name<input name="full_name"></label>'
                '<label>Email address<input name="email"></label>'
                '<label>Portfolio<input name="portfolio" required></label>'
                '<label>Work authorization<input type="checkbox" name="authorization" required></label>'
                '<label>Resume<input type="file" name="resume"></label>'
                '<button type="submit">Submit application</button></form>'
            )
            fields = await detect_form_fields(page)
            filled = await fill_supported_fields(page, fields, profile)
            uploaded = await upload_resume(page, str(resume_path))
            unsupported = find_unfilled_fields(fields, filled, bool(uploaded))
            screenshot_path = tmp_path / "screenshots" / "local-form.png"
            screenshot_path.parent.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=str(screenshot_path), full_page=True)
            values = await page.locator('input:not([type="checkbox"]):not([type="file"])').evaluate_all("els => els.map(el => el.value)")
            assert filled == {"Full name": "Morgan Example", "Email address": "morgan@example.test"}
            assert values[:2] == ["Morgan Example", "morgan@example.test"]
            assert await page.locator('input[type="checkbox"]').is_checked() is False
            assert uploaded == "test-resume.pdf"
            assert await page.locator('input[type="file"]').evaluate("el => el.files[0].name") == "test-resume.pdf"
            assert {field["label"] for field in unsupported} == {"Portfolio", "Work authorization"}
            assert "Sensitive or security-related" in next(field["reason"] for field in unsupported if field["label"] == "Work authorization")
            assert screenshot_path.is_file()
            assert not await page.locator("form").evaluate("el => el.dataset.submitted === 'true'")
            await context.add_cookies([{
                "name": "audit_session",
                "value": "local-only",
                "domain": "example.test",
                "path": "/",
                "httpOnly": True,
                "secure": True,
                "expires": time() + 3600,
            }])
        finally:
            await agent.close()
        resumed_agent = BrowserAgent()
        try:
            resumed_context = await resumed_agent._ensure_context()
            cookies = await resumed_context.cookies("https://example.test")
            assert any(cookie["name"] == "audit_session" for cookie in cookies)
        finally:
            await resumed_agent.close()

    asyncio.run(exercise_form())


def test_profile_resume_bulk_duplicates_and_explicit_submit_flow(monkeypatch, tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'api-test.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    test_session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def override_db():
        with test_session() as session:
            yield session

    monkeypatch.setattr("backend.main.init_db", lambda: None)
    monkeypatch.setattr("backend.main.SessionLocal", test_session)
    scheduled = []
    monkeypatch.setattr(
        "backend.main.schedule_application",
        lambda application_id: scheduled.append((application_id, asyncio.get_running_loop().is_running())),
    )
    monkeypatch.setattr(settings, "resume_dir", tmp_path)
    app.dependency_overrides.clear()
    app.dependency_overrides.update({get_db: override_db})
    submitted = []

    async def apply_answers(_application_id, _answers):
        return {}

    async def submit(application_id):
        submitted.append(application_id)

    monkeypatch.setattr("backend.main.browser_agent.apply_reviewed_answers", apply_answers)
    monkeypatch.setattr("backend.main.browser_agent.submit_application", submit)
    try:
        with TestClient(app) as client:
            profile_response = client.put("/api/profile", json={"full_name": "Morgan Example", "email": "morgan@example.test"})
            assert profile_response.status_code == 200
            assert profile_response.json()["full_name"] == "Morgan Example"
            updated_profile = client.put("/api/profile", json={"full_name": "Morgan Example Updated"})
            assert updated_profile.status_code == 200
            assert client.get("/api/profile").json()["full_name"] == "Morgan Example Updated"
            reusable_response = client.put(
                "/api/answers/reusable",
                json={"question": "Why this role?", "answer": "My verified answer."},
            )
            assert reusable_response.status_code == 200
            generated_answer = client.post(
                "/api/answers/generate",
                json={"question": "Why this role?"},
            )
            assert generated_answer.status_code == 200
            assert generated_answer.json()["answer"] == "My verified answer."

            pdf = fitz.open()
            pdf.new_page().insert_text((72, 72), "Python developer")
            resume_content = pdf.tobytes()
            pdf.close()
            resume_draft_response = client.post(
                "/api/profile/resume",
                data={"use_ai": "false"},
                files={"file": ("resume.pdf", resume_content, "application/pdf")},
            )
            assert resume_draft_response.status_code == 200
            resume_draft = resume_draft_response.json()
            assert resume_draft["file_type"] == "pdf"
            assert "Python developer" in resume_draft["text_preview"]
            resume_response = client.post(
                "/api/profile/resume/save",
                json={
                    "staged_id": resume_draft["staged_id"],
                    "profile": resume_draft["fields"],
                },
            )
            assert resume_response.status_code == 200
            assert resume_response.json()["resume_text_available"] is True
            assert "Python developer" in resume_response.json()["resume_text"]

            batch_response = client.post(
                "/api/jobs/bulk",
                json={"urls": [
                    "https://example.test/jobs/one",
                    "HTTPS://EXAMPLE.TEST/jobs/one/",
                    "https://example.test/jobs/two",
                    "https://example.test/jobs/three",
                    "https://example.test/jobs/four",
                    "https://example.test/jobs/five",
                    "ftp://example.test/job",
                ]},
            )
            assert batch_response.status_code == 200
            batch = batch_response.json()
            assert len(batch["created"]) == 5
            assert len(batch["duplicates"]) == 1
            assert len(batch["invalid"]) == 1
            application_id = batch["created"][0]
            assert {task_id for task_id, _running_loop in scheduled} == set(batch["created"])
            assert all(running_loop for _task_id, running_loop in scheduled)

            with test_session() as session:
                application = session.get(Application, application_id)
                application.status = "WAITING_FOR_APPROVAL"
                session.commit()
            # The task records remain available through a fresh SQLite session.
            with test_session() as session:
                assert session.query(Application).count() == 5
                assert {item.status for item in session.query(Application).all()} == {"PENDING", "WAITING_FOR_APPROVAL"}

            with test_session() as session:
                session.add(Application(
                    id="retry-api-task",
                    url="https://example.test/jobs/retry",
                    normalized_url="https://example.test/jobs/retry",
                    status="FAILED",
                ))
                session.commit()
            retry_response = client.post("/api/applications/retry-api-task/retry")
            assert retry_response.status_code == 200
            assert retry_response.json()["status"] == "PENDING"
            assert scheduled[-1][0] == "retry-api-task"
            assert scheduled[-1][1] is True

            denied = client.post(f"/api/applications/{application_id}/submit")
            assert denied.status_code == 409
            assert submitted == []

            approved = client.post(
                f"/api/applications/{application_id}/approval",
                json={"decision": "approve", "answers": []},
            )
            assert approved.status_code == 200
            assert approved.json()["approved"] is True
            assert submitted == []

            submitted_response = client.post(f"/api/applications/{application_id}/submit")
            assert submitted_response.status_code == 200
            assert submitted_response.json()["status"] == "SUBMITTED"
            assert submitted == [application_id]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
