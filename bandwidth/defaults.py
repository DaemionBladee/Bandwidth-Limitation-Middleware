"""Default plan selection and automatic provisioning in the caller's transaction."""

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from bandwidth.config import CISCO_ISE_ACCOUNTING
from bandwidth.engine import assign
from bandwidth.models import AccountingRecord, Assignment, Audit, DefaultPlan, Policy, PolicyVersion, User
from bandwidth.schemas import PolicySpec, UserCreate


def lock_default(db, shared=False):
    # A permanent singleton, seeded by the migration. Removal clears its pointer;
    # the increasing revision and lock remain to reject stale confirmations.
    return db.scalar(select(DefaultPlan).where(DefaultPlan.id == 1).with_for_update(read=shared))


def latest(db, policy_id):
    return db.scalar(
        select(PolicyVersion)
        .where(PolicyVersion.policy_id == policy_id)
        .order_by(PolicyVersion.revision.desc())
        .limit(1)
    )


def default_view(db):
    row = db.get(DefaultPlan, 1)
    version = latest(db, row.policy_id) if row and row.policy_id else None
    return {
        "configured": version is not None,
        "revision": row.revision if row else 0,
        "policy_id": row.policy_id if row else None,
        "policy_revision": version.revision if version else None,
        "spec": version.spec if version else None,
    }


def provisioning_version(db):
    row = lock_default(db, shared=True)
    if not row or not row.policy_id:
        return None
    # All policy editors take the default lock first, then policy, then user.
    db.scalar(select(Policy).where(Policy.id == row.policy_id).with_for_update(read=True))
    version = latest(db, row.policy_id)
    return version if version.spec["enabled"] else None


def assign_default(db, user, actor, version, at):
    spec = PolicySpec.model_validate(version.spec)
    assign(db, user.id, version.id, True, "immediate", at)
    db.add(
        Audit(
            actor=actor,
            action="assignment.default",
            entity=f"user:{user.id}",
            after={
                "username": user.username,
                "policy_id": version.policy_id,
                "policy_name": spec.name,
                "quota_bytes": spec.quota_bytes,
                "effective_from": at.isoformat(),
            },
        )
    )


def register(db, username, actor, at, version=None, discovered=False):
    username = UserCreate(username=username).username
    user_id = db.scalar(
        insert(User)
        .values(username=username, manually_added=not discovered)
        .on_conflict_do_nothing(index_elements=["username"])
        .returning(User.id)
    )
    action = "user.discover" if discovered else "user.create"
    if user_id is None:
        query = select(User).where(User.username == username)
        user = db.scalar(query if discovered else query.with_for_update())
        if discovered or user.archived_at is None:
            return user, False
        user.archived_at = None
        action = "user.restore"
    else:
        user = db.get(User, user_id)
    db.add(
        Audit(
            actor=actor,
            action=action,
            entity=f"user:{user.id}",
            after={"username": username},
        )
    )
    if version:
        assign_default(db, user, actor, version, at)
    return user, True


def discover(db, measurements, source, now):
    version = provisioning_version(db)
    names = {r.username for r in measurements}
    existing = set(db.scalars(select(User.username).where(User.username.in_(names))))
    missing = names - existing
    if missing and not version and source != CISCO_ISE_ACCOUNTING:
        raise ValueError(
            f"Accounting user is not registered: {sorted(missing)[0]}; configure an enabled default plan or register the user"
        )
    first_seen = {}
    for row in measurements:
        if row.observed_at > now:
            raise ValueError("Future accounting timestamps are not accepted")
        first_seen[row.username] = min(first_seen.get(row.username, row.observed_at), row.observed_at)
    actor = f"accounting:{source}"
    for username in sorted(missing):
        register(db, username, actor, first_seen[username], version, discovered=True)

    # Acquire batch user locks in the same order as policy edits and reconciliation.
    users = db.scalars(
        select(User).where(User.username.in_(names)).order_by(User.id).with_for_update()
    ).all()
    if not version or source != CISCO_ISE_ACCOUNTING:
        return

    # Check assignments with the user locked. A disabled or scheduled assignment
    # is still a deliberate plan choice.
    configured = set(
        db.scalars(
            select(Assignment.user_id).where(
                Assignment.user_id.in_([user.id for user in users]),
                Assignment.cancelled.is_(False),
                (Assignment.effective_until.is_(None)) | (Assignment.effective_until > now),
            )
        )
    )
    unassigned = {user.username for user in users if user.archived_at is None and user.id not in configured}
    if not unassigned:
        return

    candidates = [row for row in measurements if row.username in unassigned]
    imported = set(
        db.scalars(
            select(AccountingRecord.external_id).where(
                AccountingRecord.source == source,
                AccountingRecord.external_id.in_([row.record_id for row in candidates]),
            )
        )
    )
    # A replayed accounting event does not enroll an offline subscriber.
    reporting = {row.username for row in candidates if row.record_id not in imported}
    for user in users:
        if user.username in reporting:
            assign_default(db, user, actor, version, now)
