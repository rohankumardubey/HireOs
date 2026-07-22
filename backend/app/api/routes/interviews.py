from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.core.config import settings
from app.db.models import (
    AnswerScore,
    Candidate,
    CandidateJobMatch,
    Company,
    HiringManagerFeedback,
    Interview,
    InterviewAnswer,
    NotificationDelivery,
    InterviewQuestion,
    InterviewReport,
    InterviewStatus,
    Job,
    RecruiterDecision,
    User,
)
from app.db.session import get_db
from app.dependencies.auth import (
    get_current_user,
    get_primary_membership,
    require_company_candidate,
    require_company_interview,
    require_company_job,
    require_roles,
)
from app.schemas import (
    ATSWebhookExportResponse,
    ATSWebhookTriggerResult,
    AnswerSubmitRequest,
    DecisionRequest,
    HiringManagerFeedbackRead,
    HiringManagerFeedbackRequest,
    HiringManagerFeedbackResponse,
    InterviewEmailSendResponse,
    InterviewAccessLinkRead,
    InterviewInviteRequest,
    InterviewInviteResponse,
    InterviewQuestionRead,
    InterviewRead,
    InterviewStartRequest,
    NotificationDeliveryRead,
    RecruiterDecisionResponse,
    ReminderPreviewResponse,
    ReminderRunResponse,
    ReportRead,
    WebhookDeliveryRead,
)
from app.services.ats_webhooks import ATSWebhookExportService
from app.services.email_delivery import InterviewEmailDeliveryService
from app.services.events import EventPublisher, log_audit
from app.services.google_calendar import GoogleCalendarIntegrationService
from app.services.interview_invites import InterviewInviteLinkBuilder
from app.services.interview_access import InterviewAccessService
from app.services.interview_reminders import InterviewReminderAutomationService
from app.services.scoring import HiringIntelligenceService
from app.services.zoom_calendar import ZoomCalendarIntegrationService

router = APIRouter(prefix="/interviews", tags=["interviews"])
events = EventPublisher()
ai = HiringIntelligenceService()
invite_links = InterviewInviteLinkBuilder()
interview_access = InterviewAccessService()
google_calendar = GoogleCalendarIntegrationService()
email_delivery = InterviewEmailDeliveryService()
reminder_automation = InterviewReminderAutomationService()
ats_webhooks = ATSWebhookExportService()
zoom_calendar = ZoomCalendarIntegrationService()


@router.post("/invite", response_model=InterviewInviteResponse)
def invite_candidate(
    payload: InterviewInviteRequest,
    current_user=Depends(require_roles("admin", "recruiter")),
    db: Session = Depends(get_db),
) -> InterviewInviteResponse:
    if payload.mode == "video" and payload.schedule_type == "scheduled" and not payload.scheduled_at:
        raise HTTPException(status_code=400, detail="Scheduled live interviews require a scheduled time")
    membership = get_primary_membership(current_user, db)
    candidate = require_company_candidate(db, membership.company_id, payload.candidate_id)
    job = require_company_job(db, membership.company_id, payload.job_id)
    company = db.get(Company, membership.company_id)
    interview = Interview(
        company_id=job.company_id,
        candidate_id=candidate.id,
        job_id=job.id,
        invited_by_id=current_user.id,
        interview_type=payload.interview_type,
        mode=payload.mode,
        status=InterviewStatus.invited.value,
        summary_json={
            "meeting_provider": payload.meeting_provider,
            "schedule_type": payload.schedule_type,
            "scheduled_at": payload.scheduled_at.isoformat() if payload.scheduled_at else None,
            "meeting_join_url": str(payload.meeting_join_url) if payload.meeting_join_url else None,
        },
    )
    db.add(interview)
    db.flush()
    access_status = interview_access.issue_link(interview)
    candidate_portal_url = access_status.candidate_portal_url or f"{settings.public_app_url.rstrip('/')}/interview/{interview.id}"
    meeting_join_url = str(payload.meeting_join_url) if payload.meeting_join_url else None
    if payload.mode == "video" and payload.meeting_provider == "google_meet" and not meeting_join_url:
        if not google_calendar.is_configured():
            raise HTTPException(status_code=400, detail="Google Meet auto-generation is not configured. Connect Google or paste a join URL.")
        try:
            event = google_calendar.create_meet_event(
                db,
                company=company,
                candidate_email=candidate.email,
                candidate_name=candidate.name,
                recruiter_email=current_user.email,
                job_title=job.title,
                schedule_type=payload.schedule_type,
                scheduled_at=payload.scheduled_at,
                candidate_portal_url=candidate_portal_url,
            )
            meeting_join_url = event["meeting_join_url"]
            interview.summary_json = {
                **(interview.summary_json or {}),
                "calendar_event_id": event["calendar_event_id"],
                "meeting_join_url": event["meeting_join_url"],
                "scheduled_at": event["scheduled_at"],
            }
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if payload.mode == "video" and payload.meeting_provider == "zoom" and not meeting_join_url:
        if not zoom_calendar.is_configured():
            raise HTTPException(status_code=400, detail="Zoom auto-generation is not configured. Connect Zoom or paste a join URL.")
        try:
            event = zoom_calendar.create_meeting(
                db,
                company=company,
                candidate_email=candidate.email,
                candidate_name=candidate.name,
                recruiter_email=current_user.email,
                job_title=job.title,
                schedule_type=payload.schedule_type,
                scheduled_at=payload.scheduled_at,
                candidate_portal_url=candidate_portal_url,
            )
            meeting_join_url = event["meeting_join_url"]
            interview.summary_json = {
                **(interview.summary_json or {}),
                "zoom_meeting_id": event["meeting_id"],
                "meeting_join_url": event["meeting_join_url"],
                "meeting_start_url": event.get("meeting_start_url"),
                "scheduled_at": event.get("scheduled_at"),
            }
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    questions = ai.generate_interview_plan(candidate, job, payload.interview_type)
    for question in questions:
        db.add(InterviewQuestion(interview_id=interview.id, **question))
    candidate.status = "interview_invited"
    events.publish(
        db,
        event_type="interview.invited",
        topic_name="hireos.interview.invited",
        company_id=job.company_id,
        job_id=job.id,
        candidate_id=candidate.id,
        interview_id=interview.id,
        actor_id=current_user.id,
        actor_type="recruiter",
        payload={"interview_type": payload.interview_type, "mode": payload.mode},
    )
    events.publish(
        db,
        event_type="question.generated",
        topic_name="hireos.question.generated",
        company_id=job.company_id,
        job_id=job.id,
        candidate_id=candidate.id,
        interview_id=interview.id,
        actor_id=current_user.id,
        actor_type="system",
        payload={"count": len(questions)},
    )
    db.commit()
    db.refresh(interview)
    share_links = invite_links.build(
        mode=payload.mode,
        meeting_provider=payload.meeting_provider,
        schedule_type=payload.schedule_type,
        scheduled_at=payload.scheduled_at,
        meeting_join_url=meeting_join_url,
        candidate_name=candidate.name,
        candidate_email=candidate.email,
        job_title=job.title,
        candidate_portal_url=candidate_portal_url,
        candidate_portal_expires_at=access_status.expires_at,
    )
    return InterviewInviteResponse(
        **InterviewRead.model_validate(interview).model_dump(),
        share_links=share_links,
    )


@router.post("/{interview_id}/send-email", response_model=InterviewEmailSendResponse)
def send_interview_email(
    interview_id: str,
    current_user=Depends(require_roles("admin", "recruiter", "hiring_manager")),
    db: Session = Depends(get_db),
) -> InterviewEmailSendResponse:
    membership = get_primary_membership(current_user, db)
    interview = require_company_interview(db, membership.company_id, interview_id)
    candidate = db.get(Candidate, interview.candidate_id)
    job = db.get(Job, interview.job_id)
    if not candidate or not job:
        raise HTTPException(status_code=404, detail="Candidate or job not found")

    summary = interview.summary_json or {}
    scheduled_at = datetime.fromisoformat(summary["scheduled_at"]) if summary.get("scheduled_at") else None
    try:
        candidate_portal_url = interview_access.get_or_create_candidate_portal_url(
            interview,
            renew_if_missing=True,
            renew_if_expired=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    access_status = interview_access.status(interview)
    share_links = invite_links.build(
        mode=interview.mode,
        meeting_provider=summary.get("meeting_provider", "google_meet"),
        schedule_type=summary.get("schedule_type", "adhoc"),
        scheduled_at=scheduled_at,
        meeting_join_url=summary.get("meeting_join_url"),
        candidate_name=candidate.name,
        candidate_email=candidate.email,
        job_title=job.title,
        candidate_portal_url=candidate_portal_url,
        candidate_portal_expires_at=access_status.expires_at,
    )

    delivery = email_delivery.send_interview_invite(
        db,
        company_id=interview.company_id,
        interview_id=interview.id,
        candidate_id=candidate.id,
        recruiter_id=current_user.id,
        recipient_email=candidate.email,
        subject=share_links["email_subject"],
        body_text=share_links["email_body"],
        metadata={
            "job_title": job.title,
            "candidate_portal_url": candidate_portal_url,
            "mode": interview.mode,
            "meeting_provider": share_links["meeting_provider"],
        },
    )
    if delivery.status == "failed":
        db.commit()
        raise HTTPException(status_code=502, detail=f"Invite email could not be delivered: {delivery.error_message}")
    try:
        events.publish(
            db,
            event_type="notification.sent",
            topic_name="hireos.notification.sent",
            company_id=interview.company_id,
            job_id=interview.job_id,
            candidate_id=interview.candidate_id,
            interview_id=interview.id,
            actor_id=current_user.id,
            actor_type="recruiter",
            payload={"channel": "email", "status": delivery.status, "provider": delivery.provider},
        )
        log_audit(
            db,
            current_user.id,
            "notification_delivery",
            delivery.id,
            "interview.email_sent",
            {"recipient_email": candidate.email, "status": delivery.status, "provider": delivery.provider},
        )
        db.commit()
        db.refresh(delivery)
        return InterviewEmailSendResponse(status=delivery.status, delivery=NotificationDeliveryRead.model_validate(delivery))
    except Exception as exc:
        db.commit()
        raise HTTPException(status_code=502, detail=f"Invite email could not be delivered: {exc}") from exc


@router.get("/reminders/preview", response_model=ReminderPreviewResponse)
def preview_interview_reminders(
    current_user=Depends(require_roles("admin", "recruiter", "hiring_manager")),
    db: Session = Depends(get_db),
) -> ReminderPreviewResponse:
    membership = get_primary_membership(current_user, db)
    due = reminder_automation.preview_due_reminders(db, company_id=membership.company_id)
    previews = [reminder_automation.to_preview_schema(item) for item in due]
    invited_no_show_count = sum(1 for item in previews if item.reminder_type == "interview_no_show_reminder")
    incomplete_count = sum(1 for item in previews if item.reminder_type == "interview_completion_reminder")
    return ReminderPreviewResponse(
        invited_no_show_count=invited_no_show_count,
        incomplete_count=incomplete_count,
        candidates=previews,
        policy_note=(
            "Reminder automation only nudges candidates who are overdue, respects cooldown windows, and stops after the configured max attempt count."
        ),
    )


@router.post("/reminders/run", response_model=ReminderRunResponse)
def run_interview_reminders(
    current_user=Depends(require_roles("admin", "recruiter", "hiring_manager")),
    db: Session = Depends(get_db),
) -> ReminderRunResponse:
    membership = get_primary_membership(current_user, db)
    deliveries = reminder_automation.send_due_reminders(db, company_id=membership.company_id, recruiter_id=current_user.id)
    for delivery in deliveries:
        events.publish(
            db,
            event_type="notification.sent",
            topic_name="hireos.notification.sent",
            company_id=delivery.company_id,
            candidate_id=delivery.candidate_id,
            interview_id=delivery.interview_id,
            actor_id=current_user.id,
            actor_type="recruiter",
            payload={"channel": delivery.channel, "status": delivery.status, "notification_type": delivery.notification_type},
        )
        log_audit(
            db,
            current_user.id,
            "notification_delivery",
            delivery.id,
            "interview.reminder_sent",
            {"recipient_email": delivery.recipient_email, "status": delivery.status, "notification_type": delivery.notification_type},
        )
    db.commit()
    return ReminderRunResponse(
        sent_count=sum(1 for delivery in deliveries if delivery.status == "delivered"),
        fallback_count=sum(1 for delivery in deliveries if delivery.status == "fallback"),
        failed_count=sum(1 for delivery in deliveries if delivery.status == "failed"),
        deliveries=[NotificationDeliveryRead.model_validate(delivery) for delivery in deliveries],
    )


@router.get("/{interview_id}/email-deliveries", response_model=list[NotificationDeliveryRead])
def list_interview_email_deliveries(
    interview_id: str,
    current_user=Depends(require_roles("admin", "recruiter", "hiring_manager")),
    db: Session = Depends(get_db),
) -> list[NotificationDeliveryRead]:
    membership = get_primary_membership(current_user, db)
    require_company_interview(db, membership.company_id, interview_id)
    rows = db.execute(
        select(NotificationDelivery)
        .where(
            NotificationDelivery.interview_id == interview_id,
            NotificationDelivery.company_id == membership.company_id,
        )
        .order_by(NotificationDelivery.created_at.desc())
    ).scalars().all()
    return [NotificationDeliveryRead.model_validate(row) for row in rows]


@router.get("/{interview_id}/ats-exports", response_model=list[WebhookDeliveryRead])
def list_interview_ats_exports(
    interview_id: str,
    current_user=Depends(require_roles("admin", "recruiter", "hiring_manager")),
    db: Session = Depends(get_db),
) -> list[WebhookDeliveryRead]:
    membership = get_primary_membership(current_user, db)
    require_company_interview(db, membership.company_id, interview_id)
    rows = ats_webhooks.list_deliveries(db, interview_id=interview_id)
    return [WebhookDeliveryRead.model_validate(row) for row in rows]


@router.post("/{interview_id}/export-ats", response_model=ATSWebhookExportResponse)
def export_interview_to_ats(
    interview_id: str,
    current_user=Depends(require_roles("admin", "recruiter", "hiring_manager")),
    db: Session = Depends(get_db),
) -> ATSWebhookExportResponse:
    membership = get_primary_membership(current_user, db)
    interview = require_company_interview(db, membership.company_id, interview_id)
    company = db.get(Company, membership.company_id)
    decision = (
        db.execute(
            select(RecruiterDecision)
            .where(RecruiterDecision.interview_id == interview_id)
            .order_by(RecruiterDecision.created_at.desc())
        )
        .scalars()
        .first()
    )
    if not decision:
        raise HTTPException(status_code=400, detail="Record a recruiter decision before exporting this candidate to an ATS.")

    try:
        delivery = ats_webhooks.send_candidate_export(
            db,
            company=company,
            interview=interview,
            decision=decision,
            recruiter_id=current_user.id,
            trigger="manual",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    log_audit(
        db,
        current_user.id,
        "webhook_delivery",
        delivery.id,
        "ats.export_requested",
        {"status": delivery.status, "event_name": delivery.event_name},
    )
    events.publish(
        db,
        event_type="ats_export.attempted",
        topic_name="hireos.ats_export.attempted",
        company_id=interview.company_id,
        job_id=interview.job_id,
        candidate_id=interview.candidate_id,
        interview_id=interview.id,
        actor_id=current_user.id,
        actor_type="recruiter",
        payload={"status": delivery.status, "event_name": delivery.event_name, "provider": delivery.provider},
    )
    db.commit()
    db.refresh(delivery)
    return ATSWebhookExportResponse(status=delivery.status, delivery=WebhookDeliveryRead.model_validate(delivery))


@router.get("/{interview_id}/access-link", response_model=InterviewAccessLinkRead)
def get_interview_access_link(
    interview_id: str,
    current_user=Depends(require_roles("admin", "recruiter", "hiring_manager")),
    db: Session = Depends(get_db),
) -> InterviewAccessLinkRead:
    membership = get_primary_membership(current_user, db)
    interview = require_company_interview(db, membership.company_id, interview_id)
    return InterviewAccessLinkRead(**interview_access.status(interview).__dict__)


@router.post("/{interview_id}/access-link/refresh", response_model=InterviewAccessLinkRead)
def refresh_interview_access_link(
    interview_id: str,
    current_user=Depends(require_roles("admin", "recruiter", "hiring_manager")),
    db: Session = Depends(get_db),
) -> InterviewAccessLinkRead:
    membership = get_primary_membership(current_user, db)
    interview = require_company_interview(db, membership.company_id, interview_id)
    status_payload = interview_access.refresh_link(interview)
    log_audit(
        db,
        current_user.id,
        "interview",
        interview.id,
        "interview.access_link_refreshed",
        {"expires_at": status_payload.expires_at.isoformat() if status_payload.expires_at else None},
    )
    events.publish(
        db,
        event_type="interview.access_link_refreshed",
        topic_name="hireos.interview.access_link_refreshed",
        company_id=interview.company_id,
        job_id=interview.job_id,
        candidate_id=interview.candidate_id,
        interview_id=interview.id,
        actor_id=current_user.id,
        actor_type="recruiter",
        payload={"expires_at": status_payload.expires_at.isoformat() if status_payload.expires_at else None},
    )
    db.commit()
    db.refresh(interview)
    return InterviewAccessLinkRead(**interview_access.status(interview).__dict__)


@router.post("/{interview_id}/access-link/revoke", response_model=InterviewAccessLinkRead)
def revoke_interview_access_link(
    interview_id: str,
    current_user=Depends(require_roles("admin", "recruiter", "hiring_manager")),
    db: Session = Depends(get_db),
) -> InterviewAccessLinkRead:
    membership = get_primary_membership(current_user, db)
    interview = require_company_interview(db, membership.company_id, interview_id)
    status_payload = interview_access.revoke_link(interview, actor_id=current_user.id)
    log_audit(
        db,
        current_user.id,
        "interview",
        interview.id,
        "interview.access_link_revoked",
        {"revoked_at": status_payload.revoked_at.isoformat() if status_payload.revoked_at else None},
    )
    events.publish(
        db,
        event_type="interview.access_link_revoked",
        topic_name="hireos.interview.access_link_revoked",
        company_id=interview.company_id,
        job_id=interview.job_id,
        candidate_id=interview.candidate_id,
        interview_id=interview.id,
        actor_id=current_user.id,
        actor_type="recruiter",
        payload={"revoked_at": status_payload.revoked_at.isoformat() if status_payload.revoked_at else None},
    )
    db.commit()
    db.refresh(interview)
    return InterviewAccessLinkRead(**interview_access.status(interview).__dict__)


@router.post("/{interview_id}/start", response_model=InterviewRead)
def start_interview(interview_id: str, payload: InterviewStartRequest, db: Session = Depends(get_db)) -> InterviewRead:
    interview = db.get(Interview, interview_id)
    if not interview:
        raise HTTPException(status_code=404, detail="Interview not found")
    interview_access.require_valid_access(interview, payload.access_token)
    interview.status = InterviewStatus.started.value
    interview.started_at = datetime.utcnow()
    interview.consent_given = payload.consent_given
    events.publish(
        db,
        event_type="interview.started",
        topic_name="hireos.interview.started",
        company_id=interview.company_id,
        job_id=interview.job_id,
        candidate_id=interview.candidate_id,
        interview_id=interview.id,
        actor_id=interview.candidate_id,
        actor_type="candidate",
        payload={"mode": interview.mode},
    )
    db.commit()
    db.refresh(interview)
    return InterviewRead.model_validate(interview)


@router.get("/{interview_id}/next-question", response_model=InterviewQuestionRead | dict)
def next_question(
    interview_id: str,
    access: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> InterviewQuestionRead | dict:
    interview = db.execute(select(Interview).options(selectinload(Interview.questions)).where(Interview.id == interview_id)).scalar_one_or_none()
    if not interview:
        raise HTTPException(status_code=404, detail="Interview not found")
    interview_access.require_valid_access(interview, access)
    ordered_questions = sorted(interview.questions, key=lambda item: item.question_order)
    if interview.current_question_index >= len(ordered_questions):
        return {"done": True}
    question = ordered_questions[interview.current_question_index]
    return InterviewQuestionRead.model_validate(question)


@router.post("/{interview_id}/answers")
def submit_answer(interview_id: str, payload: AnswerSubmitRequest, db: Session = Depends(get_db)) -> dict:
    interview = db.execute(select(Interview).options(selectinload(Interview.questions)).where(Interview.id == interview_id)).scalar_one_or_none()
    if not interview:
        raise HTTPException(status_code=404, detail="Interview not found")
    interview_access.require_valid_access(interview, payload.access_token)
    question = db.execute(
        select(InterviewQuestion).where(
            InterviewQuestion.id == payload.question_id,
            InterviewQuestion.interview_id == interview.id,
        )
    ).scalar_one_or_none()
    if not question:
        raise HTTPException(status_code=404, detail="Question not found")
    if payload.answer_mode == "voice" and not (payload.transcript_text or payload.answer_text):
        raise HTTPException(status_code=400, detail="Voice answers require a transcript or answer text")
    answer = InterviewAnswer(
        interview_id=interview.id,
        question_id=question.id,
        answer_text=payload.answer_text,
        transcript_text=payload.transcript_text,
        answer_mode=payload.answer_mode,
        latency_ms=payload.latency_ms,
    )
    db.add(answer)
    db.flush()
    score_result = ai.score_answer(question, payload.transcript_text or payload.answer_text)
    score = AnswerScore(answer_id=answer.id, **score_result)
    db.add(score)
    interview.current_question_index += 1
    candidate = db.get(Candidate, interview.candidate_id)
    if candidate:
        candidate.status = "human_review_required" if score.human_review_required else "ai_review_completed"
    events.publish(
        db,
        event_type="answer.submitted",
        topic_name="hireos.answer.submitted",
        company_id=interview.company_id,
        job_id=interview.job_id,
        candidate_id=interview.candidate_id,
        interview_id=interview.id,
        actor_id=interview.candidate_id,
        actor_type="candidate",
        payload={"question_id": question.id},
    )
    if payload.answer_mode == "voice" and payload.transcript_text:
        events.publish(
            db,
            event_type="answer.transcribed",
            topic_name="hireos.answer.transcribed",
            company_id=interview.company_id,
            job_id=interview.job_id,
            candidate_id=interview.candidate_id,
            interview_id=interview.id,
            actor_id=interview.id,
            actor_type="system",
            payload={
                "question_id": question.id,
                "transcript_length": len(payload.transcript_text.split()),
            },
        )
    events.publish(
        db,
        event_type="answer.scored",
        topic_name="hireos.answer.scored",
        company_id=interview.company_id,
        job_id=interview.job_id,
        candidate_id=interview.candidate_id,
        interview_id=interview.id,
        actor_id=interview.id,
        actor_type="system",
        payload=score_result,
    )
    if score.suggested_follow_up:
        events.publish(
            db,
            event_type="followup.generated",
            topic_name="hireos.followup.generated",
            company_id=interview.company_id,
            job_id=interview.job_id,
            candidate_id=interview.candidate_id,
            interview_id=interview.id,
            actor_id=interview.id,
            actor_type="system",
            payload={"question_id": question.id, "suggested_follow_up": score.suggested_follow_up},
        )
    db.commit()
    db.refresh(score)
    return {"score": score_result, "next_question_index": interview.current_question_index}


@router.post("/{interview_id}/complete", response_model=ReportRead)
def complete_interview(
    interview_id: str,
    access: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> ReportRead:
    interview = db.execute(
        select(Interview)
        .options(selectinload(Interview.answers).selectinload(InterviewAnswer.score), selectinload(Interview.questions))
        .where(Interview.id == interview_id)
    ).scalar_one_or_none()
    if not interview:
        raise HTTPException(status_code=404, detail="Interview not found")
    interview_access.require_valid_access(interview, access)
    candidate = db.get(Candidate, interview.candidate_id)
    job = db.get(Job, interview.job_id)
    match_result = db.execute(
        select(CandidateJobMatch).where(CandidateJobMatch.candidate_id == interview.candidate_id, CandidateJobMatch.job_id == interview.job_id)
    ).scalar_one_or_none()
    scores = [answer.score for answer in interview.answers if answer.score]
    report_payload = ai.build_report(interview, candidate, job, match_result, scores)
    report = interview.report or InterviewReport(interview_id=interview.id, **report_payload)
    if interview.report:
        for field, value in report_payload.items():
            setattr(report, field, value)
    else:
        db.add(report)
    interview.status = InterviewStatus.completed.value
    interview.completed_at = datetime.utcnow()
    interview.summary_json = {
        **(interview.summary_json or {}),
        "average_score": round(sum(score.total_score for score in scores) / max(len(scores), 1), 2) if scores else 0,
        "questions_answered": len(interview.answers),
    }
    if candidate:
        candidate.status = "interview_completed"
    events.publish(
        db,
        event_type="interview.completed",
        topic_name="hireos.interview.completed",
        company_id=interview.company_id,
        job_id=interview.job_id,
        candidate_id=interview.candidate_id,
        interview_id=interview.id,
        actor_id=interview.candidate_id,
        actor_type="candidate",
        payload=interview.summary_json,
    )
    events.publish(
        db,
        event_type="report.generated",
        topic_name="hireos.report.generated",
        company_id=interview.company_id,
        job_id=interview.job_id,
        candidate_id=interview.candidate_id,
        interview_id=interview.id,
        actor_id=interview.id,
        actor_type="system",
        payload={"recommended_next_step": report_payload["recommended_next_step"]},
    )
    db.commit()
    db.refresh(report)
    return ReportRead.model_validate(report)


@router.get("/{interview_id}/report", response_model=ReportRead)
def get_interview_report(interview_id: str, current_user=Depends(get_current_user), db: Session = Depends(get_db)) -> ReportRead:
    membership = get_primary_membership(current_user, db)
    require_company_interview(db, membership.company_id, interview_id)
    report = db.execute(select(InterviewReport).where(InterviewReport.interview_id == interview_id)).scalar_one_or_none()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")
    return ReportRead.model_validate(report)


@router.post("/{interview_id}/decision", response_model=RecruiterDecisionResponse)
def recruiter_decision(
    interview_id: str,
    payload: DecisionRequest,
    current_user=Depends(require_roles("admin", "recruiter")),
    db: Session = Depends(get_db),
) -> RecruiterDecisionResponse:
    membership = get_primary_membership(current_user, db)
    interview = require_company_interview(db, membership.company_id, interview_id)
    company = db.get(Company, membership.company_id)
    decision = RecruiterDecision(
        interview_id=interview.id,
        candidate_id=interview.candidate_id,
        job_id=interview.job_id,
        recruiter_id=current_user.id,
        decision=payload.decision,
        notes=payload.notes,
        override_ai_recommendation=payload.override_ai_recommendation,
    )
    db.add(decision)
    db.flush()
    candidate = db.get(Candidate, interview.candidate_id)
    if candidate:
        candidate.status = payload.decision
    log_audit(db, current_user.id, "recruiter_decision", decision.id, "recruiter.decision_made", payload.model_dump())
    events.publish(
        db,
        event_type="recruiter.decision_made",
        topic_name="hireos.recruiter.decision_made",
        company_id=interview.company_id,
        job_id=interview.job_id,
        candidate_id=interview.candidate_id,
        interview_id=interview.id,
        actor_id=current_user.id,
        actor_type="recruiter",
        payload=payload.model_dump(),
    )
    export_status, export_delivery = ats_webhooks.maybe_export_for_decision(
        db,
        company=company,
        interview=interview,
        decision=decision,
        recruiter_id=current_user.id,
    )
    if export_delivery:
        log_audit(
            db,
            current_user.id,
            "webhook_delivery",
            export_delivery.id,
            "ats.export_attempted",
            {"status": export_delivery.status, "event_name": export_delivery.event_name},
        )
        events.publish(
            db,
            event_type="ats_export.attempted",
            topic_name="hireos.ats_export.attempted",
            company_id=interview.company_id,
            job_id=interview.job_id,
            candidate_id=interview.candidate_id,
            interview_id=interview.id,
            actor_id=current_user.id,
            actor_type="recruiter",
            payload={
                "status": export_delivery.status,
                "event_name": export_delivery.event_name,
                "provider": export_delivery.provider,
            },
        )
    db.commit()
    return RecruiterDecisionResponse(
        status="ok",
        ats_export=ATSWebhookTriggerResult(
            status=export_delivery.status if export_delivery else export_status,
            delivery=WebhookDeliveryRead.model_validate(export_delivery) if export_delivery else None,
            reason=(
                None
                if export_delivery
                else "ATS export only runs for configured shortlist-stage decisions after webhook settings are enabled."
            ),
        ),
    )


@router.get("/{interview_id}/hiring-manager-feedback", response_model=list[HiringManagerFeedbackRead])
def list_hiring_manager_feedback(
    interview_id: str,
    current_user=Depends(require_roles("admin", "recruiter", "hiring_manager")),
    db: Session = Depends(get_db),
) -> list[HiringManagerFeedbackRead]:
    membership = get_primary_membership(current_user, db)
    require_company_interview(db, membership.company_id, interview_id)
    rows = db.execute(
        select(HiringManagerFeedback, User.full_name)
        .join(User, User.id == HiringManagerFeedback.hiring_manager_id)
        .where(HiringManagerFeedback.interview_id == interview_id)
        .order_by(HiringManagerFeedback.created_at.desc())
    ).all()
    return [
        HiringManagerFeedbackRead(
            id=feedback.id,
            recommendation=feedback.recommendation,
            notes=feedback.notes,
            recommended_next_round=feedback.recommended_next_round,
            hiring_manager_id=feedback.hiring_manager_id,
            hiring_manager_name=manager_name,
            created_at=feedback.created_at,
        )
        for feedback, manager_name in rows
    ]


@router.post("/{interview_id}/hiring-manager-feedback", response_model=HiringManagerFeedbackResponse)
def record_hiring_manager_feedback(
    interview_id: str,
    payload: HiringManagerFeedbackRequest,
    current_user=Depends(require_roles("admin", "hiring_manager")),
    db: Session = Depends(get_db),
) -> HiringManagerFeedbackResponse:
    membership = get_primary_membership(current_user, db)
    interview = require_company_interview(db, membership.company_id, interview_id)
    feedback = HiringManagerFeedback(
        interview_id=interview.id,
        candidate_id=interview.candidate_id,
        job_id=interview.job_id,
        hiring_manager_id=current_user.id,
        recommendation=payload.recommendation,
        notes=payload.notes,
        recommended_next_round=payload.recommended_next_round,
    )
    db.add(feedback)
    db.flush()
    log_audit(db, current_user.id, "hiring_manager_feedback", feedback.id, "hiring_manager.feedback_recorded", payload.model_dump())
    events.publish(
        db,
        event_type="hiring_manager.feedback_recorded",
        topic_name="hireos.hiring_manager.feedback_recorded",
        company_id=interview.company_id,
        job_id=interview.job_id,
        candidate_id=interview.candidate_id,
        interview_id=interview.id,
        actor_id=current_user.id,
        actor_type="hiring_manager",
        payload=payload.model_dump(),
    )
    db.commit()
    db.refresh(feedback)
    return HiringManagerFeedbackResponse(
        status="ok",
        feedback=HiringManagerFeedbackRead(
            id=feedback.id,
            recommendation=feedback.recommendation,
            notes=feedback.notes,
            recommended_next_round=feedback.recommended_next_round,
            hiring_manager_id=feedback.hiring_manager_id,
            hiring_manager_name=current_user.full_name,
            created_at=feedback.created_at,
        ),
    )
