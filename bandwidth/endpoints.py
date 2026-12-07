"""Track Cisco ISE session presence independently of quota accounting."""

from datetime import timedelta

from sqlalchemy import delete, tuple_
from sqlalchemy.dialects.postgresql import insert

from bandwidth.accounting import CiscoISEAccounting
from bandwidth.config import (
    CISCO_ISE_ANC,
    ISE_ENDPOINTS_CHECKPOINT,
    MAX_ISE_ENDPOINT_TIMEOUT_MINUTES,
    settings,
)
from bandwidth.db import utcnow
from bandwidth.models import Checkpoint, ISEEndpointSession


class CiscoISEPresence(CiscoISEAccounting):
    # A session can report its status even if it has no counters to charge.
    require_counters = False


def sync_endpoints(db, now, limit=1000):
    path = settings().accounting_file
    if not path:
        raise ValueError("Configure ACCOUNTING_FILE for Cisco ISE endpoint sync")

    checkpoint = db.get(Checkpoint, ISE_ENDPOINTS_CHECKPOINT, with_for_update=True)
    if checkpoint is None:
        checkpoint = Checkpoint(source=ISE_ENDPOINTS_CHECKPOINT, cursor={})
        db.add(checkpoint)
    records, cursor, batch_full = CiscoISEPresence(path).fetch(db, checkpoint.cursor, limit)

    # Retain Stops too, so a late Start or Interim-Update cannot reopen a session.
    cutoff = now - timedelta(minutes=MAX_ISE_ENDPOINT_TIMEOUT_MINUTES)
    latest = {}
    for record in records:
        if record.observed_at <= cutoff:
            continue
        key = (record.username, record.session_id)
        previous = latest.get(key)
        if previous is None or (record.observed_at, record.record_id) > (
            previous.observed_at, previous.record_id
        ):
            latest[key] = record

    session = ISEEndpointSession
    if latest:
        statement = insert(session).values(
            [
                {
                    "username": record.username,
                    "session_id": record.session_id,
                    "observed_at": record.observed_at,
                    "external_id": record.record_id,
                    "session_details": record.session_details.model_dump(),
                }
                for record in latest.values()
            ]
        )
        event = statement.excluded
        upsert = statement.on_conflict_do_update(
            index_elements=[session.username, session.session_id],
            set_={
                "observed_at": event.observed_at,
                "external_id": event.external_id,
                "session_details": event.session_details,
            },
            where=tuple_(event.observed_at, event.external_id)
            > tuple_(session.observed_at, session.external_id),
        )
        if settings().enforcement_adapter == CISCO_ISE_ANC:
            from bandwidth.ise_anc import queue_anc_reports

            changed = db.execute(upsert.returning(session.username, session.session_id))
            queue_anc_reports(db, now, [latest[key] for key in changed])
        else:
            db.execute(upsert)
    if cursor != checkpoint.cursor:
        checkpoint.cursor = cursor
        checkpoint.updated_at = utcnow()
        db.execute(delete(session).where(session.observed_at <= cutoff))
    return batch_full
