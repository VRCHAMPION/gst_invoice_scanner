"""Focused regressions for the hackathon demo and the scan lifecycle."""
import asyncio
import io
import uuid
from decimal import Decimal

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer

import database
import parser
from conftest import TestingSessionLocal
from line_items import decimal_value
from log_privacy import redact_event, mask_gstin
from models import Company, Invoice, InvoiceItem, User
from routers.invoices import get_scan_status, keep_invoice
from services import invoice_service
from validator import validate_gstin, repair_gstin, validate_mathematics, calculate_health_score

SELLER = "27AABCS1429B1ZU"
BUYER = "27AABCU9603R1ZN"


def sample_pdf():
    """ReportLab table fixture, following generate_pdf_invoices.py's style."""
    stream = io.BytesIO()
    styles = getSampleStyleSheet()
    small = ParagraphStyle("Small", parent=styles["Normal"], fontSize=9, leading=11)
    header = ParagraphStyle("Header", parent=small, textColor=colors.white)
    doc = SimpleDocTemplate(stream, pagesize=A4, leftMargin=35, rightMargin=35)
    p = lambda text: Paragraph(text, small)
    story = [Paragraph("TAX INVOICE", styles["Title"]),
             Table([[p("Invoice No: INV-DEMO-004"), p("Invoice Date: 16/12/2026")]], colWidths=[260,260]),
             Spacer(1, 10),
             Table([[p("SELLER DETAILS"), p("BUYER DETAILS")],
                    [p("Shree Ganesh FMCG Distributors"), p("Demo Kirana")],
                    [p("GSTIN: " + SELLER), p("GSTIN: " + BUYER)],
                    [p("Mumbai Maharashtra"), p("Mumbai Maharashtra")]], colWidths=[260,260]),
             Spacer(1, 10)]
    rows = [[Paragraph(s, header) for s in ("Item", "HSN", "Qty", "Rate", "Taxable Value", "GST %")]]
    for name, hsn, qty, rate, taxable, gst in [
        ("Basmati Rice 25 kg bag", "1006", "10", "1,800", "18,000", "5%"),
        ("Refined Sunflower Oil 15 L tin", "1512", "8", "2,100", "16,800", "5%"),
        ("Toothpaste 150 g (box of 24)", "3306", "5", "1,560", "7,800", "18%"),
        ("Detergent Powder 1 kg (box of 20)", "3402", "4", "1,750", "7,000", "18%"),
    ]:
        rows.append([p(name), p(hsn), p(qty), p(rate), p(taxable), p(gst)])
    table = Table(rows, colWidths=[205, 48, 43, 65, 100, 59], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND", (0,0), (-1,0), colors.HexColor("#1a1a2e")),
                               ("GRID", (0,0), (-1,-1), .3, colors.grey),
                               ("VALIGN", (0,0), (-1,-1), "TOP")]))
    story.extend([table, Spacer(1, 10), Table([
        [p("Taxable Value (Subtotal):"), p("Rs. 49,600")],
        [p("CGST:"), p("Rs. 2,202")], [p("SGST:"), p("Rs. 2,202")],
        [p("IGST:"), p("Rs. 0")], [p("Grand Total:"), p("Rs. 54,004")],
    ], colWidths=[300,220])])
    doc.build(story)
    return stream.getvalue()


def test_four_line_pdf_rules_only(monkeypatch):
    monkeypatch.setenv("EXTERNAL_AI_ENABLED", "false")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    def unexpected(*args, **kwargs):
        raise AssertionError("Groq must not be called")
    monkeypatch.setattr(parser, "_call_groq_with_retry", unexpected)
    data = parser.extract_invoice_data(sample_pdf(), "application/pdf")
    assert data["status"] == "completed", data
    assert data["seller_name"] == "Shree Ganesh FMCG Distributors"
    assert data["buyer_name"] == "Demo Kirana"
    assert data["seller_gstin"] == SELLER
    assert data["buyer_gstin"] == BUYER
    assert data["invoice_number"] == "INV-DEMO-004"
    assert len(data["items"]) == 4, data
    assert [r["hsn_sac"] for r in data["items"]] == ["1006", "1512", "3306", "3402"]
    assert [r["description"] for r in data["items"]] == [
        "Basmati Rice 25 kg bag", "Refined Sunflower Oil 15 L tin",
        "Toothpaste 150 g (box of 24)", "Detergent Powder 1 kg (box of 20)"]
    for k,v in {"subtotal":49600, "cgst":2202, "sgst":2202, "igst":0, "total":54004}.items():
        assert decimal_value(data[k]) == Decimal(v)
    assert validate_mathematics(data)["valid"], validate_mathematics(data)
    assert calculate_health_score(data)["passed_checks"]
    data["items"][0]["quantity"] = "11"
    assert not validate_mathematics(data)["valid"]


def test_disabled_groq_even_when_fields_missing(monkeypatch):
    monkeypatch.setenv("EXTERNAL_AI_ENABLED", "false")
    monkeypatch.setattr(parser, "extract_document", lambda *a: ("Grand Total: 100", []))
    calls = []
    monkeypatch.setattr(parser, "_call_groq_with_retry", lambda *a: calls.append(a))
    data = parser.extract_invoice_data(b"test", "application/pdf")
    assert data["missing_fields"]
    assert not calls
    assert data["cgst"] is None and data["sgst"] is None


def test_gstin_checksum_and_single_repair():
    assert validate_gstin(SELLER)["valid"]
    assert validate_gstin(BUYER)["valid"]
    assert not validate_gstin("27AABCS1429B1ZB")["valid"]
    assert repair_gstin("27AABCS1429B17U", BUYER) == SELLER
    assert repair_gstin(SELLER, BUYER) == SELLER
    assert repair_gstin("27AABCS1429B17B", BUYER) != SELLER
    assert repair_gstin("27AABCS1429B12ZU", BUYER) == "27AABCS1429B12ZU"


def test_redaction_drops_invoice_content():
    event = redact_event(None, "error", {
        "event": "ocr_failed", "job_id": "job-123", "gstin": SELLER,
        "raw_text": "Shree Ganesh private invoice", "prompt": "private prompt",
        "response": "private response", "error": "private exception",
        "error_type": "ValueError",
    })
    assert event == {"event":"ocr_failed", "job_id":"job-123", "error_type":"ValueError"}
    assert SELLER not in mask_gstin(SELLER)


def test_tokenised_fallback_has_no_literal_identifiers(monkeypatch):
    monkeypatch.setenv("EXTERNAL_AI_ENABLED", "true")
    raw = "Seller: Shree Ganesh\nGSTIN: " + SELLER + "\nPhone: 9876543210\nBank: 123456789012\nGrand Total: 100"
    monkeypatch.setattr(parser, "extract_document", lambda *a: (raw, []))
    seen = []
    monkeypatch.setattr(parser, "_call_groq_with_retry", lambda p: seen.append(p) or "{}")
    parser.extract_invoice_data(b"test", "application/pdf")
    assert len(seen) == 1
    for private in (SELLER, "Shree", "Ganesh", "9876543210", "123456789012"):
        assert private not in seen[0]


def _seed(db, gstin):
    suffix = uuid.uuid4().hex
    company = Company(name="demo-"+suffix, gstin=gstin)
    db.add(company)
    db.flush()
    user = User(email=suffix+"@example.com", name="Demo", role="owner", company_id=company.id)
    db.add(user)
    db.flush()
    invoice = Invoice(job_id=suffix, company_id=company.id, uploaded_by=user.id, status="PROCESSING", raw_json={})
    db.add(invoice)
    db.commit()
    return company, user, invoice


def _recovery(monkeypatch, mismatch):
    monkeypatch.setenv("EXTERNAL_AI_ENABLED", "false")
    data = parser.extract_invoice_data(sample_pdf(), "application/pdf")
    monkeypatch.setattr(database, "SessionLocal", TestingSessionLocal)
    monkeypatch.setattr(invoice_service, "extract_invoice_data", lambda *args: data.copy())
    monkeypatch.setattr(invoice_service, "_create_or_update_vendor", lambda *args: None)
    with TestingSessionLocal() as db:
        company, user, invoice = _seed(db, "29AAGCB4567K1Z6" if mismatch else BUYER)
        if not mismatch:
            db.add(Invoice(job_id=uuid.uuid4().hex, company_id=company.id, uploaded_by=user.id,
                           status="APPROVED", invoice_number=data["invoice_number"],
                           seller_gstin=SELLER, raw_json={}))
            db.commit()
        job, iid, uid, cid = invoice.job_id, invoice.id, user.id, company.id
        invoice_service.process_invoice_background(job, b"fixture", "application/pdf", uid, cid)
        db.expire_all()
        status = asyncio.run(get_scan_status(job, user, db))
        assert status.status.upper() == "FAILED"
        assert status.invoice_number == data["invoice_number"]
        assert len(status.items) == 4
        assert status.review_reason == ("GSTIN_MISMATCH" if mismatch else "DUPLICATE")
        kept = asyncio.run(keep_invoice(str(iid), user, db))
        assert kept.status == "PENDING_REVIEW"
        assert kept.total == Decimal("54004")
        assert len(kept.items) == 4
        assert db.get(Invoice, iid).status == "PENDING_REVIEW"
        assert db.query(InvoiceItem).filter_by(invoice_id=iid).count() == 4
        assert asyncio.run(get_scan_status(job, user, db)).status == "PENDING_REVIEW"


def test_duplicate_keep_anyway(monkeypatch):
    _recovery(monkeypatch, False)


def test_gstin_mismatch_recovery(monkeypatch):
    _recovery(monkeypatch, True)
