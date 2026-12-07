"""Source adapters and a transactional, idempotent accounting ledger."""

import hashlib
import json
import logging
import os
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from pydantic import ValidationError
from sqlalchemy import DateTime, literal, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert

from bandwidth.config import (
    CISCO_ISE_ACCOUNTING,
    CISCO_ISE_ANC,
    ISE_ENDPOINTS_CHECKPOINT,
    settings,
)
from bandwidth.db import utcnow
from bandwidth.defaults import discover
from bandwidth.engine import (
    effective_assignment,
    ensure_period,
    evaluate,
    lock_user,
    quota_window,
)
from bandwidth.ise_accounting import decode_envelope
from bandwidth.models import (
    AccountingRecord,
    Checkpoint,
    Inbox,
    Period,
    PolicyVersion,
    User,
)
from bandwidth.schemas import Measurement, PolicySpec
from bandwidth.usage import attributed_bytes

log = logging.getLogger(__name__)
FILE_CHANGED = "Accounting file rotated/truncated; retain the old file and reconcile checkpoint"


class AccountingSource(Protocol):
    name: str

    def fetch(self, db, cursor: dict, limit: int) -> tuple[list[Measurement], dict, bool]: ...


class MockAccounting:
    name = "mock"

    def fetch(self, db, cursor, limit):
        rows = db.scalars(
            select(Inbox).where(Inbox.id > cursor.get("id", 0)).order_by(Inbox.id).limit(limit)
        ).all()
        checkpoint = {**cursor, "id": rows[-1].id if rows else cursor.get("id", 0)}
        records = []
        for row in rows:
            try:
                records.append(Measurement.model_validate(row.record))
            except ValidationError:
                # Keep older invalid rows for inspection and let later records proceed.
                checkpoint["rejected_lines"] = checkpoint.get("rejected_lines", 0) + 1
        return records, checkpoint, len(rows) == limit


def radius_measurement(raw, *, require_counters=True):
    """NAS input = subscriber upload, NAS output = subscriber download; explicit event ID is required."""
    start = raw.get("Acct-Status-Type") in ("Start", 1, "1")

    def counter(name):
        # Start commonly has no counters. It can still discover the subscriber
        # immediately; missing interim/stop counters must never invent a reset.
        if name not in raw and not start and require_counters:
            raise ValueError(f"RADIUS accounting measurement is missing {name}")
        return int(raw.get(name, 0))

    return Measurement(
        record_id=raw["record_id"],
        username=raw["User-Name"],
        session_id=raw.get("Acct-Unique-Session-Id") or raw["Acct-Session-Id"],
        observed_at=datetime.fromtimestamp(raw["Event-Timestamp"], UTC),
        kind="cumulative",
        upload=counter("Acct-Input-Octets") + (int(raw.get("Acct-Input-Gigawords", 0)) << 32),
        download=counter("Acct-Output-Octets") + (int(raw.get("Acct-Output-Gigawords", 0)) << 32),
        session_details=raw.get("session_details"),
    )


class RejectedEnvelope(Exception):
    pass


def checkpoint_sample(stream, offset):
    """Fingerprint the first and last blocks of the processed file prefix."""
    head_size = min(4096, offset)
    tail_size = min(4096, offset - head_size)
    stream.seek(0)
    head = stream.read(head_size)
    stream.seek(offset - tail_size)
    tail = stream.read(tail_size)
    if len(head) != head_size or len(tail) != tail_size:
        raise ValueError(FILE_CHANGED)
    return hashlib.sha256(head + tail).hexdigest()


class JSONLAccounting:
    max_line_bytes = 65536
    allow_device_change = False

    def __init__(self, path, radius=False):
        self.path = Path(path)
        self.radius = radius
        self.name = "radius-jsonl" if radius else "jsonl"

    def fetch(self, db, cursor, limit):
        # Cursor and ingestion commit together. Refuse replacement or truncation.
        with self.path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            identity = f"{stat.st_dev}:{stat.st_ino}"
            old_identity = cursor.get("identity", "")
            offset = cursor.get("offset", 0)
            if stat.st_size < offset:
                raise ValueError(FILE_CHANGED)

            if cursor and old_identity != identity:
                if not self.allow_device_change or not isinstance(old_identity, str):
                    raise ValueError(FILE_CHANGED)
                device, _, inode = old_identity.partition(":")
                if not device.isdecimal() or inode != str(stat.st_ino):
                    raise ValueError(FILE_CHANGED)
                if "sample_sha256" not in cursor:
                    # A legacy checkpoint has no content proof. Replay the capture
                    # through event deduplication rather than reusing its byte offset.
                    log.info("Replaying Cisco ISE capture after filesystem device number changed")
                    cursor, offset = {}, 0

            expected = cursor.get("sample_sha256")
            if expected is not None and expected != checkpoint_sample(stream, offset):
                raise ValueError(FILE_CHANGED)
            stream.seek(offset)
            records = []
            checkpoint = deepcopy(cursor)
            checkpoint["identity"] = identity
            batch_full = True
            for _ in range(limit):
                position = stream.tell()
                line = stream.readline(self.max_line_bytes + 1)
                if len(line) > self.max_line_bytes:
                    raise ValueError("Accounting line exceeds the source line-size limit")
                if not line or not line.endswith(b"\n"):
                    stream.seek(position)
                    batch_full = False
                    break
                checkpoint["offset"] = position
                try:
                    record = self.read_record(line, checkpoint)
                except RejectedEnvelope:
                    checkpoint["rejected_lines"] = checkpoint.get("rejected_lines", 0) + 1
                    log.warning("Rejected rsyslog accounting envelope at byte %d", position)
                    continue
                if record is not None:
                    records.append(record)
            checkpoint["offset"] = stream.tell()
            if self.allow_device_change:
                if expected is None or checkpoint["offset"] != offset:
                    expected = checkpoint_sample(stream, checkpoint["offset"])
                checkpoint["sample_sha256"] = expected
            return records, checkpoint, batch_full

    def read_record(self, line, checkpoint):
        record = self.parse_line(line)
        if record is None:
            raise RejectedEnvelope
        return record

    def parse_line(self, line):
        raw = json.loads(line)
        return radius_measurement(raw) if self.radius else Measurement.model_validate(raw)


class RsyslogAccounting(JSONLAccounting):
    def __init__(self, path):
        super().__init__(path)
        self.name = "rsyslog-radius-jsonl"

    def parse_line(self, line) -> Measurement | None:
        # The collector JSON-escapes the syslog message so each delivery occupies one line.
        # Keep the original envelope on disk and skip invalid deliveries without logging identities.
        try:
            raw = json.loads(json.loads(line)["message"])
            if raw["Acct-Status-Type"] not in ("Start", "Interim-Update", "Stop"):
                return None
            if type(raw["Event-Timestamp"]) is not int:
                return None
            for direction in ("Input", "Output"):
                for counter in ("Octets", "Gigawords"):
                    value = raw.get(f"Acct-{direction}-{counter}", 0)
                    if type(value) is not int or not 0 <= value < 2**32:
                        return None
            record = radius_measurement(raw)
            return record if record.observed_at <= utcnow() else None
        except (KeyError, TypeError, ValueError, OverflowError, OSError, RecursionError):
            return None


class CiscoISEAccounting(JSONLAccounting):
    # The raw syslog collector accepts 64 KiB messages before JSON escaping.
    max_line_bytes = 512 * 1024
    allow_device_change = True
    require_counters = True

    def __init__(self, path):
        super().__init__(path)
        self.name = CISCO_ISE_ACCOUNTING
        config = settings()
        self.allowed_nas = None
        if config.ise_live_adapter == CISCO_ISE_ANC:
            from bandwidth.ise import ISEError
            from bandwidth.ise_anc import load_anc_contract

            try:
                self.allowed_nas = {str(ip) for ip in load_anc_contract(config.ise_contract_file).nas_ips}
            except ISEError as exc:
                raise ValueError(str(exc)) from None

    def read_record(self, line, checkpoint):
        try:
            raw = decode_envelope(json.loads(line), checkpoint)
            if raw is None:
                return None
            if self.allowed_nas is not None and self.allowed_nas.isdisjoint(raw["session_details"]["nas_addresses"]):
                checkpoint["out_of_scope"] = checkpoint.get("out_of_scope", 0) + 1
                return None
            record = radius_measurement(raw, require_counters=self.require_counters)
            if record.observed_at <= utcnow():
                return record
        except (KeyError, TypeError, ValueError, OverflowError, OSError, RecursionError):
            raise RejectedEnvelope from None
        raise RejectedEnvelope


def cutover_ise_capture(db, previous_file):
    config = settings()
    if config.accounting_source != CISCO_ISE_ACCOUNTING or not config.accounting_file:
        raise ValueError("Configure ACCOUNTING_SOURCE=cisco-ise-jsonl and ACCOUNTING_FILE for the replacement capture")
    previous = CiscoISEAccounting(previous_file)
    active_path = Path(config.accounting_file)
    if not previous.path.is_file() or not active_path.is_file():
        raise ValueError("The retained capture and configured replacement must both be files")
    old_stat, new_stat = previous.path.stat(), active_path.stat()
    if (old_stat.st_dev, old_stat.st_ino) == (new_stat.st_dev, new_stat.st_ino):
        raise ValueError("Choose a replacement capture with a different inode")

    sources = (CISCO_ISE_ACCOUNTING, ISE_ENDPOINTS_CHECKPOINT)
    checkpoints = db.scalars(
        select(Checkpoint).where(Checkpoint.source.in_(sources)).order_by(Checkpoint.source).with_for_update()
    ).all()
    if len(checkpoints) != len(sources):
        raise ValueError("Both readers must finish the retained capture before switching files")

    for checkpoint in checkpoints:
        if checkpoint.cursor.get("offset") != old_stat.st_size:
            raise ValueError(f"Finish reading the retained capture for {checkpoint.source} before switching files")
        # Verify the old checkpoint against its inode and sampled content before advancing either reader.
        _, verified, _ = previous.fetch(db, checkpoint.cursor, 1)
        if verified["identity"] != f"{old_stat.st_dev}:{old_stat.st_ino}" or verified["offset"] != old_stat.st_size:
            raise ValueError(f"Could not verify the retained capture for {checkpoint.source}")
        pending = verified.get("pending_segments", {})
        for message in pending.values():
            message["offset"] -= old_stat.st_size
        checkpoint.cursor = {
            **verified,
            "identity": f"{new_stat.st_dev}:{new_stat.st_ino}",
            "offset": 0,
            "sample_sha256": hashlib.sha256(b"").hexdigest(),
        }
    after = previous.path.stat()
    if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
        old_stat.st_dev, old_stat.st_ino, old_stat.st_size, old_stat.st_mtime_ns
    ):
        raise ValueError("The retained capture changed during verification. Stop the collector before switching.")


def source_adapter() -> AccountingSource:
    config = settings()
    if config.accounting_source == "mock":
        return MockAccounting()
    if config.accounting_source in ("jsonl", "radius-jsonl") and config.accounting_file:
        return JSONLAccounting(config.accounting_file, config.accounting_source == "radius-jsonl")
    if config.accounting_source == "rsyslog-radius-jsonl" and config.accounting_file:
        return RsyslogAccounting(config.accounting_file)
    if config.accounting_source == CISCO_ISE_ACCOUNTING and config.accounting_file:
        return CiscoISEAccounting(config.accounting_file)
    raise ValueError(
        "Configure ACCOUNTING_SOURCE=mock, jsonl, radius-jsonl, rsyslog-radius-jsonl, or cisco-ise-jsonl"
        " and ACCOUNTING_FILE for a file source"
    )


def set_deltas(record, previous):
    if previous is None:
        record.upload_bytes, record.download_bytes = record.upload_counter, record.download_counter
        record.upload_since = record.download_since = None
        return
    since = previous.observed_at if previous.observed_at < record.observed_at else None
    for direction in ("upload", "download"):
        counter = f"{direction}_counter"
        value = getattr(record, counter)
        prior = getattr(previous, counter)
        # A counter decrease has an unknown restart time. Charge it at the report timestamp.
        setattr(record, f"{direction}_bytes", value - prior if value >= prior else value)
        setattr(record, f"{direction}_since", since if value >= prior else None)


def adjust_periods(db, record, sign=1):
    if not record.upload_bytes and not record.download_bytes:
        return
    # Update all overlapping quota views, including retained periods affected by a late sample.
    earliest = min(
        record.upload_since or record.observed_at,
        record.download_since or record.observed_at,
    )
    stamp = literal(record.observed_at, type_=DateTime(timezone=True))

    def allocated(value, since):
        interval_start = literal(since, type_=DateTime(timezone=True))
        return sign * attributed_bytes(value, stamp, interval_start, Period.starts_at, Period.ends_at)

    db.execute(
        update(Period)
        .where(
            Period.user_id == record.user_id,
            Period.starts_at <= record.observed_at,
            Period.ends_at > earliest,
        )
        .values(
            upload_bytes=Period.upload_bytes + allocated(record.upload_bytes, record.upload_since),
            download_bytes=Period.download_bytes + allocated(record.download_bytes, record.download_since),
        )
        .execution_options(synchronize_session="fetch")
    )


def ingest_record(db, source, measurement: Measurement, now=None):
    now = now or utcnow()
    if measurement.observed_at > now:
        raise ValueError("Future accounting timestamps are not accepted")
    up, down = measurement.counters()
    canonical = measurement.model_dump(mode="json", exclude={"session_details"})
    canonical.update(
        upload=up,
        download=down,
        unit="bytes",
        observed_at=measurement.observed_at.astimezone(UTC).isoformat(),
    )
    fingerprint = hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()
    user = db.scalar(select(User).where(User.username == measurement.username))
    if not user:
        discover(db, [measurement], source, now)
        user = db.scalar(select(User).where(User.username == measurement.username))
    lock_user(db, user.id)
    existing = db.scalar(
        select(AccountingRecord).where(
            AccountingRecord.source == source,
            AccountingRecord.external_id == measurement.record_id,
        )
    )
    if existing:
        if existing.fingerprint != fingerprint:
            raise ValueError("Accounting record ID reused with different content")
        return False
    previous = successor = None
    if measurement.kind == "cumulative":
        base = select(AccountingRecord).where(
            AccountingRecord.user_id == user.id,
            AccountingRecord.source == source,
            AccountingRecord.session_id == measurement.session_id,
            AccountingRecord.kind == "cumulative",
        )
        key = tuple_(AccountingRecord.observed_at, AccountingRecord.external_id)
        position = (measurement.observed_at, measurement.record_id)
        previous = db.scalar(
            base.where(key < position)
            .order_by(AccountingRecord.observed_at.desc(), AccountingRecord.external_id.desc())
            .limit(1)
        )
        successor = db.scalar(
            base.where(key > position)
            .order_by(AccountingRecord.observed_at, AccountingRecord.external_id)
            .limit(1)
        )
    record = AccountingRecord(
        source=source,
        external_id=measurement.record_id,
        user_id=user.id,
        session_id=measurement.session_id,
        kind=measurement.kind,
        observed_at=measurement.observed_at,
        upload_counter=up,
        download_counter=down,
        fingerprint=fingerprint,
        session_details=measurement.session_details.model_dump() if measurement.session_details else None,
    )
    set_deltas(record, previous)
    adjust_periods(db, record)
    db.add(record)
    if successor:
        adjust_periods(db, successor, -1)
        set_deltas(successor, record)
        adjust_periods(db, successor)
    db.flush()
    # Materialize the historic effective period even if no scheduler was running then.
    assignment = effective_assignment(db, user.id, measurement.observed_at)
    if assignment:
        version = db.get(PolicyVersion, assignment.version_id)
        ensure_period(
            db,
            user.id,
            version,
            quota_window(
                db, user.id, PolicySpec.model_validate(version.spec), assignment, measurement.observed_at
            ),
        )
    evaluate(db, user.id, now)
    return True


def ingest_batch(db, adapter=None, limit=250):
    adapter = adapter or source_adapter()
    db.execute(insert(Checkpoint).values(source=adapter.name, cursor={}).on_conflict_do_nothing())
    checkpoint = db.scalar(select(Checkpoint).where(Checkpoint.source == adapter.name).with_for_update())
    records, cursor, batch_full = adapter.fetch(db, checkpoint.cursor, limit)
    discover(db, records, adapter.name, utcnow())
    count = sum(ingest_record(db, adapter.name, record) for record in records)
    checkpoint.cursor, checkpoint.updated_at = cursor, utcnow()
    return count, batch_full
