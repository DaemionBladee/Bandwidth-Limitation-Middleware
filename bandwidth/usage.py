"""Attribute counter deltas to quota windows without duplicating bytes at a boundary."""

from sqlalchemy import BigInteger, Numeric, case, cast, extract, func, select

from bandwidth.models import AccountingRecord


def attributed_bytes(amount, observed_at, interval_start, start, end):
    # RADIUS tells us the interval total. Estimate usage at a boundary by elapsed time.
    # Subtract two truncated cumulative allocations so adjacent windows sum to the exact total.
    duration = extract("epoch", observed_at - interval_start)

    def through(boundary):
        elapsed = extract("epoch", func.least(func.greatest(boundary, interval_start), observed_at) - interval_start)
        return func.div(cast(amount, Numeric) * elapsed, func.nullif(duration, 0))

    return cast(
        case(
            (interval_start < observed_at, through(end) - through(start)),
            ((observed_at >= start) & (observed_at < end), amount),
            else_=0,
        ),
        BigInteger,
    )


def window_usage(db, user_id, start, end):
    record = AccountingRecord

    def total(amount, since):
        return func.coalesce(func.sum(attributed_bytes(amount, record.observed_at, since, start, end)), 0)

    return db.execute(
        select(
            total(record.upload_bytes, record.upload_since),
            total(record.download_bytes, record.download_since),
        ).where(
            record.user_id == user_id,
            record.observed_at >= start,
            (record.observed_at < end) | (record.upload_since < end) | (record.download_since < end),
        )
    ).one()
