from datetime import timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from bandwidth.accounts import (
    account_view,
    account_views,
    create_account,
    manage_account,
)
from bandwidth.audit import audit_views, record_audit
from bandwidth.auth import (
    COOKIE,
    confirm_admin_password,
    digest,
    login,
    require_admin,
    require_permission,
    require_reader,
)
from bandwidth.config import CISCO_ISE_ACCOUNTING, ISE_ENDPOINTS_CHECKPOINT, settings
from bandwidth.dashboard import TIMEZONES, dashboard_snapshot, event_response
from bandwidth.dashboard_views import (
    status_view,
    subscriber_history,
    user_view,
    user_views,
)
from bandwidth.db import transaction, utcnow
from bandwidth.defaults import default_view, provisioning_version, register
from bandwidth.engine import (
    UsageResetConflict,
    assign,
    current_or_scheduled_assignments,
    evaluate,
    lock_user,
    reset_usage,
)
from bandwidth.models import (
    Admin,
    AdminSession,
    Assignment,
    Checkpoint,
    EnforcementState,
    Inbox,
    Job,
    User,
)
from bandwidth.policy_routes import lock_library_policy, require_policy_version
from bandwidth.policy_routes import router as policy_router
from bandwidth.queue import enqueue_enforcement
from bandwidth.schemas import (
    AccountCreate,
    AccountDelete,
    AccountEdit,
    AdminCreate,
    AssignmentInput,
    LoginInput,
    Measurement,
    ResetUsageInput,
    UserCreate,
)

app = FastAPI(title="Bandwidth Engine", version="0.1.0", docs_url=None, redoc_url=None, openapi_url=None)
static = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=static), name="static")
app.include_router(policy_router)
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
        record_audit(db, actor, "user.delete", f"user:{user_id}", before={"username": user.username})


@app.put("/api/users/{user_id}/assignment")
def assignment(user_id: int, body: AssignmentInput, actor=Depends(require_permission("assignments.update"))):
    with transaction() as db:
        # Lock policy before user, consistently with policy edits.
        lock_library_policy(db, body.policy_id)
        lock_active_subscriber(db, user_id)
        row = assign(db, user_id, require_policy_version(db, body.policy_id).id, body.enabled, body.application)
        record_audit(
            db,
            actor,
            "assignment.change",
            f"user:{user_id}",
            after={**body.model_dump(), "effective_from": row.effective_from.isoformat()},
        )
        return {"id": row.id, "effective_from": row.effective_from}


@app.get("/api/users")
def users(actor=ReaderOnly):
    with transaction() as db:
        return user_views(db, utcnow())


@app.get("/api/users/{user_id}/history")
def history(user_id: int, actor=ReaderOnly):
    with transaction() as db:
        return subscriber_history(db, user_id)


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
        enqueue_enforcement(db, user_id, state.generation)
        record_audit(db, actor, "enforcement.retry", f"user:{user_id}", after={"generation": state.generation})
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
        # The reader advances by inbox ID. Serialize writes so IDs become visible in order.
        db.execute(text("LOCK TABLE mock_accounting_inbox IN SHARE ROW EXCLUSIVE MODE"))
        db.add(Inbox(record=body.model_dump(mode="json")))
        record_audit(db, actor, "mock.accounting", f"record:{body.record_id}", after={"username": body.username})
    return {"status": "queued", "source": "mock"}


@app.get("/api/status")
def status(actor=ReaderOnly):
    with transaction() as db:
        return status_view(db)


@app.post("/api/status/worker-errors/clear")
def clear_worker_errors(actor=AdminOnly):
    cleared_at = utcnow()
    with transaction() as db:
        result = db.execute(
            update(Job)
            .where(
                Job.last_error.is_not(None),
                Job.last_error_dismissed.is_(False),
                (Job.last_error_at.is_(None)) | (Job.last_error_at <= cleared_at),
            )
            .values(last_error_dismissed=True)
        )
        if result.rowcount:
            record_audit(db, actor, "worker.errors.clear", "worker-log", after={"cleared_entries": result.rowcount})
        return {"cleared": result.rowcount}


@app.get("/api/audit")
def audit_history(request: Request, actor=ReaderOnly):
    with transaction() as db:
        return audit_views(db, include_accounts=request.state.principal.role == "admin")
