"""Consistent dashboard snapshots and cross-process PostgreSQL event delivery."""

import json
import logging
from datetime import UTC, datetime, time, timedelta
from functools import partial
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import anyio
import psycopg
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select, text, true

from bandwidth.accounts import account_views
from bandwidth.auth import authenticate
from bandwidth.config import CISCO_ISE_ACCOUNTING, settings
from bandwidth.db import engine, transaction, utcnow
from bandwidth.defaults import default_view
from bandwidth.models import AccountingRecord, ISEEndpointSession, User
from bandwidth.permissions import PERMISSION_OPTIONS

log = logging.getLogger(__name__)
TIMEZONES = sorted(available_timezones() - {"localtime", "Factory"})


def validate_timezone(name):
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("Select a valid IANA timezone") from exc


def connected_endpoints(db, now):
    config = settings()
    timeout = config.ise_endpoint_timeout_minutes
    enabled = config.accounting_source == CISCO_ISE_ACCOUNTING
    endpoints = {"enabled": enabled, "timeout_minutes": timeout, "devices": []}
    if not enabled:
        return endpoints

    record = AccountingRecord
    session = ISEEndpointSession
    usage = (
        select(
            func.sum(record.upload_bytes).label("upload_bytes"),
            func.sum(record.download_bytes).label("download_bytes"),
        )
        .where(
            record.source == CISCO_ISE_ACCOUNTING,
            record.user_id == User.id,
            record.session_id == session.session_id,
            record.observed_at <= now,
        )
        .correlate(session, User)
        .lateral()
    )
    rows = db.execute(
        select(session, usage)
        .outerjoin(User, User.username == session.username)
        .join(usage, true())
        .where(
            session.observed_at > now - timedelta(minutes=timeout),
            session.observed_at <= now,
            session.session_details["status"].astext.in_(("Start", "Interim-Update")),
        )
        .order_by(session.observed_at.desc(), session.external_id.desc())
    )
    seen = set()
    for endpoint, upload, download in rows:
        details = endpoint.session_details
        mac = details.get("mac")
        key = f"mac:{mac}" if mac else f"session:{endpoint.username}:{endpoint.session_id}"
        if key in seen:
            continue
        seen.add(key)
        endpoints["devices"].append(
            {
                "key": key,
                "username": endpoint.username,
                "mac": mac,
                "ipv4": details.get("ipv4"),
                "ipv6": details.get("ipv6"),
                "upload_bytes": int(upload or 0),
                "download_bytes": int(download or 0),
                "observed_at": endpoint.observed_at,
            }
        )
    return endpoints


def dashboard_snapshot(timezone="UTC", now=None, *, principal=None):
    # Import serializers after the API has been initialized; route handlers and
    # the event stream use the same representations and authorization boundary.
    from bandwidth.api import audit_views, policy_views, status_view, user_views

    now = now or utcnow()
    zone = validate_timezone(timezone)
    first_day = now.astimezone(zone).date() - timedelta(days=6)
    first_at = datetime.combine(first_day, time(), zone).astimezone(UTC)
    local_day = func.date_trunc("day", func.timezone(timezone, AccountingRecord.observed_at))
    with transaction() as db:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        days = {
            day.date().isoformat(): (int(upload), int(download))
            for day, upload, download in db.execute(
                select(
                    local_day,
                    func.sum(AccountingRecord.upload_bytes),
                    func.sum(AccountingRecord.download_bytes),
                )
                .where(AccountingRecord.observed_at >= first_at, AccountingRecord.observed_at <= now)
                .group_by(local_day)
                .order_by(local_day)
            )
        }
        return jsonable_encoder(
            {
                "users": user_views(db, now),
                "connected_endpoints": connected_endpoints(db, now),
                "policies": policy_views(db),
                "status": status_view(db),
                "audit": audit_views(db, include_accounts=bool(principal and principal.role == "admin")),
                "default_plan": default_view(db),
                "admins": account_views(db) if principal and principal.role == "admin" else [],
                "access": principal.public() if principal else None,
                "account_permission_options": PERMISSION_OPTIONS,
                "traffic": [
                    {
                        "day": (day := first_day + timedelta(days=i)).isoformat(),
                        "upload_bytes": days.get(day.isoformat(), (0, 0))[0],
                        "download_bytes": days.get(day.isoformat(), (0, 0))[1],
                    }
                    for i in range(7)
                ],
                "timezone": timezone,
            }
        )


async def event_response(request, timezone):
    validate_timezone(timezone)
    # A dedicated LISTEN connection per active dashboard. No application pool
    # connection is held while waiting, and notifications are delivered only at commit.
    dsn = engine.url.render_as_string(hide_password=False).replace(
        "postgresql+psycopg://", "postgresql://", 1
    )
    try:
        connection = await psycopg.AsyncConnection.connect(dsn, autocommit=True, connect_timeout=5)
        await connection.execute("LISTEN bandwidth_dashboard")
    except psycopg.Error as exc:
        if "connection" in locals():
            await connection.close()
        raise HTTPException(503, "Live updates are temporarily unavailable") from exc

    async def events():
        previous = None
        try:
            yield "retry: 2500\n\n"
            while not await request.is_disconnected():
                try:
                    principal = await anyio.to_thread.run_sync(authenticate, request)
                except HTTPException:
                    yield "event: session-expired\ndata: {}\n\n"
                    return
                snapshot = await anyio.to_thread.run_sync(
                    partial(dashboard_snapshot, timezone, principal=principal)
                )
                encoded = json.dumps(snapshot, separators=(",", ":"), sort_keys=True)
                if encoded != previous:
                    yield f"event: dashboard\ndata: {encoded}\n\n"
                    previous = encoded
                else:
                    yield ": heartbeat\n\n"
                # Recheck session revocation/expiry at least every 15 seconds;
                # reconnects always receive a full snapshot, so no events are lost.
                async for _ in connection.notifies(timeout=15, stop_after=1):
                    pass
                await anyio.sleep(0.15)  # coalesce bursts from worker transactions
        except (psycopg.Error, OSError):
            log.warning("Dashboard event stream interrupted; client will reconnect")
        finally:
            with anyio.CancelScope(shield=True):
                await connection.close()

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
