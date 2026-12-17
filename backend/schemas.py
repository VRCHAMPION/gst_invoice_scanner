"""
schemas.py — All Pydantic request and response models.
Centralised here so routers stay thin and response_model= is always explicit.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, EmailStr, Field, field_validator, field_serializer

from validator import GSTIN_REGEX, validate_gstin

# ── Shared validators ─────────────────────────────────────────────────

def _validate_gstin_field(v: str) -> str:
    v = v.strip().upper()
    if len(v) != 15:
        raise ValueError("GSTIN must be exactly 15 characters")
    if not GSTIN_REGEX.match(v):
        raise ValueError("Invalid GSTIN format")
    state_code = int(v[:2])
    if state_code < 1 or state_code > 37:
        raise ValueError(f"Invalid GSTIN state code: {v[:2]}")
    if not validate_gstin(v)["valid"]:
        raise ValueError("Invalid GSTIN checksum")
    return v


# ══════════════════════════════════════════════════════════════════════
# AUTH — Request models
# ══════════════════════════════════════════════════════════════════════

class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1)


class RegisterRequest(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    # NOTE: 'role' is intentionally absent — always set server-side to 'owner'.


# ══════════════════════════════════════════════════════════════════════
# AUTH — Response models
# ══════════════════════════════════════════════════════════════════════

class UserOut(BaseModel):
    id: uuid.UUID
    email: str
    name: Optional[str] = None
    role: str
    company_id: Optional[uuid.UUID] = None

    model_config = {"from_attributes": True}


class AuthResponse(BaseModel):
    user: UserOut
    token: Optional[str] = None  # Returned for cross-origin clients to use as Bearer


class MessageResponse(BaseModel):
    message: str


# ══════════════════════════════════════════════════════════════════════
# COMPANY — Request models
# ══════════════════════════════════════════════════════════════════════

class CompanyCreate(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    gstin: Optional[str] = Field(default=None, max_length=15)

    @field_validator("gstin")
    @classmethod
    def gstin_format(cls, v: Optional[str]) -> Optional[str]:
        return _validate_gstin_field(v) if v and v.strip() else None


class JoinCompanyRequest(BaseModel):
    company_name: str = Field(min_length=2, max_length=100)


class InviteUserRequest(BaseModel):
    email: EmailStr
    name: str = Field(min_length=2, max_length=100)
    password: str = Field(min_length=8, max_length=128)


# ══════════════════════════════════════════════════════════════════════
# COMPANY — Response models
# ══════════════════════════════════════════════════════════════════════

class CompanyOut(BaseModel):
    id: uuid.UUID
    name: str
    gstin: Optional[str] = None
    owner_id: Optional[uuid.UUID] = None
    employee_count: Optional[int] = None
    webhook_url: Optional[str] = None

    model_config = {"from_attributes": True}


class CompanyUpdate(BaseModel):
    gstin: Optional[str] = Field(None, max_length=32)

    @field_validator("gstin")
    @classmethod
    def optional_gstin(cls, v):
        return _validate_gstin_field(v) if v and v.strip() else None

    webhook_url: Optional[str] = Field(None, max_length=1000)

    @field_validator("webhook_url")
    @classmethod
    def webhook_must_be_https(cls, v: Optional[str]) -> Optional[str]:
        # Empty string is allowed: it clears the webhook
        if v is None or not v.strip():
            return v
        v = v.strip()
        if not v.lower().startswith("https://"):
            raise ValueError("Webhook URL must start with https://")
        return v


class JoinRequestOut(BaseModel):
    id: str
    user_id: str
    name: Optional[str] = None
    email: str
    created_at: str


class JoinRequestStatusResponse(BaseModel):
    status: str
    company_id: Optional[str] = None
    company_name: Optional[str] = None


class InviteResponse(BaseModel):
    message: str
    id: uuid.UUID


# ══════════════════════════════════════════════════════════════════════
# INVOICE — Request models
# ══════════════════════════════════════════════════════════════════════

class ExportRequest(BaseModel):
    """Payload sent by the frontend to POST /api/export."""
    invoice_number: Optional[str] = None
    seller_name: Optional[str] = None
    invoice_date: Optional[str] = None
    total: Optional[Decimal] = None
    cgst: Optional[Decimal] = None
    sgst: Optional[Decimal] = None
    igst: Optional[Decimal] = None
    status: Optional[str] = None
    health_score: Optional['HealthScoreOut'] = None
    items: Optional[List[Dict[str, str | int | float | None]]] = Field(default=None, max_length=1000)
    # Allow any extra fields from the scan result payload
    model_config = {"extra": "allow"}


# ══════════════════════════════════════════════════════════════════════
# INVOICE — Response models
# ══════════════════════════════════════════════════════════════════════

class InvoiceListItem(BaseModel):
    """Lightweight invoice schema for list views — excludes raw_json."""
    id: uuid.UUID
    job_id: Optional[str] = None
    original_filename: Optional[str] = None
    company_id: uuid.UUID
    uploaded_by: uuid.UUID
    invoice_number: Optional[str] = None
    invoice_date: Optional[str] = None
    seller_name: Optional[str] = None
    seller_gstin: Optional[str] = None
    buyer_name: Optional[str] = None
    buyer_gstin: Optional[str] = None
    subtotal: Optional[Decimal] = None
    cgst: Optional[Decimal] = None
    sgst: Optional[Decimal] = None
    igst: Optional[Decimal] = None
    total: Optional[Decimal] = None
    status: Optional[str] = None
    error_message: Optional[str] = None
    created_at: Optional[datetime] = None

    @field_serializer("created_at", when_used="json")
    def utc_created_at(self, value):
        if value is None:
            return None
        return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value).isoformat()

    model_config = {"from_attributes": True}


class PaginatedInvoices(BaseModel):
    items: List[InvoiceListItem]
    total: int
    page: int
    pages: int
    failed_count: int = 0
    success_count: int = 0


class ScanJobResponse(BaseModel):
    job_id: str
    status: str


class HealthScoreOut(BaseModel):
    score: int
    grade: str
    status: str
    issues: List[str]
    warnings: List[str]
    passed_checks: List[str]
    summary: str


class ScanStatusResponse(BaseModel):
    status: str
    error: Optional[str] = None
    id: Optional[str] = None
    invoice_number: Optional[str] = None
    invoice_date: Optional[str] = None
    seller_name: Optional[str] = None
    seller_gstin: Optional[str] = None
    buyer_name: Optional[str] = None
    buyer_gstin: Optional[str] = None
    subtotal: Optional[Decimal] = None
    cgst: Optional[Decimal] = None
    sgst: Optional[Decimal] = None
    igst: Optional[Decimal] = None
    total: Optional[Decimal] = None
    health_score: Optional[HealthScoreOut] = None
    model_config = {"extra": "allow"}


# ══════════════════════════════════════════════════════════════════════
# ANALYTICS — Response models
# ══════════════════════════════════════════════════════════════════════

class MonthlySpend(BaseModel):
    month: str
    total: Decimal
    tax: Decimal


class MonthlyCount(BaseModel):
    month: str
    count: int


class SupplierSpend(BaseModel):
    name: str
    total_spend: Decimal


class AnalyticsResponse(BaseModel):
    total_invoices: int
    total_spend: Decimal
    total_tax: Decimal
    monthly_spend: List[MonthlySpend]
    top_suppliers: List[SupplierSpend]
    monthly_invoice_count: List[MonthlyCount]


class SupplierItc(BaseModel):
    seller_name: str
    seller_gstin: str
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    total_itc: Decimal


class ItcCurrentMonth(BaseModel):
    total_itc: Decimal


class ItcSummaryResponse(BaseModel):
    current_month: ItcCurrentMonth
    percentage_change: float
    disclaimer: str
    supplier_breakdown: List[SupplierItc]


# ══════════════════════════════════════════════════════════════════════
# HEALTH CHECK
# ══════════════════════════════════════════════════════════════════════

class HealthResponse(BaseModel):
    status: str
    db: str
    version: str


# ══════════════════════════════════════════════════════════════════════
# USER
# ══════════════════════════════════════════════════════════════════════

class UserListItem(BaseModel):
    id: str
    name: Optional[str] = None
    email: str
    role: str


# ══════════════════════════════════════════════════════════════════════
# VENDOR — Response models
# ══════════════════════════════════════════════════════════════════════

class VendorOut(BaseModel):
    id: uuid.UUID
    gstin: str
    name: str
    total_invoices: int
    total_amount: Decimal
    trust_score: Optional[int] = None
    trust_label: Optional[str] = None

    model_config = {"from_attributes": True}


class VendorDetailOut(BaseModel):
    id: uuid.UUID
    gstin: str
    name: str
    total_invoices: int
    total_amount: Decimal
    approved_invoices: int
    pending_invoices: int
    trust_score: Optional[int] = None
    trust_label: Optional[str] = None

    model_config = {"from_attributes": True}
