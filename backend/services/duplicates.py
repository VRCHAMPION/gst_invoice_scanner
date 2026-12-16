"""A shared duplicate lookup for scans, manual entries and advisory checks."""
import re
import unicodedata
from sqlalchemy import func
from models import Invoice
from rules_parser import normalise_date
from validator import validate_gstin


def normalise_invoice_number(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or ""))).upper()


def financial_year(value):
    iso = normalise_date(value)
    if not iso:
        return None
    year, month = map(int, iso.split("-")[:2])
    return year if month >= 4 else year - 1


def find_duplicate(db, company_id, invoice_number, seller_gstin, invoice_date=None,
                   exclude_id=None, exclude_job=None):
    number = normalise_invoice_number(invoice_number)
    gstin = str(seller_gstin or "").strip().upper()
    if not company_id or not number or not validate_gstin(gstin)["valid"]:
        return None
    year = financial_year(invoice_date)
    query = db.query(Invoice).filter(
        Invoice.company_id == company_id,
        func.upper(func.trim(Invoice.seller_gstin)) == gstin,
        Invoice.status.in_(("PENDING_REVIEW", "APPROVED", "SUCCESS")),
    )
    if exclude_id is not None:
        query = query.filter(Invoice.id != exclude_id)
    if exclude_job:
        query = query.filter((Invoice.job_id != exclude_job) | Invoice.job_id.is_(None))
    for candidate in query.order_by(Invoice.created_at.asc(), Invoice.id.asc()):
        if normalise_invoice_number(candidate.invoice_number) != number:
            continue
        previous_year = financial_year(candidate.invoice_date)
        # Legacy rows may have an unparseable date. Warn rather than miss a duplicate.
        if year is None or previous_year is None or year == previous_year:
            return candidate
    return None
