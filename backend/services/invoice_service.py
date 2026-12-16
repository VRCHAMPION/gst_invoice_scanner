"""
invoice_service.py - Background invoice processing and webhooks
"""
import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import ssl
import time
import socket
import uuid
from urllib.parse import urlparse

import structlog

import httpx

from parser import extract_invoice_data
from validator import repair_gstin, validate_gstin

log = structlog.get_logger()


async def _is_safe_webhook_url(webhook_url: str) -> bool:
    """Only allow https URLs whose host resolves to public IP addresses (blocks SSRF)."""
    parsed = urlparse(webhook_url)
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    try:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(parsed.hostname, parsed.port or 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            return False
    return True


async def _post_to_validated_ip(webhook_url: str, body: bytes, headers: dict[str, str]) -> int:
    """Connect to a validated public IP so DNS cannot change between check and use."""
    parsed = urlparse(webhook_url)
    if parsed.port not in (None, 443):
        raise ValueError("Webhook URLs must use port 443")

    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(parsed.hostname, 443, type=socket.SOCK_STREAM)
    public_ips = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            public_ips.append(str(ip))
    if not public_ips:
        raise ValueError("Webhook hostname does not resolve to a public IP")

    target = parsed.path or "/"
    if parsed.query:
        target += f"?{parsed.query}"
    if "\r" in target or "\n" in target or "\r" in parsed.hostname or "\n" in parsed.hostname:
        raise ValueError("Webhook URL contains invalid characters")
    request_headers = {
        **headers,
        "Host": parsed.hostname,
        "Content-Length": str(len(body)),
        "Connection": "close",
    }
    request = (
        f"POST {target} HTTP/1.1\r\n"
        + "".join(f"{key}: {value}\r\n" for key, value in request_headers.items())
        + "\r\n"
    ).encode() + body
    ssl_context = ssl.create_default_context()

    last_error = None
    for ip in public_ips:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(ip, 443, ssl=ssl_context, server_hostname=parsed.hostname),
                timeout=10.0,
            )
            try:
                writer.write(request)
                await writer.drain()
                response = await asyncio.wait_for(reader.read(64 * 1024), timeout=10.0)
            finally:
                writer.close()
                await writer.wait_closed()
            status_line = response.split(b"\r\n", 1)[0].decode("latin-1")
            return int(status_line.split(" ", 2)[1])
        except (IndexError, OSError, asyncio.TimeoutError, ValueError) as exc:
            last_error = exc

    raise ConnectionError(f"Unable to deliver webhook: {last_error}")


async def trigger_webhook(webhook_url: str, payload: dict) -> None:
    """Fire and forget webhook payload delivery."""
    if not await _is_safe_webhook_url(webhook_url):
        log.warning("webhook_blocked_unsafe_url", url=webhook_url)
        return
    try:
        body = json.dumps(payload, separators=(",", ":"), default=str).encode()
        headers = {"Content-Type": "application/json"}
        secret = os.getenv("WEBHOOK_SECRET")
        if secret:
            # Receivers verify: HMAC_SHA256(secret, f"{timestamp}.{raw_body}") == X-GST-Signature
            ts = str(int(time.time()))
            sig = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
            headers["X-GST-Timestamp"] = ts
            headers["X-GST-Signature"] = f"sha256={sig}"
        status_code = await _post_to_validated_ip(webhook_url, body, headers)
        if status_code >= 400:
            log.warning("webhook_error_response", url=webhook_url, status_code=status_code)
        else:
            log.info("webhook_triggered", url=webhook_url, status_code=status_code)
    except (httpx.RequestError, OSError, asyncio.TimeoutError, ValueError, ConnectionError) as e:
        log.error("webhook_network_error", url=webhook_url, error=str(e))
    except Exception as e:
        log.error("webhook_unexpected_failure", url=webhook_url, error=str(e))


def _create_or_update_vendor(db, company_id: uuid.UUID, seller_gstin: str, seller_name: str) -> None:
    """Create or update vendor record from invoice data."""
    from models import Vendor
    
    if not seller_gstin or not seller_name or not validate_gstin(seller_gstin)['valid']:
        return
    
    seller_gstin = seller_gstin.upper().strip()
    
    # Check if vendor exists
    vendor = db.query(Vendor).filter(
        Vendor.company_id == company_id,
        Vendor.gstin == seller_gstin
    ).first()
    
    if vendor:
        # Update existing vendor name if it changed
        if vendor.name != seller_name:
            vendor.name = seller_name
            db.commit()
    else:
        # Create new vendor
        vendor = Vendor(
            company_id=company_id,
            gstin=seller_gstin,
            name=seller_name,
            total_invoices=0,
            total_amount=0.0
        )
        db.add(vendor)
        db.commit()
        log.info("vendor_created", gstin=seller_gstin, name=seller_name)


def process_invoice_background(
    job_id: str,
    file_bytes: bytes,
    content_type: str,
    user_id: uuid.UUID,
    company_id: uuid.UUID,
) -> None:
    """
    Process invoice in background thread.
    Opens fresh DB session since BackgroundTasks run after request closes.
    """
    from database import SessionLocal
    from sqlalchemy.exc import SQLAlchemyError
    from models import Invoice, Company, User, InvoiceItem
    from line_items import FIELDS, decimal_value

    db = SessionLocal()
    try:
        data = extract_invoice_data(file_bytes, content_type)
        del file_bytes  # free RAM immediately — no longer needed

        invoice = db.query(Invoice).filter(Invoice.job_id == job_id).first()
        if not invoice:
            log.warning("invoice_record_missing", job_id=job_id)
            return

        if data.get("status") == "failed":
            invoice.status = "FAILED"
            invoice.error_message = data.get("error", "Unknown extraction failure")
            invoice.raw_json = data
            db.commit()
            return

        # Get company GSTIN for validation
        company = db.query(Company).filter(Company.id == company_id).first()
        if not company:
            invoice.status = "FAILED"
            invoice.error_message = "Company not found"
            invoice.raw_json = data
            db.commit()
            return

        company_gstin = company.gstin.upper() if company.gstin else None
        # Repair OCR misreads (e.g. '1Z' read as '12Z') before validating
        for key in ("seller_gstin", "buyer_gstin"):
            if data.get(key):
                data[key] = repair_gstin(data[key], company_gstin)
        seller_gstin = (data.get("seller_gstin") or "").upper()
        buyer_gstin = (data.get("buyer_gstin") or "").upper()

        invoice.invoice_number = data.get("invoice_number")
        invoice.invoice_date   = data.get("invoice_date")
        invoice.seller_name    = data.get("seller_name")
        invoice.seller_gstin   = data.get("seller_gstin")
        invoice.buyer_name     = data.get("buyer_name")
        invoice.buyer_gstin    = data.get("buyer_gstin")
        invoice.subtotal       = data.get("subtotal")
        invoice.cgst           = data.get("cgst")
        invoice.sgst           = data.get("sgst")
        invoice.igst           = data.get("igst")
        invoice.total          = data.get("total")
        invoice.raw_json = data
        for row in data.get("items") or []:
            values = {key: (row.get(key) if key in ("serial_number", "description", "hsn_sac", "unit") else decimal_value(row.get(key))) for key in FIELDS}
            db.add(InvoiceItem(invoice_id=invoice.id, **values))

        # Validate that either seller or buyer GSTIN matches company GSTIN
        if company_gstin:
            if seller_gstin != company_gstin and buyer_gstin != company_gstin:
                log.warning("invoice_gstin_mismatch", job_id=job_id, company_gstin=company_gstin,
                           seller_gstin=seller_gstin, buyer_gstin=buyer_gstin)
                invoice.status = "FAILED"
                invoice.error_message = "Workspace GSTIN matches neither invoice party. Correct the GSTIN or explicitly keep the invoice."
                invoice.raw_json = {**data, "review_reason": "GSTIN_MISMATCH"}
                db.commit()
                return

        # Check for duplicate invoice (by Invoice Number + Seller GSTIN)
        invoice_number = data.get("invoice_number")
        data_seller_gstin = (data.get("seller_gstin") or "").upper().strip()
        if invoice_number:
            dup_query = db.query(Invoice).filter(
                Invoice.company_id == company_id,
                Invoice.invoice_number == invoice_number,
                Invoice.status != "FAILED",
                Invoice.id != invoice.id
            )
            # If seller GSTIN is available, use composite key for stronger match
            if data_seller_gstin:
                dup_query = dup_query.filter(Invoice.seller_gstin == data_seller_gstin)

            existing = dup_query.first()
            
            if existing:
                invoice.status = "FAILED"
                invoice.is_duplicate = str(existing.id)
                uploader_name = db.query(User).filter(User.id == existing.uploaded_by).first()
                uploader_str = uploader_name.name if uploader_name else "Unknown"
                invoice.invoice_number = invoice_number
                invoice.seller_gstin = data_seller_gstin or None
                invoice.seller_name = data.get("seller_name")
                invoice.error_message = (
                    f"Duplicate invoice: #{invoice_number} from seller "
                    f"{data.get('seller_name') or data_seller_gstin or 'Unknown'} "
                    f"was already uploaded on "
                    f"{existing.created_at.strftime('%Y-%m-%d %H:%M')} by {uploader_str}"
                )
                invoice.raw_json = {**data, "review_reason": "DUPLICATE"}
                db.commit()
                log.warning("invoice_duplicate", job_id=job_id, invoice_number=invoice_number,
                           seller_gstin=data_seller_gstin, original_id=str(existing.id))
                return

        invoice.status         = "PENDING_REVIEW"  # Changed from SUCCESS to PENDING_REVIEW
        invoice.raw_json       = data
        db.commit()
        db.refresh(invoice)
        
        # Auto-create or update vendor
        _create_or_update_vendor(db, company_id, data.get("seller_gstin"), data.get("seller_name"))
        
        log.info("invoice_processed", job_id=job_id, status="pending_review")

    except SQLAlchemyError:
        db.rollback()
        log.error("invoice_database_error", job_id=job_id)
        try:
            invoice = db.query(Invoice).filter(Invoice.job_id == job_id).first()
            if invoice and invoice.status == "PROCESSING":
                invoice.status = "FAILED"
                invoice.error_message = "Database error during processing"
                db.commit()
        except SQLAlchemyError:
            db.rollback()
    except Exception as e:
        log.error("invoice_processing_failed", job_id=job_id, error_type=type(e).__name__)
        db.rollback()
        try:
            invoice = db.query(Invoice).filter(Invoice.job_id == job_id).first()
            if invoice and invoice.status == "PROCESSING":
                invoice.status = "FAILED"
                invoice.error_message = "Invoice processing failed"
                invoice.raw_json = {"error": "PROCESSING_FAILED"}
                db.commit()
        except SQLAlchemyError:
            db.rollback()
    finally:
        db.close()
