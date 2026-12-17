import csv
import io
import re
import uuid
from datetime import datetime
from decimal import Decimal
from math import ceil
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
import asyncio
import concurrent.futures
import os
from threading import BoundedSemaphore

# Executor with 1 worker to prevent OOM / CPU starvation on the free tier
OCR_CONCURRENT = 1  # free-tier memory budget
OCR_MAX_QUEUED = max(0, min(10, int(os.getenv("OCR_MAX_QUEUED", "2"))))
ocr_executor = concurrent.futures.ThreadPoolExecutor(max_workers=OCR_CONCURRENT)
ocr_slots = BoundedSemaphore(OCR_CONCURRENT + OCR_MAX_QUEUED)


def reserve_ocr_slot():
    if not ocr_slots.acquire(blocking=False):
        raise HTTPException(status_code=429, detail="OCR queue is full; retry later",
                            headers={"Retry-After": "30"})

from auth import get_current_user
from database import get_db
from models import Company, Invoice, User, Vendor
from services.duplicates import find_duplicate
from rules_parser import normalise_date
from line_items import decimal_value
from schemas import (
    ExportRequest,
    InvoiceListItem,
    MessageResponse,
    PaginatedInvoices,
    ScanJobResponse,
    ScanStatusResponse,
)
from services.invoice_service import process_invoice_background, trigger_webhook, _create_or_update_vendor
from validator import calculate_health_score, GSTIN_REGEX
from routers.analytics import invalidate_company_cache
from slowapi import Limiter
from slowapi.util import get_remote_address
from jose import jwt as _jose_jwt


def rate_limit_key(request: Request) -> str:
    """
    Rate-limit key shared by the whole app.
    Logged-in requests are keyed per user (the token's 'sub'); a forged sub fails
    auth anyway, so it can't be used to dodge the limit on real requests.
    Anonymous requests use the client IP from X-Forwarded-For, because on Render
    request.client is the proxy and every user would share one bucket.
    """
    token = request.cookies.get("sb_session")
    auth_header = request.headers.get("Authorization", "")
    if not token and auth_header.startswith("Bearer "):
        token = auth_header[7:]
    if token:
        try:
            sub = _jose_jwt.get_unverified_claims(token).get("sub")
            if sub:
                return f"user:{sub}"
        except Exception:
            pass
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return get_remote_address(request)


def clean_upload_filename(value):
    """Keep display metadata only, never a client path or control characters."""
    name = re.split(r"[/\\]", str(value or ""))[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    return name[:255] or None


def _csv_safe(value) -> str:
    """Neutralise spreadsheet formulas (=, +, -, @, tab, CR) in exported cells."""
    text = "" if value is None else str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _get_authorized_invoice(invoice_id: str, current_user: User, db: Session) -> Invoice:
    """Parse UUID, fetch invoice, and verify company ownership. Raises HTTPException on failure."""
    try:
        invoice_uuid = uuid.UUID(invoice_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid invoice ID format")

    invoice = db.query(Invoice).filter(Invoice.id == invoice_uuid, Invoice.company_id == current_user.company_id).first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")

    if str(invoice.company_id) != str(current_user.company_id):
        raise HTTPException(status_code=403, detail="Access denied")

    return invoice


class InvoiceUpdateRequest(BaseModel):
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


class ManualInvoiceRequest(BaseModel):
    invoice_number: str = Field(min_length=1, max_length=100)
    invoice_date: str = Field(min_length=1)
    seller_name: str = Field(min_length=1, max_length=200)
    seller_gstin: Optional[str] = Field(default=None, max_length=15)
    buyer_name: Optional[str] = Field(default=None, max_length=200)
    buyer_gstin: Optional[str] = Field(default=None, max_length=15)
    subtotal: Optional[Decimal] = None
    cgst: Optional[Decimal] = None
    sgst: Optional[Decimal] = None
    igst: Optional[Decimal] = None
    total: Decimal = Field(gt=0)


limiter = Limiter(key_func=rate_limit_key)
router = APIRouter(prefix="/api", tags=["invoices"])


class DuplicateCheckRequest(BaseModel):
    invoice_number: str = Field(min_length=1)
    seller_gstin: Optional[str] = None
    invoice_date: Optional[str] = None
    # The scan just processed: excluded so an invoice is never reported
    # as a duplicate of itself.
    job_id: Optional[str] = None


class DuplicateCheckResponse(BaseModel):
    is_duplicate: bool
    original_invoice_id: Optional[str] = None
    original_upload_date: Optional[str] = None
    original_uploader: Optional[str] = None
    message: Optional[str] = None


@router.post("/invoices/check-duplicate", response_model=DuplicateCheckResponse)
async def check_duplicate_invoice(
    req: DuplicateCheckRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Check if an invoice with the same number and seller GSTIN already exists."""
    if not current_user.company_id:
        raise HTTPException(status_code=400, detail="Please associate with a company first")

    existing = find_duplicate(db, current_user.company_id, req.invoice_number,
                              req.seller_gstin, req.invoice_date, exclude_job=req.job_id)

    if not existing:
        return DuplicateCheckResponse(is_duplicate=False)

    uploader = db.query(User).filter(User.id == existing.uploaded_by).first()
    uploader_name = uploader.name if uploader else "Unknown"

    return DuplicateCheckResponse(
        is_duplicate=True,
        original_invoice_id=str(existing.id),
        original_upload_date=existing.created_at.strftime("%Y-%m-%d %H:%M") if existing.created_at else None,
        original_uploader=uploader_name,
        message=(
            f"Invoice #{req.invoice_number} from this seller was already uploaded "
            f"on {existing.created_at.strftime('%Y-%m-%d')} by {uploader_name}."
        ),
    )


@router.post("/scan", response_model=ScanJobResponse)
@limiter.limit("10/minute")
async def scan_invoice(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not current_user.company_id:
        raise HTTPException(status_code=400, detail="Please associate with a company first")

    if file.size and file.size > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="File size exceeds 10MB limit")

    reserve_ocr_slot()
    handed_off = False
    try:
        contents = await file.read(10 * 1024 * 1024 + 1)
        signatures = {"application/pdf": b"%PDF-", "image/png": b"\x89PNG\r\n\x1a\n", "image/jpeg": b"\xff\xd8\xff"}
        content_type = file.content_type or ""
        signature = signatures.get(content_type)
        if not signature or not contents.startswith(signature):
            raise HTTPException(status_code=415, detail="Unsupported or invalid file type")
        if len(contents) > 10 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Payload too large")
        job_id = str(uuid.uuid4())
        user_id, company_id = current_user.id, current_user.company_id
        placeholder = Invoice(job_id=job_id, original_filename=clean_upload_filename(file.filename),
                              company_id=company_id, uploaded_by=user_id, status="PROCESSING", raw_json={})
        db.add(placeholder)
        db.commit()

        def run_ocr_safe():
            try:
                process_invoice_background(job_id, contents, content_type, user_id, company_id)
            finally:
                ocr_slots.release()

        # Submit immediately; queued jobs and running jobs both own a slot.
        ocr_executor.submit(run_ocr_safe)
        handed_off = True
        return ScanJobResponse(job_id=job_id, status="processing")
    finally:
        if not handed_off:
            ocr_slots.release()
        await file.close()


@router.get("/scan/status/{job_id}", response_model=ScanStatusResponse)
async def get_scan_status(
    job_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Check invoice processing status."""
    invoice = db.query(Invoice).filter(Invoice.job_id == job_id, Invoice.company_id == current_user.company_id).first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Job not found")

    if str(invoice.company_id) != str(current_user.company_id):
        raise HTTPException(status_code=403, detail="Access denied")

    if invoice.status == "PROCESSING":
        return ScanStatusResponse(status="processing")

    if invoice.status == "FAILED" and not (invoice.is_duplicate or (invoice.raw_json or {}).get("review_reason")):
        return ScanStatusResponse(
            status="failed",
            error=invoice.error_message or "Extraction failed",
            id=str(invoice.id),
            **{
                "is_duplicate": invoice.is_duplicate,
                "error_message": invoice.error_message,
            },
        )

    data = dict(invoice.raw_json or {})
    data["id"] = str(invoice.id)
    data["original_filename"] = invoice.original_filename
    data["status"] = invoice.status
    data["is_duplicate"] = invoice.is_duplicate
    data["error_message"] = invoice.error_message
    data["error"] = invoice.error_message
    data["health_score"] = calculate_health_score(data)
    return ScanStatusResponse(**data)


@router.post("/invoices/{invoice_id}/keep", response_model=ScanStatusResponse)
async def keep_invoice(
    invoice_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Explicitly retain a recoverable extraction; never invent an empty invoice."""
    invoice = _get_authorized_invoice(invoice_id, current_user, db)
    raw = dict(invoice.raw_json or {})
    reason = raw.get("review_reason")
    if not reason and invoice.is_duplicate:
        reason = "DUPLICATE"
    if not reason and (invoice.error_message or "").startswith("GSTIN Mismatch"):
        reason = "GSTIN_MISMATCH"
    if invoice.status != "FAILED" or reason not in ("DUPLICATE", "GSTIN_MISMATCH") or not raw.get("invoice_number"):
        raise HTTPException(status_code=409, detail="No recoverable invoice to keep")
    for field in ("invoice_number", "invoice_date", "seller_name", "seller_gstin", "buyer_name",
                  "buyer_gstin", "subtotal", "cgst", "sgst", "igst", "total"):
        value = raw.get(field)
        setattr(invoice, field, decimal_value(value) if field in ("subtotal", "cgst", "sgst", "igst", "total") else value)
    raw["review_reason"] = reason
    raw["review_accepted"] = True
    raw["_user_accepted_duplicate"] = reason == "DUPLICATE"
    invoice.raw_json = raw
    invoice.status = "PENDING_REVIEW"
    db.commit()
    from services.invoice_service import _create_or_update_vendor
    _create_or_update_vendor(db, current_user.company_id, invoice.seller_gstin, invoice.seller_name)
    invalidate_company_cache(current_user.company_id)
    return ScanStatusResponse(**{**raw, "id": str(invoice.id), "original_filename": invoice.original_filename, "status": invoice.status,
        "is_duplicate": invoice.is_duplicate, "error_message": invoice.error_message,
        "health_score": calculate_health_score(raw)})


@router.get("/invoices", response_model=PaginatedInvoices)
async def get_invoices(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    page: int = 1,
    limit: int = 50,
    q: Optional[str] = None,
    status: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    vendor: Optional[str] = None,
    amount_min: Optional[Decimal] = None,
    amount_max: Optional[Decimal] = None,
    sort: str = 'created_at',
    descending: bool = True,
):
    """Get paginated invoice list with search and filters."""
    if not current_user.company_id:
        return PaginatedInvoices(items=[], total=0, page=page, pages=0)

    limit = max(1, min(limit, 200))
    page = max(page, 1)
    offset = (page - 1) * limit

    base = db.query(Invoice).filter(Invoice.company_id == current_user.company_id)

    if q:
        search_term = f"%{q}%"
        base = base.filter(
            (Invoice.invoice_number.ilike(search_term)) |
            (Invoice.seller_name.ilike(search_term)) |
            (Invoice.buyer_name.ilike(search_term)) |
            (Invoice.seller_gstin.ilike(search_term)) |
            (Invoice.buyer_gstin.ilike(search_term))
        )

    if status:
        base = base.filter(Invoice.status == status.upper())

    if date_from:
        base = base.filter(Invoice.invoice_date >= date_from)
    if date_to:
        base = base.filter(Invoice.invoice_date <= date_to)

    if vendor:
        base = base.filter(Invoice.seller_gstin == vendor.upper())

    if amount_min is not None:
        base = base.filter(Invoice.total >= amount_min)
    if amount_max is not None:
        base = base.filter(Invoice.total <= amount_max)

    from sqlalchemy import func
    counts = dict(base.with_entities(Invoice.status, func.count(Invoice.id)).group_by(Invoice.status).all())
    total = sum(counts.values())
    columns = {key: getattr(Invoice, key) for key in ("id", "seller_name", "total", "status", "invoice_date", "created_at")}
    if sort not in columns:
        raise HTTPException(status_code=422, detail="Invalid sort column")
    column = columns[sort]
    order = column.desc() if descending else column.asc()
    invoices = base.order_by(order, Invoice.id.desc()).offset(offset).limit(limit).all()

    return PaginatedInvoices(
        items=[InvoiceListItem.model_validate(inv) for inv in invoices],
        total=total,
        failed_count=counts.get('FAILED', 0),
        success_count=sum(counts.get(s, 0) for s in ('SUCCESS', 'APPROVED', 'PENDING_REVIEW')),
        page=page,
        pages=ceil(total / limit) if total > 0 else 0,
    )


@router.post("/invoices/manual", response_model=MessageResponse)
async def create_manual_invoice(
    req: ManualInvoiceRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create an invoice record from manually entered data, bypassing OCR."""
    if not current_user.company_id:
        raise HTTPException(status_code=400, detail="Please associate with a company first")

    for label, gstin in (("Seller", req.seller_gstin), ("Buyer", req.buyer_gstin)):
        if gstin and not GSTIN_REGEX.match(gstin.strip().upper()):
            raise HTTPException(status_code=422, detail=f"{label} GSTIN '{gstin}' is not a valid GSTIN format")

    db.query(Company).filter(Company.id == current_user.company_id).with_for_update().first()
    existing = find_duplicate(db, current_user.company_id, req.invoice_number,
                              req.seller_gstin, req.invoice_date)
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"Invoice {req.invoice_number} already exists (uploaded on {existing.created_at.strftime('%Y-%m-%d')})",
        )

    raw = {
        "invoice_number": req.invoice_number,
        "invoice_date": normalise_date(req.invoice_date) or req.invoice_date,
        "seller_name": req.seller_name,
        "seller_gstin": req.seller_gstin,
        "buyer_name": req.buyer_name,
        "buyer_gstin": req.buyer_gstin,
        **{k: str(getattr(req, k)) if getattr(req, k) is not None else None for k in ("subtotal", "cgst", "sgst", "igst", "total")},
        "items": [],
        "manual_entry": True,
    }

    invoice = Invoice(
        job_id=str(uuid.uuid4()),
        company_id=current_user.company_id,
        uploaded_by=current_user.id,
        invoice_number=req.invoice_number,
        invoice_date=raw["invoice_date"],
        seller_name=req.seller_name,
        seller_gstin=req.seller_gstin.upper() if req.seller_gstin else None,
        buyer_name=req.buyer_name,
        buyer_gstin=req.buyer_gstin.upper() if req.buyer_gstin else None,
        subtotal=req.subtotal,
        cgst=req.cgst,
        sgst=req.sgst,
        igst=req.igst,
        total=req.total,
        status="PENDING_REVIEW",
        manually_verified="true",
        raw_json=raw,
    )
    db.add(invoice)
    db.commit()
    db.refresh(invoice)

    if req.seller_gstin and req.seller_name:
        from services.invoice_service import _create_or_update_vendor
        _create_or_update_vendor(db, current_user.company_id, req.seller_gstin, req.seller_name)

    return MessageResponse(message=str(invoice.id))


@router.get("/invoices/{invoice_id}")
async def get_invoice(
    invoice_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get a single invoice by ID."""
    invoice = _get_authorized_invoice(invoice_id, current_user, db)

    data = dict(invoice.raw_json or {})
    data["id"] = str(invoice.id)
    data["status"] = invoice.status
    data["is_duplicate"] = invoice.is_duplicate
    data["error_message"] = invoice.error_message
    data["invoice_number"] = invoice.invoice_number
    data["invoice_date"] = invoice.invoice_date
    data["seller_name"] = invoice.seller_name
    data["seller_gstin"] = invoice.seller_gstin
    data["buyer_name"] = invoice.buyer_name
    data["buyer_gstin"] = invoice.buyer_gstin
    data["subtotal"] = invoice.subtotal
    data["cgst"] = invoice.cgst
    data["sgst"] = invoice.sgst
    data["igst"] = invoice.igst
    data["total"] = invoice.total
    data["health_score"] = calculate_health_score(data)
    return data


def refresh_duplicate_flag(db, invoice):
    existing = find_duplicate(db, invoice.company_id, invoice.invoice_number,
                              invoice.seller_gstin, invoice.invoice_date, exclude_id=invoice.id)
    raw = dict(invoice.raw_json or {})
    invoice.is_duplicate = str(existing.id) if existing else None
    if existing:
        raw["review_reason"] = "DUPLICATE"
        raw["_duplicate_info"] = {"original_invoice_id": str(existing.id), "message": "Matching invoice already exists"}
    else:
        raw.pop("_duplicate_info", None)
        raw.pop("_user_accepted_duplicate", None)
        if raw.get("review_reason") == "DUPLICATE":
            raw.pop("review_reason", None)
        if (invoice.error_message or "").startswith("Duplicate invoice"):
            invoice.error_message = None
    invoice.raw_json = raw
    return existing


@router.patch("/invoices/{invoice_id}", response_model=MessageResponse)
async def update_invoice(
    invoice_id: str,
    req: InvoiceUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update extracted invoice data (edit mode corrections)."""
    invoice = _get_authorized_invoice(invoice_id, current_user, db)

    if invoice.status not in ("PENDING_REVIEW", "FAILED"):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot edit invoice with status: {invoice.status}. Only PENDING_REVIEW or FAILED invoices can be edited.",
        )

    update_data = req.model_dump(exclude_unset=True)
    for key in ("seller_gstin", "buyer_gstin"):
        if key in update_data and update_data[key] is not None:
            update_data[key] = update_data[key].strip().upper() or None
    if "invoice_date" in update_data:
        update_data["invoice_date"] = normalise_date(update_data["invoice_date"]) or update_data["invoice_date"]
    for field_name, value in update_data.items():
        setattr(invoice, field_name, value)

    raw = dict(invoice.raw_json or {})
    raw.update({key: str(value) if isinstance(value, Decimal) else value for key, value in update_data.items()})
    invoice.raw_json = raw
    invoice.manually_verified = "true"
    db.query(Company).filter(Company.id == current_user.company_id).with_for_update().first()
    refresh_duplicate_flag(db, invoice)
    if {'seller_gstin', 'seller_name'} & update_data.keys():
        _create_or_update_vendor(db, invoice.company_id, invoice.seller_gstin, invoice.seller_name, commit=False)

    db.commit()
    return MessageResponse(message="Invoice updated successfully")


@router.post("/invoices/{invoice_id}/retry", response_model=MessageResponse)
async def retry_invoice(
    invoice_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a FAILED invoice record so the user can re-upload."""
    invoice = _get_authorized_invoice(invoice_id, current_user, db)

    if invoice.status != "FAILED":
        raise HTTPException(
            status_code=400,
            detail=f"Cannot retry invoice with status: {invoice.status}. Only FAILED invoices can be retried.",
        )

    db.delete(invoice)
    db.commit()
    return MessageResponse(message="Failed invoice removed. Please re-upload the file to reprocess it.")


@router.post("/export")
async def export_invoice(
    req: ExportRequest,
    current_user: User = Depends(get_current_user),
    format: str = 'csv',
):
    """Export invoice data as CSV or Excel."""
    if format not in ("csv", "xlsx"):
        raise HTTPException(status_code=400, detail="Unsupported export format")
    health = req.health_score
    if isinstance(health, dict):
        health_score_val = health.get("score", "N/A")
    else:
        health_score_val = getattr(health, "score", None)
        if health_score_val is None:
            health_score_val = "N/A"

    output = io.StringIO()
    writer = csv.writer(output)

    writer.writerow([
        "invoice_number", "vendor_name", "date",
        "total_amount", "cgst", "sgst", "igst",
        "status", "health_score",
    ])

    writer.writerow([
        _csv_safe(req.invoice_number),
        _csv_safe(req.seller_name),
        _csv_safe(req.invoice_date),
        req.total or 0,
        req.cgst or 0,
        req.sgst or 0,
        req.igst or 0,
        _csv_safe(req.status),
        health_score_val,
    ])

    from line_items import FIELDS
    items = getattr(req, "items", None) or []
    writer.writerow([])
    writer.writerow(FIELDS)
    for item in items:
        writer.writerow([_csv_safe(item.get(k)) for k in FIELDS])
    output.seek(0)
    safe_number = re.sub(r"[^A-Za-z0-9._-]", "_", req.invoice_number or "export")[:80]
    filename = f"invoice_{safe_number}.csv"
    if format == "xlsx":
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "Invoice"
        for row in csv.reader(output):
            ws.append(row)
        blob = io.BytesIO()
        wb.save(blob)
        blob.seek(0)
        return StreamingResponse(blob, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f'attachment; filename="invoice_{safe_number}.xlsx"'})

    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


class ApprovalRequest(BaseModel):
    override_reason: Optional[str] = Field(default=None, min_length=1, max_length=500)


def approval_validation_errors(invoice, company):
    data = dict(invoice.raw_json or {})
    for key in ("invoice_number", "invoice_date", "seller_name", "seller_gstin",
                "buyer_name", "buyer_gstin", "subtotal", "cgst", "sgst", "igst", "total"):
        data[key] = getattr(invoice, key)
    errors = list(calculate_health_score(data)["issues"])
    if company and company.gstin and company.gstin not in (invoice.seller_gstin, invoice.buyer_gstin):
        errors.append("Workspace GSTIN matches neither invoice party")
    return errors


def enforce_approval_checks(invoice, current_user, errors, req):
    reason = (req.override_reason or "").strip() if req else ""
    if reason and current_user.role != "owner":
        raise HTTPException(status_code=403, detail="Only owners can override validation")
    if errors and not reason:
        raise HTTPException(status_code=409, detail={"message": "Invoice validation failed",
                                                    "issues": errors, "owner_override_required": True})
    if errors:
        invoice.raw_json = {**(invoice.raw_json or {}), "approval_override": {
            "reason": reason, "issues": errors, "user_id": str(current_user.id),
            "at": datetime.utcnow().isoformat() + "Z"}}


@router.post("/invoices/{invoice_id}/approve", response_model=MessageResponse)
async def approve_invoice(
    invoice_id: str,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    req: Optional[ApprovalRequest] = None,
):
    """Approve a pending invoice."""
    invoice = _get_authorized_invoice(invoice_id, current_user, db)

    if invoice.status != "PENDING_REVIEW":
        raise HTTPException(
            status_code=400,
            detail=f"Cannot approve invoice with status: {invoice.status}. Only PENDING_REVIEW invoices can be approved.",
        )

    company = db.query(Company).filter(Company.id == current_user.company_id).with_for_update().first()
    errors = approval_validation_errors(invoice, company)
    if refresh_duplicate_flag(db, invoice):
        errors.append("Duplicate invoice: matching seller, invoice number and financial year")
    enforce_approval_checks(invoice, current_user, errors, req)

    invoice.status = "APPROVED"
    invoice.approval_status = "approved"
    invoice.approved_by = current_user.id
    invoice.approved_at = datetime.utcnow()

    if invoice.seller_gstin:
        _create_or_update_vendor(db, invoice.company_id, invoice.seller_gstin, invoice.seller_name, commit=False)
        vendor = db.query(Vendor).filter(
            Vendor.company_id == current_user.company_id,
            Vendor.gstin == invoice.seller_gstin.upper()
        ).first()
        if vendor:
            vendor.total_invoices += 1
            vendor.total_amount += (invoice.total or Decimal(0))

    if company and company.webhook_url:
        payload = dict(invoice.raw_json or {})
        payload["id"] = str(invoice.id)
        payload["status"] = "APPROVED"
        background_tasks.add_task(trigger_webhook, company.webhook_url, payload)

    db.commit()
    invalidate_company_cache(current_user.company_id)
    return MessageResponse(message=f"Invoice {invoice.invoice_number or invoice_id} approved successfully")


@router.post("/invoices/{invoice_id}/reject", response_model=MessageResponse)
async def reject_invoice(
    invoice_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Reject and delete a pending invoice."""
    invoice = _get_authorized_invoice(invoice_id, current_user, db)

    if invoice.status != "PENDING_REVIEW":
        raise HTTPException(
            status_code=400,
            detail=f"Cannot reject invoice with status: {invoice.status}. Only PENDING_REVIEW invoices can be rejected.",
        )

    db.delete(invoice)
    db.commit()
    invalidate_company_cache(current_user.company_id)
    return MessageResponse(message=f"Invoice {invoice.invoice_number or invoice_id} rejected and deleted successfully")

@router.delete("/invoices/{invoice_id}", response_model=MessageResponse)
async def delete_invoice(
    invoice_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete an invoice completely from history."""
    invoice = _get_authorized_invoice(invoice_id, current_user, db)

    # Approved invoices were added to the vendor's running totals; take them back out
    if invoice.status == "APPROVED" and invoice.seller_gstin:
        vendor = db.query(Vendor).filter(
            Vendor.company_id == current_user.company_id,
            Vendor.gstin == invoice.seller_gstin.upper(),
        ).first()
        if vendor:
            vendor.total_invoices = max((vendor.total_invoices or 0) - 1, 0)
            vendor.total_amount = max((vendor.total_amount or Decimal(0)) - (invoice.total or Decimal(0)), Decimal(0))

    db.delete(invoice)
    db.commit()
    invalidate_company_cache(current_user.company_id)
    return MessageResponse(message=f"Invoice {invoice_id} deleted successfully")

