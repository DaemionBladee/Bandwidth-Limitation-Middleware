"""Quota plans, default selection, and Cisco ISE policy catalog endpoints."""

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from httpx import HTTPStatusError
from sqlalchemy import func, select

from bandwidth.audit import record_audit
from bandwidth.auth import require_permission, require_reader
from bandwidth.config import CISCO_ISE_ANC, settings
from bandwidth.dashboard_views import policy_views
from bandwidth.db import transaction, utcnow
from bandwidth.defaults import default_view, lock_default
from bandwidth.engine import (
    current_or_scheduled_assignments,
    effective_assignment,
    evaluate,
    policy_versions,
)
from bandwidth.ise import ISEError
from bandwidth.ise_anc import ANCISE, READ_ERRORS
from bandwidth.models import Assignment, EnforcementState, Policy, PolicyVersion, User
from bandwidth.schemas import DefaultPlanEdit, DefaultPlanInput, PolicyEdit, PolicySpec

router = APIRouter()


def require_policy_version(db, policy_id):
    version = db.scalar(policy_versions(policy_id).limit(1))
    if not version:
        raise HTTPException(404, "Policy not found")
    return version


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
            current_or_scheduled_assignments(now).where(
                Assignment.user_id == user_id, PolicyVersion.policy_id == policy.id
            )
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


@router.get("/api/policies")
def policies(actor=Depends(require_reader)):
    with transaction() as db:
        return policy_views(db, utcnow())


def anc_library_adapter():
    try:
        return ANCISE()
    except ISEError as exc:
        raise HTTPException(503, str(exc)) from None
    except ValueError:
        raise HTTPException(503, "Invalid Cisco ISE connection configuration") from None


@router.get("/api/anc-policies")
def anc_policies(actor=Depends(require_reader)):
    if settings().ise_live_adapter != CISCO_ISE_ANC:
        raise HTTPException(404, "Cisco ISE ANC is not configured")
    adapter = anc_library_adapter()
    try:
        with adapter.client() as client:
            return {"policies": adapter.policy_catalog(client)}
    except HTTPStatusError as exc:
        raise HTTPException(
            502, f"Cisco ISE policy lookup returned HTTP {exc.response.status_code}"
        ) from None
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
        raise HTTPException(
            502, f"Cisco ISE policy lookup returned HTTP {exc.response.status_code}"
        ) from None
    except ISEError as exc:
        raise HTTPException(422, str(exc)) from None
    except READ_ERRORS:
        raise HTTPException(502, "Could not verify the selected Cisco ISE ANC policy") from None


def add_policy(db, spec):
    policy = Policy(name=spec.name)
    db.add(policy)
    db.flush()
    version = PolicyVersion(policy_id=policy.id, revision=1, spec=spec.model_dump(mode="json"))
    db.add(version)
    return policy, version


@router.post("/api/policies", status_code=201)
def create_policy(spec: PolicySpec, actor=Depends(require_permission("policies.create"))):
    validate_plan_anc(spec)
    with transaction() as db:
        policy, version = add_policy(db, spec)
        record_audit(db, actor, "policy.create", f"policy:{policy.id}", after=version.spec)
        return {"id": policy.id, "revision": version.revision}


@router.get("/api/default-plan")
def get_default_plan(actor=Depends(require_reader)):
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
        require_policy_version(db, policy.id)
    elif create:
        validate_plan_anc(body.spec)
        policy, _ = add_policy(db, body.spec)
    else:
        policy = lock_library_policy(db, row.policy_id)
        _, affected_users = update_policy_spec(db, policy, require_policy_version(db, policy.id), body.spec)
    row.policy_id, row.revision = policy.id, row.revision + 1
    db.flush()
    after = default_view(db)
    record_audit(
        db,
        actor,
        "default_plan.create" if create else "default_plan.edit",
        "default-plan",
        before,
        {**after, "affected_users": affected_users} if affected_users else after,
    )
    return after


@router.post("/api/default-plan", status_code=201)
def create_default_plan(body: DefaultPlanInput, actor=Depends(require_permission("default_plan.create"))):
    with transaction() as db:
        return save_default(db, body, actor, create=True)


@router.put("/api/default-plan")
def update_default_plan(body: DefaultPlanEdit, actor=Depends(require_permission("default_plan.update"))):
    with transaction() as db:
        return save_default(db, body, actor)


@router.delete("/api/default-plan")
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
        record_audit(db, actor, "default_plan.delete", "default-plan", before, after)
        return after


@router.put("/api/policies/{policy_id}")
def edit_policy(policy_id: int, body: PolicyEdit, actor=Depends(require_permission("policies.update"))):
    with transaction() as db:
        default = lock_default(db)
        policy = lock_library_policy(db, policy_id)
        old = require_policy_version(db, policy_id)
        if body.expected_revision != old.revision:
            raise HTTPException(409, "Policy revision changed; reload before editing")
        new, ids = update_policy_spec(db, policy, old, body.spec)
        if default.policy_id == policy_id:
            default.revision += 1
        record_audit(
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
        current_or_scheduled_assignments(now).where(
            Assignment.user_id == user_id, PolicyVersion.policy_id == policy_id
        )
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


@router.delete("/api/policies/{policy_id}", status_code=204)
def remove_policy(
    policy_id: int,
    request: Request,
    expected_revision: int = Query(ge=1),
    actor=Depends(require_permission("policies.delete")),
):
    with transaction() as db:
        default = lock_default(db)
        policy = lock_library_policy(db, policy_id)
        version = require_policy_version(db, policy_id)
        if version.revision != expected_revision:
            raise HTTPException(409, "The policy changed. Review the latest version before removing it.")
        if default.policy_id == policy_id:
            raise HTTPException(
                409, "Choose another default plan or remove the default before removing this policy."
            )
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
        ids = db.scalars(
            select(User.id).where(User.id.in_(affected)).order_by(User.id).with_for_update()
        ).all()
        if ids and "assignments.update" not in request.state.principal.permissions:
            raise HTTPException(
                403, "Removing this policy also requires permission to change subscriber assignments."
            )
        now = utcnow()
        policy.archived_at = now
        for user_id in ids:
            retire_policy_assignments(db, user_id, policy_id, now)
        record_audit(
            db,
            actor,
            "policy.delete",
            f"policy:{policy_id}",
            before=version.spec,
            after={"affected_users": ids},
        )
