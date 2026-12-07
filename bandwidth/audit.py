"""Record changes and retrieve dashboard audit history."""

from sqlalchemy import select

from bandwidth.models import Audit, Policy, User


def record_audit(db, actor, action, entity, before=None, after=None):
    db.add(Audit(actor=actor, action=action, entity=entity, before=before, after=after))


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
