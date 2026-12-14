"""Read models shared by the dashboard snapshot and individual API endpoints."""

from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import func, select, true
from sqlalchemy.orm import aliased

from bandwidth.config import CISCO_ISE_ACCOUNTING, settings
from bandwidth.engine import (
    current_or_scheduled_assignments,
    effective_assignment,
    period_for_window,
    policy_versions,
    quota_window,
)
from bandwidth.models import (
    AccountingRecord,
    Assignment,
    Checkpoint,
    EnforcementAttempt,
    EnforcementState,
    Job,
    Period,
    Policy,
    PolicyVersion,
    UsageReset,
    User,
)
from bandwidth.schemas import PolicySpec


def policy_views(db, now):
    counts = (
        current_or_scheduled_assignments(now)
        .with_only_columns(PolicyVersion.policy_id, func.count(Assignment.user_id.distinct()))
        .group_by(PolicyVersion.policy_id)
    )
    references = dict(db.execute(counts).all())
    latest = aliased(PolicyVersion, policy_versions(Policy.id).limit(1).lateral())
    rows = db.execute(
        select(Policy, latest)
        .outerjoin(latest, true())
        .where(Policy.archived_at.is_(None))
        .order_by(Policy.id)
    )
    policies = []
    for row, version in rows:
        if version is None:
            raise HTTPException(404, "Policy not found")
        policies.append(
            {
                "id": row.id,
                "revision": version.revision,
                "spec": version.spec,
                "assigned_subscribers": references.get(row.id, 0),
            }
        )
    return policies


def recent_recorded_usage(db, now, user_id=None):
    record = AccountingRecord
    totals = (
        select(record.user_id, func.sum(record.upload_bytes), func.sum(record.download_bytes))
        .where(record.observed_at > now - timedelta(days=7), record.observed_at <= now)
        .group_by(record.user_id)
    )
    if user_id is not None:
        totals = totals.where(record.user_id == user_id)
    return {id_: (int(upload), int(download)) for id_, upload, download in db.execute(totals)}


def user_views(db, now):
    recorded = recent_recorded_usage(db, now)
    return [
        user_view(db, row, now, recorded.get(row.id, (0, 0)))
        for row in db.scalars(select(User).where(User.archived_at.is_(None)).order_by(User.id))
    ]


def user_view(db, user, now, recorded_usage=None):
    if recorded_usage is None:
        recorded_usage = recent_recorded_usage(db, now, user.id).get(user.id, (0, 0))
    recorded_upload, recorded_download = recorded_usage
    assignment = effective_assignment(db, user.id, now)
    version = db.get(PolicyVersion, assignment.version_id) if assignment else None
    spec = PolicySpec.model_validate(version.spec) if version else None
    bounds = quota_window(db, user.id, spec, assignment, now) if spec else None
    period = period_for_window(db, user.id, version.id, bounds) if spec else None
    state = db.get(EnforcementState, user.id)
    pending = db.scalars(
        select(Assignment)
        .where(
            Assignment.user_id == user.id, Assignment.cancelled.is_(False), Assignment.effective_from > now
        )
        .order_by(Assignment.effective_from)
    ).all()
    used = period.used_bytes if period else 0
    return {
        "id": user.id,
        "username": user.username,
        "manually_added": user.manually_added,
        "policy": spec.name if spec else None,
        "policy_id": version.policy_id if version else None,
        "revision": version.revision if version else None,
        "enabled": assignment.enabled and spec.enabled if assignment else False,
        "used_bytes": used,
        "period_id": period.id if period else None,
        "period_starts_at": period.starts_at if period else None,
        "period_ends_at": period.ends_at if period else None,
        "upload_bytes": period.upload_bytes if period else 0,
        "download_bytes": period.download_bytes if period else 0,
        "recorded_upload_bytes": recorded_upload,
        "recorded_download_bytes": recorded_download,
        "quota_bytes": spec.quota_bytes if spec else None,
        "remaining_bytes": max(0, spec.quota_bytes - used) if spec and bounds.start else None,
        "next_reset": bounds.next_boundary if bounds else None,
        "timezone": spec.timezone if spec else None,
        "period_active": bool(bounds and bounds.start),
        "pending": [{"version_id": p.version_id, "effective_from": p.effective_from} for p in pending],
        "ise": {
            "adapter": state.adapter,
            "desired": state.desired,
            "confirmed": state.confirmed,
            "generation": state.generation,
            "confirmed_generation": state.confirmed_generation,
            "confirmed_adapter": state.confirmed_adapter,
            "status": state.status,
            "last_error": state.last_error,
            "confirmed_at": state.confirmed_at,
        }
        if state
        else None,
    }


def subscriber_history(db, user_id):
    if not db.get(User, user_id):
        raise HTTPException(404, "Subscriber not found")
    last_ise = db.scalar(
        select(AccountingRecord)
        .where(AccountingRecord.user_id == user_id, AccountingRecord.source == CISCO_ISE_ACCOUNTING)
        .order_by(AccountingRecord.observed_at.desc(), AccountingRecord.external_id.desc())
        .limit(1)
    )
    return {
        "last_ise_session": (
            {"observed_at": last_ise.observed_at, **last_ise.session_details}
            if last_ise and last_ise.session_details
            else None
        ),
        "resets": [
            {
                "id": r.id,
                "effective_at": r.effective_at,
                "actor": r.actor,
                "reason": r.reason,
                "previous_period_id": r.previous_period_id,
                "new_period_id": r.new_period_id,
            }
            for r in db.scalars(
                select(UsageReset)
                .where(UsageReset.user_id == user_id)
                .order_by(UsageReset.effective_at.desc())
                .limit(100)
            )
        ],
        "periods": [
            {
                "id": p.id,
                "version_id": p.version_id,
                "starts_at": p.starts_at,
                "ends_at": p.ends_at,
                "used_bytes": p.used_bytes,
                "upload_bytes": p.upload_bytes,
                "download_bytes": p.download_bytes,
                "quota_bytes": p.limit_bytes,
            }
            for p in db.scalars(
                select(Period)
                .where(Period.user_id == user_id)
                .order_by(Period.starts_at.desc(), Period.id.desc())
                .limit(100)
            )
        ],
        "attempts": [
            {
                "generation": a.generation,
                "adapter": a.adapter,
                "mode": a.desired["mode"],
                "outcome": a.outcome,
                "error": a.error,
                "created_at": a.created_at,
            }
            for a in db.scalars(
                select(EnforcementAttempt)
                .where(EnforcementAttempt.user_id == user_id)
                .order_by(EnforcementAttempt.id.desc())
                .limit(100)
            )
        ],
    }


def status_view(db):
    config = settings()
    return {
        "ise_mode": config.ise_mode,
        "ise_live_adapter": config.ise_live_adapter,
        "enforcement_adapter": config.enforcement_adapter,
        "accounting_source": config.accounting_source,
        "accounting_poll_seconds": config.accounting_poll_seconds,
        "live_adapter_selected": config.ise_mode == "live",
        "jobs": [
            {"kind": kind, "status": status, "count": count, "error_count": error_count}
            for kind, status, count, error_count in db.execute(
                select(Job.kind, Job.status, func.count(), func.count(Job.last_error)).group_by(Job.kind, Job.status)
            )
        ],
        "checkpoints": [
            {
                "source": c.source,
                "updated_at": c.updated_at,
                "rejected_lines": c.cursor.get("rejected_lines", 0),
                "dropped_messages": c.cursor.get("dropped_messages", 0),
                "out_of_scope": c.cursor.get("out_of_scope", 0),
            }
            for c in db.scalars(select(Checkpoint))
        ],
        "worker_errors": [
            {
                "kind": job.kind,
                "error": job.last_error,
                "attempts": job.attempts,
                "last_error_at": job.last_error_at,
            }
            for job in db.scalars(
                select(Job)
                .where(Job.last_error.is_not(None), Job.last_error_dismissed.is_(False))
                .order_by(Job.id.desc())
                .limit(20)
            )
        ],
    }
