from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    Numeric,
    String,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# Text compares greater than any number in SQLite, so "cost_amount >= 0" would accept every string.
# Requiring a JSON number that starts with a digit rejects negative, empty and malformed amounts.
COST_CHECK = (
    "cost_amount IS NULL OR (typeof(cost_amount) = 'text' AND instr(cost_amount, char(0)) = 0 "
    "AND json_valid(cost_amount) AND cost_amount GLOB '[0-9]*' AND cost_amount NOT GLOB '*[^0-9.]*')"
)


class DecimalText(TypeDecorator[Decimal]):
    """Stores an exact amount as plain decimal text; also reads floats from databases not yet migrated."""

    impl = String
    cache_ok = True

    def process_bind_param(self, value: Decimal | None, dialect: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, Decimal) or not value.is_finite():
            raise ValueError("cost must be a finite Decimal")
        return f"{value:f}"

    def process_result_value(self, value: Any, dialect: Any) -> Decimal | None:
        return None if value is None else Decimal(str(value))


class Base(DeclarativeBase):
    """作为所有 SQLAlchemy 数据库模型的基类。 / Serves as the base class for all SQLAlchemy database models."""

    pass


class User(Base):
    """表示企业系统中的用户记录。 / Represents a user record in the enterprise system."""

    __tablename__ = "users"

    user_id: Mapped[str] = mapped_column(String, primary_key=True)
    leave_balance: Mapped["LeaveBalance | None"] = relationship(
        back_populates="user",
        uselist=False,
    )


class LeaveBalance(Base):
    """表示用户当前的年假余额记录。 / Represents a user's current leave-balance record."""

    __tablename__ = "leave_balances"

    balance_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id"),
        unique=True,
        nullable=False,
    )
    remaining_days: Mapped[float] = mapped_column(Float, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    user: Mapped[User] = relationship(back_populates="leave_balance")


class Document(Base):
    """表示一份逻辑上的公司文档。 / Represents one logical company document."""

    __tablename__ = "documents"

    document_id: Mapped[str] = mapped_column(String, primary_key=True)
    title: Mapped[str] = mapped_column(String, nullable=False)


class DocumentVersion(Base):
    """表示公司文档的一个可管理版本。 / Represents one managed version of a company document."""

    __tablename__ = "document_versions"

    document_version_id: Mapped[str] = mapped_column(String, primary_key=True)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("documents.document_id"),
        nullable=False,
    )
    version_label: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    effective_from: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    effective_to: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class DocumentPermission(Base):
    """表示用户、部门或角色对文档的确定性权限。 / Represents deterministic document access for a user, department, or role."""

    __tablename__ = "document_permissions"
    __table_args__ = (
        UniqueConstraint(
            "document_id",
            "subject_type",
            "subject_id",
            "action",
            name="uq_document_permission_subject_action",
        ),
    )

    permission_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    document_id: Mapped[str] = mapped_column(
        ForeignKey("documents.document_id"),
        nullable=False,
    )
    subject_type: Mapped[str] = mapped_column(String, nullable=False)
    subject_id: Mapped[str] = mapped_column(String, nullable=False)
    action: Mapped[str] = mapped_column(String, nullable=False, default="read")


class LeaveRequest(Base):
    """表示一次已经创建的年假申请业务记录。 / Represents one created leave-request business record."""

    __tablename__ = "leave_requests"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "idempotency_key",
            name="uq_leave_request_user_idempotency",
        ),
    )

    request_id: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id"),
        nullable=False,
    )
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    requested_days: Mapped[float] = mapped_column(Float, nullable=False)
    remaining_after_request: Mapped[float] = mapped_column(Float, nullable=False)
    approval_required: Mapped[bool] = mapped_column(Boolean, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String, nullable=False)
    confirmation_token: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class PendingLeaveAction(Base):
    """保存等待用户明确确认的年假申请预览。 / Stores a leave-request preview awaiting explicit user confirmation."""

    __tablename__ = "pending_leave_actions"

    confirmation_token: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id"),
        nullable=False,
    )
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    requested_days: Mapped[float] = mapped_column(Float, nullable=False)
    current_balance: Mapped[float] = mapped_column(Float, nullable=False)
    remaining_after_request: Mapped[float] = mapped_column(Float, nullable=False)
    approval_required: Mapped[bool] = mapped_column(Boolean, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    executed_request_id: Mapped[str | None] = mapped_column(
        ForeignKey("leave_requests.request_id"),
        nullable=True,
    )


class Trace(Base):
    """Records an HTTP request or an offline evaluation without HTTP metadata."""

    __tablename__ = "traces"
    __table_args__ = (
        CheckConstraint(
            "status IN ('success','refusal','permission_denied','system_error')",
            name="ck_trace_outcome",
        ),
        CheckConstraint(
            "(method IS NULL AND path IS NULL AND status_code IS NULL) OR "
            "(method IS NOT NULL AND path IS NOT NULL AND status_code IS NOT NULL)",
            name="ck_trace_http_fields",
        ),
        CheckConstraint("duration_ms >= 0", name="ck_trace_duration"),
    )

    trace_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    method: Mapped[str | None] = mapped_column(String(16))
    path: Mapped[str | None] = mapped_column(String)
    status_code: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    duration_ms: Mapped[float] = mapped_column(Float)


class Span(Base):
    """Records a request stage and its parent within the trace."""

    __tablename__ = "spans"
    __table_args__ = (
        CheckConstraint("span_id <> parent_span_id", name="ck_span_not_own_parent"),
        CheckConstraint("retry_index >= 0", name="ck_span_retry"),
        CheckConstraint(
            "input_tokens >= 0 AND output_tokens >= 0 AND total_tokens >= 0 AND billed_units >= 0",
            name="ck_span_nonnegative_usage",
        ),
        CheckConstraint(
            "status IN ('success','refusal','permission_denied','system_error')",
            name="ck_span_outcome",
        ),
        CheckConstraint("duration_ms >= 0", name="ck_span_duration"),
        CheckConstraint(COST_CHECK, name="ck_span_cost"),
        CheckConstraint(
            "total_tokens >= COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0)",
            name="ck_span_total_tokens",
        ),
        UniqueConstraint("trace_id", "span_id", name="uq_span_trace_and_id"),
        ForeignKeyConstraint(
            ("trace_id", "parent_span_id"),
            ("spans.trace_id", "spans.span_id"),
            name="fk_span_parent_in_same_trace",
        ),
    )

    span_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    trace_id: Mapped[str] = mapped_column(ForeignKey("traces.trace_id"))
    parent_span_id: Mapped[str | None] = mapped_column(String(32))
    name: Mapped[str] = mapped_column(String)
    kind: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(32))
    reason: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    duration_ms: Mapped[float] = mapped_column(Float)
    retry_index: Mapped[int] = mapped_column(Integer, default=0)
    model_name: Mapped[str | None] = mapped_column(String)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    total_tokens: Mapped[int | None] = mapped_column(Integer)
    billing_unit: Mapped[str | None] = mapped_column(String)
    billed_units: Mapped[Decimal | None] = mapped_column(Numeric(20, 8))
    cost_amount: Mapped[Decimal | None] = mapped_column(DecimalText)
    currency: Mapped[str | None] = mapped_column(String(3))
    price_version: Mapped[str | None] = mapped_column(String)
    pricing_rates: Mapped[dict | None] = mapped_column(JSON)
    evidence_refs: Mapped[list | None] = mapped_column(JSON)
    attributes: Mapped[dict | None] = mapped_column(JSON)


class EvaluationRun(Base):
    """Records the inputs and provenance of one batch of evaluations."""

    __tablename__ = "evaluation_runs"

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    dataset_version: Mapped[str] = mapped_column(String)
    dataset_sha256: Mapped[str] = mapped_column(String(64))
    dataset_split: Mapped[str] = mapped_column(String)
    configuration: Mapped[dict] = mapped_column(JSON)
    code_version: Mapped[str] = mapped_column(String)
    run_mode: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(String(32))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EvaluationResult(Base):
    """Records the score and judgment of a case, approach and repetition."""

    __tablename__ = "evaluation_results"
    __table_args__ = (
        UniqueConstraint(
            "run_id",
            "case_id",
            "approach",
            "repetition",
            name="uq_evaluation_result_case_approach_repetition",
        ),
    )

    result_id: Mapped[str] = mapped_column(String, primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("evaluation_runs.run_id"))
    trace_id: Mapped[str] = mapped_column(ForeignKey("traces.trace_id"), index=True)
    case_id: Mapped[str] = mapped_column(String)
    approach: Mapped[str] = mapped_column(String)
    repetition: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32))
    score: Mapped[float | None] = mapped_column(Float)
    judgment: Mapped[dict | None] = mapped_column(JSON)
