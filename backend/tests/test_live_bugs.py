import pytest
from rules_parser import parse_header
from validator import validate_mathematics

LIVE_TEXT = """TAX INVOICE
Shree Ganesh FMCG Distributors
Shop 12, APMC Market, Vashi, Navi Mumbai, Maharashtra 400703
GSTIN: 27AABCS1429B1ZU State: Maharashtra (27)
Invoice No: SGD/24-25/1187      Date: 15-12-2026
Bill To: Patel Kirana Stores, Marol Naka, Andheri East, Mumbai 400059
GSTIN: 27AABCU9603R1ZN Place of Supply: Maharashtra (27)
Taxable Value: 49,600
CGST: 2,202
SGST: 2,202
Grand Total: 54,004
"""


def test_live_seller_buyer_names():
    data = parse_header(LIVE_TEXT)
    assert data["seller_name"] == "Shree Ganesh FMCG Distributors"
    assert data["buyer_name"] == "Patel Kirana Stores"
    assert data["seller_gstin"] == "27AABCS1429B1ZU"
    assert data["buyer_gstin"] == "27AABCU9603R1ZN"


@pytest.mark.parametrize("raw", ["15-12-2026", "15/12/2026", "15.12.2026", "15 Dec 2026"])
def test_date_label_not_financial_year(raw):
    result = parse_header("Invoice No: SGD/24-25/1187 Date: " + raw)
    assert result["invoice_number"] == "SGD/24-25/1187"
    assert result["invoice_date"] == "2026-12-15"


@pytest.mark.parametrize("raw", ["31-02-2026", "24-25/1187", "15/12/26"])
def test_invalid_dates(raw):
    assert parse_header("Invoice No: SGD/24-25/1187 Date: " + raw)["invoice_date"] is None


@pytest.mark.parametrize("cgst,sgst,buyer", [("2.5","2.5","29AABCU9603R1ZN"), (None,None,"27AABCU9603R1ZN")])
def test_omitted_header_igst_is_zero_for_intrastate(cgst, sgst, buyer):
    data = {"subtotal":"100", "cgst":cgst, "sgst":sgst, "total":"105",
            "seller_gstin":"27AABCS1429B1ZU", "buyer_gstin":buyer,
            "items":[{"quantity":"1","rate":"100","taxable_value":"100","gst_rate":"5",
                      "cgst":"2.5","sgst":"2.5","igst":"0","line_total":"105"}]}
    result = validate_mathematics(data)
    assert "Line sum igst" in result["passed"]
    assert not any("Line sum igst" in issue for issue in result["issues"])


import asyncio
import uuid
import database
from conftest import TestingSessionLocal
from models import Invoice, Vendor
from services import invoice_service
from services.duplicates import find_duplicate
from routers.invoices import keep_invoice, get_scan_status
from routers.vendors import get_vendors
from test_demo_regressions import _seed, sample_pdf
import parser


def test_live_duplicate_with_normalised_number_and_financial_year(monkeypatch):
    monkeypatch.setenv("EXTERNAL_AI_ENABLED", "false")
    monkeypatch.setattr(database, "SessionLocal", TestingSessionLocal)
    extraction = parser.extract_invoice_data(sample_pdf(), "application/pdf")
    extraction.update(parse_header(LIVE_TEXT))
    monkeypatch.setattr(invoice_service, "extract_invoice_data", lambda *args: extraction.copy())
    with TestingSessionLocal() as db:
        company, user, original = _seed(db, None)
        original.invoice_number = " sgd /24-25/1187 "
        original.invoice_date = "15/12/2026"
        original.seller_gstin = extraction["seller_gstin"]
        original.status = "PENDING_REVIEW"
        second = Invoice(job_id=uuid.uuid4().hex, company_id=company.id, uploaded_by=user.id,
                         status="PROCESSING", raw_json={})
        db.add(second)
        db.commit()
        job, iid, uid, cid = second.job_id, second.id, user.id, company.id
        assert find_duplicate(db, cid, "SGD/24-25/1187", extraction["seller_gstin"], "2025-12-15") is None
        assert find_duplicate(db, uuid.uuid4(), original.invoice_number, original.seller_gstin) is None
        invoice_service.process_invoice_background(job, b"fixture", "application/pdf", uid, cid)
        db.expire_all()
        status = asyncio.run(get_scan_status(job, user, db))
        assert status.status == "FAILED"
        assert status.review_reason == "DUPLICATE"
        assert status.invoice_number == "SGD/24-25/1187"
        assert status.seller_name == "Shree Ganesh FMCG Distributors"
        saved = asyncio.run(keep_invoice(str(iid), user, db))
        assert saved.status == "PENDING_REVIEW"
        assert len(saved.items) == 4


def test_vendor_uses_valid_seller_gstin_and_hides_invalid_legacy():
    with TestingSessionLocal() as db:
        company, user, _ = _seed(db, None)
        db.add(Vendor(company_id=company.id, gstin="27AABCS1429B1ZB", name="Legacy"))
        db.commit()
        invoice_service._create_or_update_vendor(db, company.id, "27aabcs1429b1zu", None)
        invoice_service._create_or_update_vendor(db, company.id, "27AABCS1429B1ZU", "Correct seller")
        vendors = asyncio.run(get_vendors(user, db))
        assert len(vendors) == 1
        assert vendors[0].gstin == "27AABCS1429B1ZU"
        assert vendors[0].name == "Correct seller"
        assert db.query(Vendor).filter_by(company_id=company.id).count() == 2


from auth import get_current_user
from main import app
from models import User
from schemas import CompanyUpdate
from pydantic import ValidationError


def test_workspace_gstin_settings_owner_and_blank(client):
    with TestingSessionLocal() as db:
        company, owner, _ = _seed(db, None)
        cid, uid = company.id, owner.id
        employee = User(email=uuid.uuid4().hex+"@example.com", name="Employee", role="employee", company_id=cid)
        db.add(employee)
        db.commit()
        eid = employee.id
        def auth_as(user_id):
            app.dependency_overrides[get_current_user] = lambda: db.get(User, user_id)
        auth_as(eid)
        assert client.patch("/api/companies/me", json={"gstin":"27AABCS1429B1ZU"}).status_code == 403
        auth_as(uid)
        assert client.patch("/api/companies/me", json={"gstin":"27AABCS1429B1ZB"}).status_code == 422
        response = client.patch("/api/companies/me", json={"gstin":"27AABCS1429B1ZU"})
        assert response.status_code == 200, response.text
        assert response.json()["gstin"] == "27AABCS1429B1ZU"
        response = client.patch("/api/companies/me", json={"gstin":""})
        assert response.status_code == 200 and response.json()["gstin"] is None
        app.dependency_overrides.pop(get_current_user, None)


def test_null_workspace_does_not_require_mismatch_review(monkeypatch):
    monkeypatch.setattr(database, "SessionLocal", TestingSessionLocal)
    extraction = parse_header(LIVE_TEXT)
    extraction["status"] = "completed"
    monkeypatch.setattr(invoice_service, "extract_invoice_data", lambda *args: extraction.copy())
    with TestingSessionLocal() as db:
        company, user, invoice = _seed(db, None)
        job, uid, cid = invoice.job_id, user.id, company.id
        invoice_service.process_invoice_background(job, b"fixture", "application/pdf", uid, cid)
        db.expire_all()
        assert asyncio.run(get_scan_status(job, user, db)).status == "PENDING_REVIEW"


from datetime import datetime
from schemas import InvoiceListItem
from routers.invoices import clean_upload_filename


def test_original_filename_metadata():
    with TestingSessionLocal() as db:
        company, user, invoice = _seed(db, None)
        invoice.original_filename = clean_upload_filename("C:\\fakepath\\sample_gst_invoice_demo.pdf")
        db.commit()
        assert InvoiceListItem.model_validate(invoice).original_filename == "sample_gst_invoice_demo.pdf"
        assert clean_upload_filename("../../demo.pdf") == "demo.pdf"
        assert clean_upload_filename(None) is None


def test_scan_timestamp_has_explicit_utc_offset():
    with TestingSessionLocal() as db:
        _, _, invoice = _seed(db, None)
        invoice.created_at = datetime(2026, 12, 16, 20, 35)
        assert InvoiceListItem.model_validate(invoice).model_dump(mode="json")["created_at"] == "2026-12-16T20:35:00+00:00"


import io
import os
import subprocess
from pathlib import Path
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[2]


def _node(script, tz="Asia/Kolkata"):
    result = subprocess.run(["node", "-e", script], cwd=ROOT,
                            env={**os.environ, "TZ":tz}, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def test_history_first_visit_waits_for_auth_and_fetches():
    _node("""
const fs=require('fs'), vm=require('vm'), assert=require('assert');
let ready, init, calls=[];
const authReady=new Promise(r=>ready=r);
const ctx=vm.createContext({window:{authReady},document:{addEventListener:(e,f)=>{init=f}},console});
vm.runInContext(fs.readFileSync('frontend/js/history.js','utf8'),ctx);
for (const fn of ['setupFilters','setupSorting','setupBulkExport','setupAdvancedFilters']) ctx[fn]=()=>{};
ctx.fetchVendors=async()=>calls.push('vendors');
ctx.fetchInvoices=async()=>calls.push('invoices');
(async()=>{const load=init();await Promise.resolve();assert.deepStrictEqual(calls,[]);
ready({company_id:'demo'});await load;assert.deepStrictEqual(calls.sort(),['invoices','vendors']);})().catch(e=>{console.error(e);process.exitCode=1});
""")


def test_api_fetch_waits_for_session_and_disables_cache():
    _node("""
const fs=require('fs'), vm=require('vm'), assert=require('assert');
let ready,calls=[];
const authReady=new Promise(r=>ready=r);
const window={authReady,location:{hostname:'gst-invoice-scanner.vercel.app'}};
const ctx=vm.createContext({window,sessionStorage:{getItem:()=>null},fetch:async(u,o)=>{calls.push(o);return {status:200}},
AbortController,setTimeout,clearTimeout,console});
vm.runInContext(fs.readFileSync('frontend/js/config.js','utf8'),ctx);
(async()=>{const req=window.apiFetch('/api/invoices');await Promise.resolve();assert.strictEqual(calls.length,0);
ready({company_id:'demo'});await req;assert.strictEqual(calls.length,1);assert.strictEqual(calls[0].cache,'no-store');assert.strictEqual(calls[0].credentials,'include');})().catch(e=>{console.error(e);process.exitCode=1});
""")


def test_browser_scan_timestamp_converts_utc_to_ist():
    _node("""
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const ctx=vm.createContext({});
vm.runInContext(fs.readFileSync('frontend/js/utils.js','utf8'),ctx);
const expected=new Date('2026-12-17T02:05:00+05:30').toLocaleString('en-IN');
assert.strictEqual(ctx.formatScanTime('2026-12-16T20:35:00'),expected);
assert.strictEqual(ctx.formatScanTime('2026-12-16T20:35:00Z'),expected);
assert.strictEqual(ctx.formatScanTime('2026-12-16T20:35:00+00:00'),expected);
""")


def test_styled_review_modal_and_filename_contract():
    # Frontend source contract in addition to real server recovery tests.
    source=(ROOT/"frontend/js/upload.js").read_text()
    assert "await showReviewAlert(item.file.name, result)" in source
    assert "Workspace GSTIN Mismatch" in source
    assert "confirm(\x60\${result.error_message" not in source
    assert "inv.original_filename" in source
    assert "SCAN_DATA_" not in source
    assert "/keep" in source


def test_explicit_export_buttons_and_formats(client):
    html=(ROOT/"frontend/results.html").read_text()
    assert 'id="exportExcelBtn"' in html and 'id="exportCsvBtn"' in html
    js=(ROOT/"frontend/js/results.js").read_text()
    assert "Download Excel (.xlsx)? Cancel for CSV." not in js
    assert "/api/export?format=" in js
    with TestingSessionLocal() as db:
        _, user, _ = _seed(db, None)
        uid=user.id
        app.dependency_overrides[get_current_user]=lambda: db.get(User, uid)
        data={"invoice_number":"SGD/24-25/1187","seller_name":"Shree Ganesh","total":"54004",
              "items":[{"description":"Rice","hsn_sac":"1006","quantity":"10","taxable_value":"18000"}]}
        for fmt in ("csv","xlsx"):
            response=client.post("/api/export?format="+fmt,json=data)
            assert response.status_code==200,response.text
            assert response.headers["content-disposition"].endswith("."+fmt+'"')
            if fmt=="csv":
                assert "Rice" in response.text and "hsn_sac" in response.text
            else:
                wb=load_workbook(io.BytesIO(response.content))
                assert any("Rice" in row for row in wb.active.values)
        app.dependency_overrides.pop(get_current_user,None)
