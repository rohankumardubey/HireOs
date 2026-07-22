from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from fastapi.testclient import TestClient

import app.main as main_module
from app.db.session import init_db


@dataclass
class Workspace:
    headers: dict[str, str]
    company_id: str
    job_id: str
    candidate_id: str
    interview_id: str
    access_token: str
    question_id: str
    report_id: str | None = None


def create_workspace(client: TestClient, label: str, *, complete_interview: bool) -> Workspace:
    email_label = label.lower().replace(" ", "-")
    signup = client.post(
        "/api/v1/auth/signup",
        json={
            "full_name": f"{label} Admin",
            "email": f"{email_label}-{uuid4().hex[:8]}@hireos.ai",
            "password": "Demo@123",
            "company_name": f"{label} {uuid4().hex[:8]}",
            "role": "admin",
        },
    )
    assert signup.status_code == 200
    headers = {"Authorization": f"******"}
    company_id = signup.json()["user"]["memberships"][0]["company_id"]

    job = client.post(
        "/api/v1/jobs",
        headers=headers,
        json={
            "title": f"{label} Platform Engineer",
            "department": "Engineering",
            "location": "Remote",
            "work_mode": "remote",
            "experience_range": "3-6 years",
            "employment_type": "full-time",
            "salary_range": "$120k-$150k",
            "status": "open",
            "job_description": "Build Python APIs and reliable data services.",
            "required_skills": ["python", "api design"],
            "preferred_skills": ["sql"],
        },
    )
    assert job.status_code == 200
    job_id = job.json()["id"]

    candidate = client.post(
        "/api/v1/candidates",
        headers=headers,
        json={
            "name": f"{label} Candidate",
            "email": f"candidate-{uuid4().hex[:8]}@example.com",
            "phone": "+1-555-0100",
            "location": "Remote",
        },
    )
    assert candidate.status_code == 200
    candidate_id = candidate.json()["id"]

    match = client.post(f"/api/v1/candidates/{candidate_id}/match-job/{job_id}", headers=headers)
    assert match.status_code == 200

    invite = client.post(
        "/api/v1/interviews/invite",
        headers=headers,
        json={
            "candidate_id": candidate_id,
            "job_id": job_id,
            "interview_type": "Technical screening",
            "mode": "text",
        },
    )
    assert invite.status_code == 200
    interview_id = invite.json()["id"]
    access_token = parse_qs(urlparse(invite.json()["share_links"]["candidate_portal_url"]).query)["access"][0]

    start = client.post(
        f"/api/v1/interviews/{interview_id}/start",
        json={"consent_given": True, "access_token": access_token},
    )
    assert start.status_code == 200
    question = client.get(f"/api/v1/interviews/{interview_id}/next-question?access={access_token}")
    assert question.status_code == 200

    report_id = None
    if complete_interview:
        report = client.post(f"/api/v1/interviews/{interview_id}/complete?access={access_token}")
        assert report.status_code == 200
        report_id = report.json()["id"]

    return Workspace(
        headers=headers,
        company_id=company_id,
        job_id=job_id,
        candidate_id=candidate_id,
        interview_id=interview_id,
        access_token=access_token,
        question_id=question.json()["id"],
        report_id=report_id,
    )


def test_company_resources_are_not_accessible_across_tenants() -> None:
    init_db()
    attacker_client = TestClient(main_module.app)
    target_client = TestClient(main_module.app)
    attacker = create_workspace(attacker_client, "Attacker", complete_interview=False)
    target = create_workspace(target_client, "Target", complete_interview=True)
    assert target.report_id is not None

    target_decision = target_client.post(
        f"/api/v1/interviews/{target.interview_id}/decision",
        headers=target.headers,
        json={
            "decision": "shortlisted",
            "notes": "Target-company decision",
            "override_ai_recommendation": True,
        },
    )
    assert target_decision.status_code == 200
    target_feedback = target_client.post(
        f"/api/v1/interviews/{target.interview_id}/hiring-manager-feedback",
        headers=target.headers,
        json={"recommendation": "yes", "notes": "Target-company feedback"},
    )
    assert target_feedback.status_code == 200

    requests = [
        ("GET", f"/api/v1/jobs/{target.job_id}", None),
        ("PATCH", f"/api/v1/jobs/{target.job_id}", {"title": "Unauthorized title"}),
        ("POST", f"/api/v1/jobs/{target.job_id}/parse", None),
        ("GET", f"/api/v1/jobs/{target.job_id}/candidates", None),
        ("GET", f"/api/v1/jobs/{target.job_id}/ranking", None),
        ("GET", f"/api/v1/jobs/{target.job_id}/shortlist-brief", None),
        ("POST", f"/api/v1/jobs/{target.job_id}/ranking/simulate", {}),
        ("GET", f"/api/v1/analytics/jobs/{target.job_id}", None),
        ("GET", f"/api/v1/candidates/{target.candidate_id}", None),
        (
            "GET",
            f"/api/v1/candidates/{target.candidate_id}/review-workspace/{target.job_id}",
            None,
        ),
        ("POST", f"/api/v1/candidates/{target.candidate_id}/match-job/{target.job_id}", None),
        (
            "PATCH",
            f"/api/v1/candidates/{target.candidate_id}/calibration-case/{target.job_id}",
            {"status": "resolved"},
        ),
        ("POST", f"/api/v1/interviews/{target.interview_id}/send-email", None),
        ("GET", f"/api/v1/interviews/{target.interview_id}/email-deliveries", None),
        ("GET", f"/api/v1/interviews/{target.interview_id}/ats-exports", None),
        ("POST", f"/api/v1/interviews/{target.interview_id}/export-ats", None),
        ("GET", f"/api/v1/interviews/{target.interview_id}/access-link", None),
        ("POST", f"/api/v1/interviews/{target.interview_id}/access-link/refresh", None),
        ("POST", f"/api/v1/interviews/{target.interview_id}/access-link/revoke", None),
        ("GET", f"/api/v1/interviews/{target.interview_id}/report", None),
        (
            "POST",
            f"/api/v1/interviews/{target.interview_id}/decision",
            {"decision": "rejected", "notes": "Unauthorized decision"},
        ),
        ("GET", f"/api/v1/interviews/{target.interview_id}/hiring-manager-feedback", None),
        (
            "POST",
            f"/api/v1/interviews/{target.interview_id}/hiring-manager-feedback",
            {"recommendation": "no", "notes": "Unauthorized feedback"},
        ),
        ("GET", f"/api/v1/reports/{target.report_id}", None),
        ("GET", f"/api/v1/reports/{target.report_id}/download", None),
    ]
    for method, path, payload in requests:
        response = attacker_client.request(method, path, headers=attacker.headers, json=payload)
        assert response.status_code == 404, f"{method} {path} returned {response.status_code}: {response.text}"

    upload = attacker_client.post(
        "/api/v1/candidates/upload-resume",
        headers=attacker.headers,
        files={"file": ("resume.txt", b"Unauthorized resume update", "text/plain")},
        data={"candidate_id": target.candidate_id},
    )
    assert upload.status_code == 404

    attacker_reports = attacker_client.get("/api/v1/reports", headers=attacker.headers)
    assert attacker_reports.status_code == 200
    assert target.report_id not in {report["id"] for report in attacker_reports.json()}

    attacker_quality = attacker_client.get("/api/v1/analytics/model-quality", headers=attacker.headers)
    assert attacker_quality.status_code == 200
    assert attacker_quality.json()["override_rate"] == 0


def test_candidate_answer_question_must_belong_to_interview() -> None:
    init_db()
    client = TestClient(main_module.app)
    workspace = create_workspace(client, "Question Scope", complete_interview=False)
    second_invite = client.post(
        "/api/v1/interviews/invite",
        headers=workspace.headers,
        json={
            "candidate_id": workspace.candidate_id,
            "job_id": workspace.job_id,
            "interview_type": "Second technical screening",
            "mode": "text",
        },
    )
    assert second_invite.status_code == 200
    second_interview_id = second_invite.json()["id"]
    second_access_token = parse_qs(
        urlparse(second_invite.json()["share_links"]["candidate_portal_url"]).query
    )["access"][0]
    second_start = client.post(
        f"/api/v1/interviews/{second_interview_id}/start",
        json={"consent_given": True, "access_token": second_access_token},
    )
    assert second_start.status_code == 200
    second_question = client.get(
        f"/api/v1/interviews/{second_interview_id}/next-question?access={second_access_token}"
    )
    assert second_question.status_code == 200

    response = client.post(
        f"/api/v1/interviews/{workspace.interview_id}/answers",
        json={
            "question_id": second_question.json()["id"],
            "answer_text": "This answer must not be attached across interviews.",
            "answer_mode": "text",
            "latency_ms": 1000,
            "access_token": workspace.access_token,
        },
    )
    assert response.status_code == 404
