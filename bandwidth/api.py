from datetime import timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from httpx import HTTPStatusError
from pydantic import BaseModel, Field
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from bandwidth.accounts import account_view, account_views, create_account, manage_account
from bandwidth.auth import (
    COOKIE,
    confirm_admin_password,
    digest,
    login,
    require_admin,
    require_permission,
    require_reader,
)
from bandwidth.config import CISCO_ISE_ACCOUNTING, CISCO_ISE_ANC, ISE_ENDPOINTS_CHECKPOINT, settings
from bandwidth.dashboard import TIMEZONES, dashboard_snapshot, event_response
from bandwidth.db import transaction, utcnow
from bandwidth.defaults import default_view, lock_default, provisioning_version, register
from bandwidth.engine import (
    UsageResetConflict,
    assign,
    effective_assignment,
    evaluate,
    lock_user,
    quota_window,
    reset_usage,
)
from bandwidth.ise import ISEError
from bandwidth.ise_anc import ANCISE, READ_ERRORS
from bandwidth.models import (
    AccountingRecord,
    Admin,
    AdminSession,
    Assignment,
    Audit,
    Checkpoint,
    EnforcementAttempt,
    EnforcementState,
    Inbox,
    Job,
    Period,
    Policy,
    PolicyVersion,
    UsageReset,
    User,
)
from bandwidth.queue import enqueue
from bandwidth.schemas import (
    AccountCreate,
    AccountDelete,
    AccountEdit,
    AdminCreate,
    AssignmentInput,
    DefaultPlanEdit,
    DefaultPlanInput,
    Measurement,
    PolicyEdit,
    PolicySpec,
    ResetUsageInput,
    UserCreate,
)

app = FastAPI(title="Bandwidth Engine", version="0.1.0", docs_url=None, redoc_url=None, openapi_url=None)
static = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=static), name="static")
AdminOnly = Depends(require_admin)
ReaderOnly = Depends(require_reader)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; frame-ancestors 'none'"
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(IntegrityError)
async def conflict(request, exc):
    return JSONResponse(
        status_code=409, content={"detail": "Conflicting name or concurrent change; refresh and retry"}
    )


@app.exception_handler(ValueError)
async def invalid(request, exc):
    return JSONResponse(status_code=422, content={"detail": str(exc)})


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    # Pydantic's default error includes the rejected input, potentially passwords.
    errors = [{key: error[key] for key in ("loc", "msg", "type")} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


@app.exception_handler(UsageResetConflict)
async def stale_reset(request, exc):
    return JSONResponse(status_code=409, content={"detail": str(exc)})


@app.get("/")
def dashboard():
    return FileResponse(static / "index.html")


@app.get("/health")
def health():
    with transaction() as db:
        db.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.get("/ready")
def readiness():
    config = settings()
    checks = {"ingest": config.accounting_source, "rollover": None}
    if config.accounting_source == CISCO_ISE_ACCOUNTING:
        checks["ise_endpoints"] = ISE_ENDPOINTS_CHECKPOINT
    now = utcnow()
    overdue = now - timedelta(seconds=30)
    status = {}
    try:
        with transaction() as db:
            for kind, checkpoint in checks.items():
                job = db.scalar(select(Job).where(Job.dedupe_key == f"periodic:{kind}"))
                if not job:
                    status[kind] = "waiting for worker"
                elif job.last_error or job.status not in ("pending", "running"):
                    status[kind] = "job error"
                elif job.available_at < overdue or (job.status == "running" and (
                    job.lease_until is None or job.lease_until <= now
                )):
                    status[kind] = "overdue"
                elif checkpoint and not db.get(Checkpoint, checkpoint):
                    status[kind] = "waiting for first read"
                else:
                    status[kind] = "ok"
    except SQLAlchemyError:
        status = {"database": "unavailable"}
    ready = all(result == "ok" for result in status.values())
    return JSONResponse(
        status_code=200 if ready else 503,
        content={"status": "ready" if ready else "unavailable", "checks": status},
    )


class LoginInput(BaseModel):
    username: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=512)


@app.post("/api/login")
def sign_in(body: LoginInput, request: Request, response: Response):
    token, csrf = login(request, body.username, body.password)
    response.set_cookie(
        COOKIE,
        token,
        httponly=True,
        samesite="strict",
        secure=settings().cookie_secure,
        max_age=settings().session_hours * 3600,
    )
    return {"csrf": csrf}


@app.get("/api/session")
def session_info(request: Request, actor=ReaderOnly):
    with transaction() as db:
        session = db.get(AdminSession, digest(request.cookies.get(COOKIE, "")))
        return {**request.state.principal.public(), "csrf": session.csrf if session else None}


@app.get("/api/timezones")
def timezones(actor=ReaderOnly):
    return TIMEZONES


@app.get("/api/dashboard")
def dashboard_data(request: Request, timezone: str = "UTC", actor=ReaderOnly):
    return dashboard_snapshot(timezone, utcnow(), principal=request.state.principal)


@app.get("/api/events")
async def live_events(request: Request, timezone: str = "UTC", actor=ReaderOnly):
    return await event_response(request, timezone)


@app.post("/api/logout")
def sign_out(request: Request, response: Response, actor=ReaderOnly):
    with transaction() as db:
        session = db.get(AdminSession, digest(request.cookies.get(COOKIE, "")))
        if session:
            db.delete(session)
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/api/admins")
def administrators(actor=AdminOnly):
    with transaction() as db:
        return [
            {"id": a.id, "username": a.username}
            for a in db.scalars(select(Admin).where(Admin.role == "admin").order_by(Admin.id))
        ]


@app.post("/api/admins", status_code=201)
def create_administrator(body: AdminCreate, request: Request, actor=AdminOnly):
    confirm_admin_password(request, body.current_password)
    with transaction() as db:
        result = create_account(db, request, body, legacy=True)
        return {"id": result["id"], "username": result["username"]}


@app.get("/api/accounts")
def list_accounts(actor=AdminOnly):
    with transaction() as db:
        return account_views(db)


@app.get("/api/accounts/{account_id}")
def get_account(account_id: int, actor=AdminOnly):
    with transaction() as db:
        account = db.get(Admin, account_id)
        if not account:
            raise HTTPException(404, "Account not found")
        return account_view(account)


@app.post("/api/accounts", status_code=201)
def add_account(body: AccountCreate, request: Request, actor=AdminOnly):
    confirm_admin_password(request, body.current_password)
    with transaction() as db:
        return create_account(db, request, body)


@app.put("/api/accounts/{account_id}")
def edit_account(account_id: int, body: AccountEdit, request: Request, actor=AdminOnly):
    confirm_admin_password(request, body.current_password)
    with transaction() as db:
        return manage_account(db, request, account_id, body)


@app.delete("/api/accounts/{account_id}")
def delete_account(account_id: int, body: AccountDelete, request: Request, actor=AdminOnly):
    confirm_admin_password(request, body.current_password)
    with transaction() as db:
        return manage_account(db, request, account_id, body, remove=True)


def audit(db, actor, action, entity, before=None, after=None):
    db.add(Audit(actor=actor, action=action, entity=entity, before=before, after=after))


def latest_version(db, policy_id):
    row = db.scalar(
        select(PolicyVersion)
        .where(PolicyVersion.policy_id == policy_id)
        .order_by(PolicyVersion.revision.desc())
        .limit(1)
    )
    if not row:
        raise HTTPException(404, "Policy not found")
    return row


def policy_views(db):
    counts = (
        current_or_scheduled_assignments(utcnow())
        .with_only_columns(PolicyVersion.policy_id, func.count(Assignment.user_id.distinct()))
        .group_by(PolicyVersion.policy_id)
    )
    references = dict(db.execute(counts).all())
    return [
        {
            "id": row.id,
            "revision": (version := latest_version(db, row.id)).revision,
            "spec": version.spec,
            "assigned_subscribers": references.get(row.id, 0),
        }
        for row in db.scalars(select(Policy).where(Policy.archived_at.is_(None)).order_by(Policy.id))
    ]


def current_or_scheduled_assignments(now):
    return (
        select(Assignment)
        .join(PolicyVersion, Assignment.version_id == PolicyVersion.id)
        .where(
            Assignment.cancelled.is_(False),
            (Assignment.effective_until.is_(None)) | (Assignment.effective_until > now),
        )
    )


def lock_library_policy(db, policy_id):
    policy = db.scalar(
        select(Policy).where(Policy.id == policy_id, Policy.archived_at.is_(None)).with_for_update()
    )
    if not policy:
        raise HTTPException(404, "Policy not found")
    return policy


def update_policy_spec(db, policy, previous, spec):
    validate_plan_anc(spec, previous.spec)
    version = PolicyVersion(
        policy_id=policy.id, revision=previous.revision + 1, spec=spec.model_dump(mode="json")
    )
    policy.name = spec.name
    db.add(version)
    db.flush()

    affected = (
        current_or_scheduled_assignments(utcnow())
        .with_only_columns(Assignment.user_id)
        .where(PolicyVersion.policy_id == policy.id)
    )
    ids = db.scalars(select(User.id).where(User.id.in_(affected)).order_by(User.id).with_for_update()).all()
    now = utcnow()
    updated_users = []
    for user_id in ids:
        assignments = db.scalars(
            current_or_scheduled_assignments(now)
            .where(Assignment.user_id == user_id, PolicyVersion.policy_id == policy.id)
        ).all()
        for assignment in assignments:
            if assignment.effective_from >= now:
                assignment.version_id = version.id
            else:
                # Keep the former version for late-arriving accounting before the edit.
                db.add(
                    Assignment(
                        user_id=user_id,
                        version_id=version.id,
                        enabled=assignment.enabled,
                        effective_from=now,
                        effective_until=assignment.effective_until,
                        fresh_from=assignment.fresh_from,
                    )
                )
                assignment.effective_until = now
        if assignments:
            evaluate(db, user_id, now)
            updated_users.append(user_id)
    return version, updated_users


@app.get("/api/policies")
def policies(actor=ReaderOnly):
    with transaction() as db:
        return policy_views(db)


def anc_library_adapter():
    try:
        return ANCISE()
    except ISEError as exc:
        raise HTTPException(503, str(exc)) from None
    except ValueError:
        raise HTTPException(503, "Invalid Cisco ISE connection configuration") from None


@app.get("/api/anc-policies")
def anc_policies(actor=ReaderOnly):
    if settings().ise_live_adapter != CISCO_ISE_ANC:
        raise HTTPException(404, "Cisco ISE ANC is not configured")
    adapter = anc_library_adapter()
    try:
        with adapter.client() as client:
            return {"policies": adapter.policy_catalog(client)}
    except HTTPStatusError as exc:
        raise HTTPException(502, f"Cisco ISE policy lookup returned HTTP {exc.response.status_code}") from None
    except ISEError as exc:
        raise HTTPException(502, str(exc)) from None
    except READ_ERRORS:
        raise HTTPException(502, "Could not read the Cisco ISE ANC policy catalog") from None


def validate_plan_anc(spec, previous=None):
    if settings().ise_live_adapter != CISCO_ISE_ANC:
        return
    name = spec.anc_policy_name
    if previous is not None and name == previous.get("anc_policy_name"):
        return
    if not name:
        raise HTTPException(422, "Select an existing Cisco ISE ANC policy")
    adapter = anc_library_adapter()
    try:
        with adapter.client() as client:
            adapter.check_policy(client, name)
    except HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise HTTPException(422, "The selected ANC policy could not be found in Cisco ISE") from None
        raise HTTPException(502, f"Cisco ISE policy lookup returned HTTP {exc.response.status_code}") from None
    except ISEError as exc:
        raise HTTPException(422, str(exc)) from None
    except READ_ERRORS:
        raise HTTPException(502, "Could not verify the selected Cisco ISE ANC policy") from None


@app.post("/api/policies", status_code=201)
def create_policy(spec: PolicySpec, actor=Depends(require_permission("policies.create"))):
    validate_plan_anc(spec)
    with transaction() as db:
        policy = Policy(name=spec.name)
        db.add(policy)
        db.flush()
        db.add(PolicyVersion(policy_id=policy.id, revision=1, spec=spec.model_dump(mode="json")))
        audit(db, actor, "policy.create", f"policy:{policy.id}", after=spec.model_dump(mode="json"))
        return {"id": policy.id, "revision": 1}


@app.get("/api/default-plan")
def get_default_plan(actor=ReaderOnly):
    with transaction() as db:
        return default_view(db)


def save_default(db, body, actor, create=False):
    row = lock_default(db)
    if create and row.policy_id is not None:
        raise HTTPException(409, "A default plan already exists; edit or remove it first")
    if not create and row.policy_id is None:
        raise HTTPException(404, "No default plan is configured")
    if not create and row.revision != body.expected_revision:
        raise HTTPException(409, "The default plan changed; review the latest version")
    before = default_view(db)
    affected_users = []
    if body.policy_id:
        policy = lock_library_policy(db, body.policy_id)
        latest_version(db, policy.id)
    elif create:
        validate_plan_anc(body.spec)
        policy = Policy(name=body.spec.name)
        db.add(policy)
        db.flush()
        db.add(PolicyVersion(policy_id=policy.id, revision=1, spec=body.spec.model_dump(mode="json")))
    else:
        policy = lock_library_policy(db, row.policy_id)
        _, affected_users = update_policy_spec(db, policy, latest_version(db, policy.id), body.spec)
    row.policy_id, row.revision = policy.id, row.revision + 1
    db.flush()
    after = default_view(db)
    audit(
        db,
        actor,
        "default_plan.create" if create else "default_plan.edit",
        "default-plan",
        before,
        {**after, "affected_users": affected_users} if affected_users else after,
    )
    return after


@app.post("/api/default-plan", status_code=201)
def create_default_plan(body: DefaultPlanInput, actor=Depends(require_permission("default_plan.create"))):
    with transaction() as db:
        return save_default(db, body, actor, create=True)


@app.put("/api/default-plan")
def update_default_plan(body: DefaultPlanEdit, actor=Depends(require_permission("default_plan.update"))):
    with transaction() as db:
        return save_default(db, body, actor)


@app.delete("/api/default-plan")
def remove_default_plan(
    expected_revision: int = Query(ge=0), actor=Depends(require_permission("default_plan.delete"))
):
    with transaction() as db:
        row = lock_default(db)
        if row.policy_id is None:
            raise HTTPException(404, "No default plan is configured")
        if row.revision != expected_revision:
            raise HTTPException(409, "The default plan changed; review the latest version")
        before = default_view(db)
        row.policy_id, row.revision = None, row.revision + 1
        db.flush()
        after = default_view(db)
        audit(db, actor, "default_plan.delete", "default-plan", before, after)
        return after


@app.put("/api/policies/{policy_id}")
def edit_policy(policy_id: int, body: PolicyEdit, actor=Depends(require_permission("policies.update"))):
    with transaction() as db:
        default = lock_default(db)
        policy = lock_library_policy(db, policy_id)
        old = latest_version(db, policy_id)
        if body.expected_revision != old.revision:
            raise HTTPException(409, "Policy revision changed; reload before editing")
        new, ids = update_policy_spec(db, policy, old, body.spec)
        if default.policy_id == policy_id:
            default.revision += 1
        audit(
            db,
            actor,
            "policy.edit",
            f"policy:{policy_id}",
            before=old.spec,
            after={"spec": new.spec, "application": body.application, "affected_users": ids},
        )
        return {"id": policy_id, "revision": new.revision, "affected_users": ids}


def retire_policy_assignments(db, user_id, policy_id, now):
    assignments = db.scalars(
        current_or_scheduled_assignments(now)
        .where(Assignment.user_id == user_id, PolicyVersion.policy_id == policy_id)
    ).all()
    current = effective_assignment(db, user_id, now)
    cancelled_starts = set()
    for assignment in assignments:
        if assignment.effective_from > now:
            assignment.cancelled = True
            cancelled_starts.add(assignment.effective_from)
        else:
            assignment.effective_until = now

    if current and current.effective_until in cancelled_starts:
        # A scheduled change shortened this assignment. Keep it until the next remaining change.
        db.flush()
        current.effective_until = db.scalar(
            select(func.min(Assignment.effective_from)).where(
                Assignment.user_id == user_id,
                Assignment.cancelled.is_(False),
                Assignment.effective_from > now,
            )
        )
    evaluate(db, user_id, now)


@app.delete("/api/policies/{policy_id}", status_code=204)
def remove_policy(
    policy_id: int,
    request: Request,
    expected_revision: int = Query(ge=1),
    actor=Depends(require_permission("policies.delete")),
):
    with transaction() as db:
        default = lock_default(db)
        policy = lock_library_policy(db, policy_id)
        version = latest_version(db, policy_id)
        if version.revision != expected_revision:
            raise HTTPException(409, "The policy changed. Review the latest version before removing it.")
        if default.policy_id == policy_id:
            raise HTTPException(409, "Choose another default plan or remove the default before removing this policy.")
        version_ids = select(PolicyVersion.id).where(PolicyVersion.policy_id == policy_id)
        # Include stale enforcement from a plan that ended before the worker caught up.
        enforcement_users = select(EnforcementState.user_id).where(
            EnforcementState.desired["version_id"].as_integer().in_(version_ids)
        )
        affected = (
            current_or_scheduled_assignments(utcnow())
            .with_only_columns(Assignment.user_id)
            .where(PolicyVersion.policy_id == policy_id)
            .union(enforcement_users)
        )
        ids = db.scalars(select(User.id).where(User.id.in_(affected)).order_by(User.id).with_for_update()).all()
        if ids and "assignments.update" not in request.state.principal.permissions:
            raise HTTPException(403, "Removing this policy also requires permission to change subscriber assignments.")
        now = utcnow()
        policy.archived_at = now
        for user_id in ids:
            retire_policy_assignments(db, user_id, policy_id, now)
        audit(db, actor, "policy.delete", f"policy:{policy_id}", before=version.spec, after={"affected_users": ids})


@app.post("/api/users", status_code=201)
def create_user(body: UserCreate, actor=Depends(require_permission("subscribers.create"))):
    with transaction() as db:
        version = provisioning_version(db)
        user, created = register(db, body.username, actor, utcnow(), version)
        if not created:
            raise HTTPException(409, "A subscriber with this username already exists")
        return {"id": user.id, "username": user.username, "default_assigned": version is not None}


def lock_active_subscriber(db, user_id):
    user = db.scalar(select(User).where(User.id == user_id, User.archived_at.is_(None)).with_for_update())
    if not user:
        raise HTTPException(404, "Subscriber not found")
    return user


@app.delete("/api/users/{user_id}", status_code=204)
def delete_subscriber(user_id: int, actor=Depends(require_permission("subscribers.delete"))):
    with transaction() as db:
        user = lock_active_subscriber(db, user_id)
        if not user.manually_added:
            raise HTTPException(409, "Only manually added subscribers can be deleted")
        now = utcnow()
        user.archived_at = now
        assignments = db.scalars(current_or_scheduled_assignments(now).where(Assignment.user_id == user_id))
        for assignment in assignments:
            if assignment.effective_from > now:
                assignment.cancelled = True
            else:
                assignment.effective_until = now
        evaluate(db, user_id, now)
        audit(db, actor, "user.delete", f"user:{user_id}", before={"username": user.username})


@app.put("/api/users/{user_id}/assignment")
def assignment(user_id: int, body: AssignmentInput, actor=Depends(require_permission("assignments.update"))):
    with transaction() as db:
        # Lock policy before user, consistently with policy edits.
        lock_library_policy(db, body.policy_id)
        lock_active_subscriber(db, user_id)
        row = assign(db, user_id, latest_version(db, body.policy_id).id, body.enabled, body.application)
        audit(
            db,
            actor,
            "assignment.change",
            f"user:{user_id}",
            after={**body.model_dump(), "effective_from": row.effective_from.isoformat()},
        )
        return {"id": row.id, "effective_from": row.effective_from}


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
    period = (
        db.scalar(
            select(Period).where(
                Period.user_id == user.id,
                Period.version_id == version.id,
                Period.starts_at == bounds.start,
                Period.ends_at == bounds.end,
            )
        )
        if spec and bounds.start
        else None
    )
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


@app.get("/api/users")
def users(actor=ReaderOnly):
    with transaction() as db:
        return user_views(db, utcnow())


@app.get("/api/users/{user_id}/history")
def history(user_id: int, actor=ReaderOnly):
    with transaction() as db:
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


@app.post("/api/users/{user_id}/reconcile")
def retry(user_id: int, actor=Depends(require_permission("enforcement.reconcile"))):
    with transaction() as db:
        lock_user(db, user_id)
        evaluate(db, user_id)
        state = db.get(EnforcementState, user_id)
        if not state:
            raise HTTPException(422, "Assign a policy first")
        state.generation += 1
        state.status = "pending"
        enqueue(
            db,
            "enforce",
            f"enforce:{user_id}:{state.generation}",
            {"user_id": user_id, "generation": state.generation},
        )
        audit(db, actor, "enforcement.retry", f"user:{user_id}", after={"generation": state.generation})
        return {"generation": state.generation}


@app.post("/api/users/{user_id}/reset-usage")
def reset_subscriber_usage(
    user_id: int, body: ResetUsageInput, actor=Depends(require_permission("usage.reset"))
):
    with transaction() as db:
        user = lock_active_subscriber(db, user_id)
        reset = reset_usage(db, user_id, body, actor)
        return {
            "reset_id": reset.id,
            "effective_at": reset.effective_at,
            "period_id": reset.new_period_id,
            "user": user_view(db, user, utcnow()),
        }


@app.post("/api/mock/accounting", status_code=202)
def mock_accounting(body: Measurement, actor=Depends(require_permission("accounting.submit"))):
    if settings().accounting_source != "mock":
        raise HTTPException(409, "Mock accounting is disabled")
    body.counters()
    if body.observed_at > utcnow():
        raise HTTPException(422, "Future accounting timestamps are not accepted")
    with transaction() as db:
        user = db.scalar(select(User).where(User.username == body.username))
        if user and user.archived_at:
            raise HTTPException(409, "Add this subscriber again before submitting mock usage")
        if not user:
            plan = default_view(db)
            if not plan["configured"] or not plan["spec"]["enabled"]:
                raise HTTPException(
                    422, "Create this accounting user first or configure an enabled default plan"
                )
        db.add(Inbox(record=body.model_dump(mode="json")))
        audit(db, actor, "mock.accounting", f"record:{body.record_id}", after={"username": body.username})
    return {"status": "queued", "source": "mock"}


def status_view(db):
    return {
        "ise_mode": settings().ise_mode,
        "ise_live_adapter": settings().ise_live_adapter,
        "enforcement_adapter": settings().enforcement_adapter,
        "accounting_source": settings().accounting_source,
        "accounting_poll_seconds": settings().accounting_poll_seconds,
        "live_adapter_selected": settings().ise_mode == "live",
        "jobs": [
            {"kind": kind, "status": status, "count": count}
            for kind, status, count in db.execute(
                select(Job.kind, Job.status, func.count()).group_by(Job.kind, Job.status)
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
            {"kind": j.kind, "error": j.last_error, "attempts": j.attempts}
            for j in db.scalars(
                select(Job).where(Job.last_error.is_not(None)).order_by(Job.id.desc()).limit(20)
            )
        ],
    }


@app.get("/api/status")
def status(actor=ReaderOnly):
    with transaction() as db:
        return status_view(db)


def audit_views(db, include_accounts=True):
    query = select(Audit)
    if not include_accounts:
        query = query.where(~Audit.action.startswith("account."), ~Audit.action.startswith("admin."))
    user_names = dict(db.execute(select(User.id, User.username)).all())
    policy_names = dict(db.execute(select(Policy.id, Policy.name)).all())

    def label(entity):
        kind, _, key = entity.partition(":")
        if key.isdigit():
            return {"user": user_names, "policy": policy_names}.get(kind, {}).get(int(key), entity)
        return "Default quota plan" if entity == "default-plan" else entity

    return [
        {
            "id": a.id,
            "actor": a.actor,
            "action": a.action,
            "entity": a.entity,
            "entity_label": label(a.entity),
            "before": a.before,
            "after": a.after,
            "created_at": a.created_at,
        }
        for a in db.scalars(query.order_by(Audit.id.desc()).limit(100))
    ]


@app.get("/api/audit")
def audit_history(request: Request, actor=ReaderOnly):
    with transaction() as db:
        return audit_views(db, include_accounts=request.state.principal.role == "admin")
