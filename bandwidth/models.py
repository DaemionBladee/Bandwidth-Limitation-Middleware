from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from bandwidth.config import CISCO_ISE_ACCOUNTING
from bandwidth.db import Base, utcnow


class Policy(Base):
    __tablename__ = "policies"
    __table_args__ = (
        Index("uq_active_policy_name", "name", unique=True, postgresql_where=text("archived_at IS NULL")),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PolicyVersion(Base):
    __tablename__ = "policy_versions"
    __table_args__ = (UniqueConstraint("policy_id", "revision"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    policy_id: Mapped[int] = mapped_column(ForeignKey("policies.id"))
    revision: Mapped[int] = mapped_column(Integer)
    spec: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DefaultPlan(Base):
    __tablename__ = "default_plan"
    __table_args__ = (CheckConstraint("id = 1"),)
    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    policy_id: Mapped[int | None] = mapped_column(ForeignKey("policies.id"))
    revision: Mapped[int] = mapped_column(Integer, default=0)


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(200), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    manually_added: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Assignment(Base):
    __tablename__ = "assignments"
    __table_args__ = (Index("ix_assignment_effective", "user_id", "effective_from"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    version_id: Mapped[int] = mapped_column(ForeignKey("policy_versions.id"))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    effective_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    effective_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fresh_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled: Mapped[bool] = mapped_column(Boolean, default=False)


class Period(Base):
    __tablename__ = "quota_periods"
    __table_args__ = (
        UniqueConstraint("user_id", "version_id", "starts_at", "ends_at"),
        CheckConstraint("upload_bytes >= 0 AND download_bytes >= 0"),
        CheckConstraint("ends_at > starts_at"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    version_id: Mapped[int] = mapped_column(ForeignKey("policy_versions.id"))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    limit_bytes: Mapped[int] = mapped_column(BigInteger)
    upload_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    download_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    @property
    def used_bytes(self):
        return self.upload_bytes + self.download_bytes


class UsageReset(Base):
    __tablename__ = "usage_resets"
    __table_args__ = (
        UniqueConstraint("user_id", "request_id"),
        UniqueConstraint("user_id", "effective_at"),
        Index("ix_usage_reset_boundary", "user_id", "effective_at"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    previous_period_id: Mapped[int] = mapped_column(ForeignKey("quota_periods.id"))
    new_period_id: Mapped[int | None] = mapped_column(ForeignKey("quota_periods.id"))
    request_id: Mapped[str] = mapped_column(String(36))
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor: Mapped[str] = mapped_column(String(200))
    reason: Mapped[str] = mapped_column(String(300))


class AccountingRecord(Base):
    __tablename__ = "accounting_records"
    __table_args__ = (
        UniqueConstraint("source", "external_id"),
        Index("ix_accounting_session", "user_id", "source", "session_id", "observed_at", "external_id"),
        Index(
            "ix_ise_accounting_observed_at",
            "observed_at",
            postgresql_where=text(f"source = '{CISCO_ISE_ACCOUNTING}'"),
        ),
        CheckConstraint("upload_bytes >= 0 AND download_bytes >= 0"),
    )
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(String(80))
    external_id: Mapped[str] = mapped_column(String(250))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    session_id: Mapped[str] = mapped_column(String(250))
    kind: Mapped[str] = mapped_column(String(20))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    upload_counter: Mapped[int] = mapped_column(BigInteger)
    download_counter: Mapped[int] = mapped_column(BigInteger)
    upload_bytes: Mapped[int] = mapped_column(BigInteger)
    download_bytes: Mapped[int] = mapped_column(BigInteger)
    upload_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    download_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fingerprint: Mapped[str] = mapped_column(String(64))
    session_details: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))


class Checkpoint(Base):
    __tablename__ = "accounting_checkpoints"
    source: Mapped[str] = mapped_column(String(80), primary_key=True)
    cursor: Mapped[dict] = mapped_column(JSONB, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ISEEndpointSession(Base):
    __tablename__ = "ise_endpoint_sessions"
    username: Mapped[str] = mapped_column(String(200), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(250), primary_key=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    external_id: Mapped[str] = mapped_column(String(250))
    session_details: Mapped[dict] = mapped_column(JSONB)


class ANCManagedEndpoint(Base):
    __tablename__ = "anc_managed_endpoints"
    __table_args__ = (Index("ix_anc_managed_user", "origin", "username"),)
    origin: Mapped[str] = mapped_column(String(255), primary_key=True)
    mac: Mapped[str] = mapped_column(String(17), primary_key=True)
    username: Mapped[str] = mapped_column(String(200))
    policy_name: Mapped[str] = mapped_column(String(120))


class Inbox(Base):
    __tablename__ = "mock_accounting_inbox"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    record: Mapped[dict] = mapped_column(JSONB)


class EnforcementState(Base):
    __tablename__ = "enforcement_states"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, default=0)
    desired: Mapped[dict] = mapped_column(JSONB)
    confirmed: Mapped[dict | None] = mapped_column(JSONB)
    confirmed_generation: Mapped[int | None] = mapped_column(Integer)
    confirmed_adapter: Mapped[str | None] = mapped_column(String(20))
    adapter: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(30), default="pending")
    last_error: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_ready", "status", "available_at"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    kind: Mapped[str] = mapped_column(String(30))
    dedupe_key: Mapped[str] = mapped_column(String(200), unique=True)
    payload: Mapped[dict] = mapped_column(JSONB, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(64))
    last_error: Mapped[str | None] = mapped_column(Text)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_dismissed: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))


class EnforcementAttempt(Base):
    __tablename__ = "enforcement_attempts"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    generation: Mapped[int] = mapped_column(Integer)
    adapter: Mapped[str] = mapped_column(String(20))
    desired: Mapped[dict] = mapped_column(JSONB)
    outcome: Mapped[str] = mapped_column(String(30))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class MockISEState(Base):
    __tablename__ = "mock_ise_states"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    applied: Mapped[dict] = mapped_column(JSONB)


class Audit(Base):
    __tablename__ = "admin_audit"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    actor: Mapped[str] = mapped_column(String(200))
    action: Mapped[str] = mapped_column(String(80))
    entity: Mapped[str] = mapped_column(String(200))
    before: Mapped[dict | None] = mapped_column(JSONB)
    after: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Admin(Base):
    __tablename__ = "admins"
    __table_args__ = (CheckConstraint("role IN ('admin', 'user')", name="ck_account_role"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(200), unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(String(10), default="user", server_default="user")
    permissions: Mapped[list[str]] = mapped_column(
        JSONB, default=lambda: ["read"], server_default=text("'[\"read\"]'::jsonb")
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")


class AdminSession(Base):
    __tablename__ = "admin_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    admin_id: Mapped[int] = mapped_column(ForeignKey("admins.id"))
    csrf: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class LoginThrottle(Base):
    __tablename__ = "login_throttle"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    failures: Mapped[int] = mapped_column(Integer, default=0)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
