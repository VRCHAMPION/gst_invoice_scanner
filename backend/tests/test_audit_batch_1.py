from importlib.metadata import version


def test_audit_003_patched_dependencies():
    assert tuple(map(int, version("python-multipart").split("."))) >= (0, 0, 27)
    assert tuple(map(int, version("Pillow").split("."))) >= (12, 2, 0)


def test_audit_002_never_links_by_email():
    import uuid
    import pytest
    from fastapi import HTTPException
    from auth import _sync_user
    from models import User
    from conftest import TestingSessionLocal
    with TestingSessionLocal() as db:
        email = f"{uuid.uuid4()}@example.com"
        original = User(id=uuid.uuid4(), email=email, role="owner")
        db.add(original)
        db.commit()
        with pytest.raises(HTTPException) as exc:
            _sync_user(str(uuid.uuid4()), email, {}, db)
        assert exc.value.status_code == 409
        assert _sync_user(str(original.id), email, {}, db).id == original.id


def test_audit_019_requires_issuer_expiry_audience_and_subject():
    import time, uuid, pytest
    from jose import jwt
    from fastapi import HTTPException
    from auth import decode_access_token, SECRET_KEY, SUPABASE_URL
    claims = {"iss": SUPABASE_URL + "/auth/v1", "aud": "authenticated",
              "exp": int(time.time()) + 60, "sub": str(uuid.uuid4()), "email": "test@example.com"}
    assert decode_access_token(jwt.encode(claims, SECRET_KEY, algorithm="HS256"))["sub"] == claims["sub"]
    for key in ("iss", "aud", "exp", "sub"):
        bad = dict(claims)
        del bad[key]
        with pytest.raises(HTTPException) as exc:
            decode_access_token(jwt.encode(bad, SECRET_KEY, algorithm="HS256"))
        assert exc.value.status_code == 401
    for key, value in (("iss", "https://wrong.example"), ("aud", "anon"), ("exp", 1)):
        with pytest.raises(HTTPException):
            decode_access_token(jwt.encode({**claims, key: value}, SECRET_KEY, algorithm="HS256"))


def test_audit_001_cookie_csrf_requires_origin_and_matching_tokens():
    from starlette.requests import Request
    from auth import csrf_allowed, csrf_token, ALLOWED_ORIGINS
    token = "synthetic-session"
    csrf = csrf_token(token)
    origin = sorted(ALLOWED_ORIGINS)[0]
    def req(origin_value, header, cookie=csrf):
        headers = [(b"cookie", f"sb_session={token}; sb_csrf={cookie}".encode())]
        if origin_value:
            headers.append((b"origin", origin_value.encode()))
        if header:
            headers.append((b"x-csrf-token", header.encode()))
        return Request({"type": "http", "method": "POST", "path": "/api/invoices/x/approve", "headers": headers})
    assert csrf_allowed(req(origin, csrf))
    assert not csrf_allowed(req("https://untrusted.example", csrf))
    assert not csrf_allowed(req(origin, None))
    assert not csrf_allowed(req(origin, csrf, "wrong"))
    assert not csrf_allowed(req(None, csrf))


def test_audit_004_ocr_queue_rejects_when_full(monkeypatch):
    import pytest
    from threading import BoundedSemaphore
    from fastapi import HTTPException
    from routers import invoices
    monkeypatch.setattr(invoices, "ocr_slots", BoundedSemaphore(2))
    invoices.reserve_ocr_slot()
    invoices.reserve_ocr_slot()
    with pytest.raises(HTTPException) as exc:
        invoices.reserve_ocr_slot()
    assert exc.value.status_code == 429
    invoices.ocr_slots.release()
    invoices.reserve_ocr_slot()


def test_audit_004_pixel_and_page_limits(monkeypatch):
    import pytest, fitz
    from parser import check_pixel_budget, extract_document
    with pytest.raises(ValueError):
        check_pixel_budget(5000, 5000)
    monkeypatch.setenv("MAX_PDF_PAGES", "1")
    with fitz.open() as doc:
        doc.new_page()
        doc.new_page()
        data = doc.tobytes()
    with pytest.raises(ValueError):
        extract_document(data, "application/pdf")


def test_audit_005_approval_requires_owner_override():
    import uuid, pytest
    from types import SimpleNamespace
    from fastapi import HTTPException
    from routers.invoices import ApprovalRequest, enforce_approval_checks, approval_validation_errors
    invoice = SimpleNamespace(raw_json={}, invoice_number="TEST", invoice_date="invalid",
        seller_name="Seller", seller_gstin=None, buyer_name="Buyer", buyer_gstin=None,
        subtotal=100, cgst=9, sgst=9, igst=0, total=None)
    errors = approval_validation_errors(invoice, None)
    assert errors
    user = SimpleNamespace(id=uuid.uuid4(), role="employee")
    with pytest.raises(HTTPException) as exc:
        enforce_approval_checks(invoice, user, errors, None)
    assert exc.value.status_code == 409
    with pytest.raises(HTTPException) as exc:
        enforce_approval_checks(invoice, user, errors, ApprovalRequest(override_reason="reviewed"))
    assert exc.value.status_code == 403
    user.role = "owner"
    enforce_approval_checks(invoice, user, errors, ApprovalRequest(override_reason="reviewed"))
    assert invoice.raw_json["approval_override"]["reason"] == "reviewed"


def test_audit_009_rechecks_duplicate_after_edit():
    import uuid
    from datetime import date
    from conftest import TestingSessionLocal
    from models import Company, User, Invoice
    from routers.invoices import refresh_duplicate_flag
    with TestingSessionLocal() as db:
        suffix = uuid.uuid4().hex
        company = Company(name="duplicate-" + suffix)
        db.add(company); db.flush()
        user = User(email=suffix + "@example.com", role="owner", company_id=company.id)
        db.add(user); db.flush()
        fields = dict(company_id=company.id, uploaded_by=user.id, seller_gstin="27AABCU9603R1ZM", invoice_date=date.today().isoformat(), status="PENDING_REVIEW", raw_json={})
        from validator import validate_gstin
        fields["seller_gstin"] = next("27AABCU9603R1Z" + c for c in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ" if validate_gstin("27AABCU9603R1Z" + c)["valid"])
        original = Invoice(invoice_number="ABC-1", **fields)
        edited = Invoice(invoice_number="ABC-2", **fields)
        db.add_all([original, edited]); db.commit()
        edited.invoice_number = " abc-1 "
        assert refresh_duplicate_flag(db, edited).id == original.id
        assert edited.is_duplicate == str(original.id)
        edited.invoice_number = "ABC-3"
        assert refresh_duplicate_flag(db, edited) is None
        assert edited.is_duplicate is None


def test_audit_006_itc_counts_only_inward_invoice_period():
    import uuid
    from datetime import date, datetime
    from conftest import TestingSessionLocal
    from models import Company, User, Invoice
    from routers.analytics import _build_itc_summary
    with TestingSessionLocal() as db:
        suffix = uuid.uuid4().hex
        company = Company(name="itc-" + suffix, gstin="27AABCU9603R1ZN")
        db.add(company); db.flush()
        user = User(email=suffix + "@example.com", role="owner", company_id=company.id)
        db.add(user); db.flush()
        vendor = "27AABCS1429B1ZU"
        for seller, buyer, day, tax in ((vendor, company.gstin, "2026-12-03", 18),
                (company.gstin, vendor, "2026-12-03", 90), (vendor, company.gstin, "2026-11-03", 9)):
            db.add(Invoice(company_id=company.id, uploaded_by=user.id, status="APPROVED", seller_name="Vendor",
                seller_gstin=seller, buyer_gstin=buyer, invoice_date=day, igst=tax, created_at=datetime(2026, 12, 17)))
        db.commit()
        result = _build_itc_summary(db, company.id, today=date(2026, 12, 17))
        assert result.current_month.total_itc == 18
        assert result.percentage_change == 100
        assert len(result.supplier_breakdown) == 1


def test_audit_007_vendor_invoice_url_takes_precedence_over_cached_result():
    from test_live_bugs import _node
    _node(r"""
const fs=require('fs'), vm=require('vm'), assert=require('assert');
let calls=[];const ctx=vm.createContext({window:{authReady:Promise.resolve({company_id:'c'}),location:{search:'?id=new-id'}},document:{addEventListener(){}},URLSearchParams,sessionStorage:{getItem:()=>JSON.stringify({id:'stale'})},getApiUrl:p=>p,apiFetch:async p=>{calls.push(p);return {ok:true,json:async()=>({id:'new-id'})}}});
vm.runInContext(fs.readFileSync('frontend/js/results.js','utf8'),ctx);
(async()=>{assert.strictEqual((await ctx.loadResultData()).id,'new-id');assert.deepStrictEqual(calls,['/api/invoices/new-id']);})().catch(e=>{console.error(e);process.exitCode=1});
""")


def test_audit_023_onboarding_waits_for_auth():
    from test_live_bugs import _node
    _node(r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert');
let resolve,init,active=[];const authReady=new Promise(r=>resolve=r);
const element=id=>({classList:{add:x=>active.push(id),remove(){}},addEventListener(){}});
const ctx=vm.createContext({window:{authReady},document:{addEventListener:(e,f)=>init=f,getElementById:element},sessionStorage:{getItem:()=>null}});
vm.runInContext(fs.readFileSync('frontend/js/page-onboarding.js','utf8'),ctx);
(async()=>{const task=init();await Promise.resolve();assert.deepStrictEqual(active,[]);resolve({role:'owner'});await task;assert.deepStrictEqual(active,['ownerView']);})().catch(e=>{console.error(e);process.exitCode=1});
""")


def test_audit_008_history_server_counts_and_pagination():
    import uuid, asyncio
    from conftest import TestingSessionLocal
    from models import Company, User, Invoice
    from routers.invoices import get_invoices
    with TestingSessionLocal() as db:
        suffix = uuid.uuid4().hex
        company = Company(name="history-" + suffix)
        db.add(company); db.flush()
        user = User(email=suffix+"@example.com", role="owner", company_id=company.id)
        db.add(user); db.flush()
        db.add_all([Invoice(company_id=company.id, uploaded_by=user.id, status="FAILED" if i < 10 else "APPROVED") for i in range(250)])
        db.commit()
        first = asyncio.run(get_invoices(user, db, page=1, limit=200))
        second = asyncio.run(get_invoices(user, db, page=2, limit=200))
        assert first.total == second.total == 250
        assert first.failed_count == 10 and first.success_count == 240
        assert len(first.items) == 200 and len(second.items) == 50
        assert not ({i.id for i in first.items} & {i.id for i in second.items})


def test_audit_008_bulk_export_fetches_all_pages():
    from test_live_bugs import _node
    _node(r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert');let calls=[];
const ctx=vm.createContext({document:{addEventListener(){}},URLSearchParams,getApiUrl:p=>p,apiFetch:async url=>{const p=Number(new URL('https://test.invalid'+url).searchParams.get('page'));calls.push(p);return {ok:true,json:async()=>({total:250,items:Array.from({length:p===1?200:50},(_,i)=>({id:(p-1)*200+i}))})}}});
vm.runInContext(fs.readFileSync('frontend/js/history.js','utf8'),ctx);
(async()=>{assert.strictEqual((await ctx.fetchAllMatching(new URLSearchParams(),250)).length,250);assert.deepStrictEqual(calls,[1,2]);})().catch(e=>{console.error(e);process.exitCode=1});
""")


def test_audit_015_due_dates_never_used_as_invoice_dates():
    from rules_parser import parse_header
    assert parse_header("Due Date: 20/12/2026\nInvoice Date: 10/12/2026")["invoice_date"] == "2026-12-10"
    assert parse_header("Due Date: 20/12/2026")["invoice_date"] is None
    assert parse_header("Delivery Date: 20/12/2026\nOrder Date: 09/12/2026")["invoice_date"] is None
    assert parse_header("Invoice No: TEST-1 Date: 10/12/2026 Due Date: 20/12/2026")["invoice_date"] == "2026-12-10"


def test_audit_018_malformed_export_items_return_422():
    import pytest
    from fastapi.testclient import TestClient
    from main import app
    from auth import get_current_user
    from types import SimpleNamespace
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="test")
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            for items in ([1], "not a list", [{"description": {"invalid": True}}]):
                response = client.post("/api/export?format=xlsx", json={"invoice_number": "TEST", "items": items})
                assert response.status_code == 422, response.text
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_audit_011_only_owner_sees_webhook_url():
    import uuid, asyncio
    from conftest import TestingSessionLocal
    from models import Company, User
    from routers.companies import get_my_companies
    with TestingSessionLocal() as db:
        suffix = uuid.uuid4().hex
        company = Company(name="webhook-"+suffix, webhook_url="https://receiver.invalid/secret")
        db.add(company); db.flush()
        owner = User(email="o"+suffix+"@example.com", role="owner", company_id=company.id)
        employee = User(email="e"+suffix+"@example.com", role="employee", company_id=company.id)
        db.add_all([owner, employee]); db.commit()
        assert asyncio.run(get_my_companies(owner, db))[0].webhook_url == company.webhook_url
        assert asyncio.run(get_my_companies(employee, db))[0].webhook_url is None


def test_audit_022_edited_seller_creates_corrected_vendor():
    import uuid, asyncio
    from conftest import TestingSessionLocal
    from models import Company, User, Invoice, Vendor
    from routers.invoices import update_invoice, InvoiceUpdateRequest
    with TestingSessionLocal() as db:
        suffix = uuid.uuid4().hex
        company = Company(name="seller-"+suffix)
        db.add(company); db.flush()
        user = User(email=suffix+"@example.com", role="owner", company_id=company.id)
        db.add(user); db.flush()
        invoice = Invoice(company_id=company.id, uploaded_by=user.id, status="PENDING_REVIEW", raw_json={},
                          seller_gstin="27AABCU9603R1ZN", seller_name="Old")
        db.add(invoice); db.commit()
        asyncio.run(update_invoice(str(invoice.id), InvoiceUpdateRequest(seller_gstin="27aabcs1429b1zu", seller_name="Corrected"), user, db))
        corrected = db.query(Vendor).filter_by(company_id=company.id, gstin="27AABCS1429B1ZU").one()
        assert corrected.name == "Corrected"
        assert invoice.seller_gstin == corrected.gstin
        assert invoice.raw_json["seller_gstin"] == corrected.gstin


def test_production_does_not_register_public_api_docs(tmp_path):
    import os, subprocess, sys
    from pathlib import Path
    backend = Path(__file__).resolve().parents[1]
    env = {**os.environ, "IS_PRODUCTION": "true", "DATABASE_URL": f"sqlite:///{tmp_path / 'docs-test.db'}",
           "SUPABASE_JWT_SECRET": "synthetic-test-key", "SUPABASE_URL": "https://test.invalid"}
    code = "from main import app; paths = {r.path for r in app.routes}; assert not paths & {'/docs', '/redoc', '/openapi.json', '/docs/oauth2-redirect'}"
    result = subprocess.run([sys.executable, "-c", code], cwd=backend, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
