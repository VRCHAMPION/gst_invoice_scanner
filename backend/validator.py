from datetime import datetime, date
import re
from decimal import Decimal
from line_items import decimal_value

# GSTIN regex: 2-digit state code + 5 alpha + 4 digit + 1 alpha + 1 alphanum + Z + 1 alphanum
GSTIN_REGEX = re.compile(r'^[0-3][0-9][A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$')


def validate_gstin(gstin: str) -> dict:
    if not gstin:
        return {"valid": False, "message": "gstin is missing"}

    if len(gstin) != 15:
        return {"valid": False, "message": "gstin must be 15 characters long"}

    if not GSTIN_REGEX.match(gstin.upper()):
        return {"valid": False, "message": "invalid gstin format"}

    state_code = int(gstin[:2])
    if state_code < 1 or state_code > 37:
        return {"valid": False, "message": f"Invalid state code: {gstin[:2]}"}

    if not _gstin_checksum_ok(gstin.upper()):
        return {"valid": False, "message": "invalid GSTIN checksum"}
    return {"valid": True, "message": "gstin is valid"}


GST_SLABS = {Decimal(s) for s in ("0", "0.25", "3", "5", "12", "18", "28")}
TOLERANCE = Decimal("1")


def validate_mathematics(data: dict) -> dict:
    issues, passed = [], []
    items = data.get("items") or []
    def d(v):
        return decimal_value(v)
    def check(label, actual, expected):
        if actual is None or expected is None:
            issues.append(label + ": missing value")
        elif abs(actual - expected) > TOLERANCE:
            issues.append(f"{label}: expected {expected}, found {actual}")
        else:
            passed.append(label)
    sums = {k: Decimal(0) for k in ("taxable_value", "cgst", "sgst", "igst", "line_total")}
    complete = set(sums)
    for n, item in enumerate(items, 1):
        qty, rate, discount, taxable, gst = (d(item.get(k)) for k in ("quantity", "rate", "discount", "taxable_value", "gst_rate"))
        if taxable is None:
            taxable = d(item.get("amount"))
        discount = discount if discount is not None else Decimal(0)
        check(f"Line {n} taxable value", taxable, qty * rate - discount if qty is not None and rate is not None else None)
        cgst, sgst, igst = (d(item.get(k)) for k in ("cgst", "sgst", "igst"))
        modern = "taxable_value" in item or "gst_rate" in item
        if modern:
            if gst not in GST_SLABS:
                issues.append(f"Line {n}: GST slab missing or unsupported")
            else:
                passed.append(f"Line {n} GST slab")
            tax = cgst + sgst + igst if all(v is not None for v in (cgst, sgst, igst)) else None
            check(f"Line {n} tax", tax, taxable * gst / 100 if taxable is not None and gst is not None else None)
            check(f"Line {n} total", d(item.get("line_total")), taxable + tax if taxable is not None and tax is not None else None)
        for k,v in zip(sums, (taxable,cgst,sgst,igst,d(item.get("line_total")))):
            if v is None:
                complete.discard(k)
            else:
                sums[k] += v
    subtotal, cgst, sgst, igst, total = (d(data.get(k)) for k in ("subtotal", "cgst", "sgst", "igst", "total"))
    seller, buyer = (str(data.get(k) or "") for k in ("seller_gstin", "buyer_gstin"))
    same_state = len(seller) == 15 and len(buyer) == 15 and seller[:2].isdigit() and seller[:2] == buyer[:2]
    if igst is None and ((cgst is not None and sgst is not None) or same_state):
        igst = Decimal(0)
    if items:
        check("Subtotal mismatch", subtotal, sums["taxable_value"] if "taxable_value" in complete else None)
        for key, actual in (("cgst",cgst),("sgst",sgst),("igst",igst),("line_total",total)):
            if key in complete:
                check(f"Line sum {key}", actual, sums[key])
    if not items:
        issues.append("No items found in invoice")
    c,s,i = (v if v is not None else Decimal(0) for v in (cgst,sgst,igst))
    check("Total mismatch", total, subtotal+c+s+i if subtotal is not None else None)
    if c or s:
        check("CGST and SGST equality", c, s)
    if i and (c or s):
        issues.append("IGST and CGST both present (or SGST)")
    elif c or s or i:
        passed.append("No mixed IGST and CGST/SGST")
    return {"valid": not issues, "issues": issues, "passed": passed}


def validate_invoice_date(invoice_date: str) -> dict:
    if not invoice_date:
        return {"valid": False, "message": "Invoice date is missing"}

    formats = [
        "%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d",
        "%d %B %Y", "%d %b %Y", "%B %d, %Y",
    ]

    parsed_date = None
    for fmt in formats:
        try:
            parsed_date = datetime.strptime(invoice_date.strip(), fmt).date()
            break
        except ValueError:
            continue

    if not parsed_date:
        return {"valid": False, "message": f"Could not parse invoice date: '{invoice_date}'"}

    today = date.today()
    if parsed_date > today:
        return {"valid": False, "message": f"Invoice date {invoice_date} is in the future"}

    days_old = (today - parsed_date).days
    if days_old > 365:
        return {"valid": False, "message": f"Invoice is {days_old} days old — verify before processing"}
    if days_old > 90:
        return {
            "valid": True,
            "message": f"Invoice is {days_old} days old — confirm this is intentional",
            "warning": True,
        }

    return {"valid": True, "message": "Invoice date is valid"}


def validate_hsn_codes(data: dict) -> dict:
    items = data.get("items") or []
    missing_hsn = []

    for item in items:
        description = item.get("description", "Unknown item")
        hsn = item.get("hsn_sac") or item.get("hsn") or item.get("hsn_code") or None
        if not hsn or not re.fullmatch(r"(?:\d{4}|\d{6}|\d{8})", str(hsn)):
            missing_hsn.append(description)

    if missing_hsn:
        return {"valid": False, "message": f"HSN code missing or invalid for: {', '.join(missing_hsn)}"}

    return {"valid": bool(items), "message": "All items have valid HSN codes" if items else "No line items to validate"}


def detect_fraud_signals(data: dict) -> dict:
    signals = []
    items = data.get("items") or []
    total = decimal_value(data.get("total")) or Decimal(0)

    if total and total > 0 and total % 1000 == 0:
        signals.append(f"Total amount ₹{total} is a perfectly round number — verify")

    amounts = [decimal_value(item.get("taxable_value", item.get("amount"))) for item in items if item.get("taxable_value", item.get("amount")) is not None]
    if len(amounts) > 1 and len(set(amounts)) == 1:
        signals.append("All items have identical amounts — unusual pattern")

    if len(items) == 1 and total and total > 100000:
        signals.append(f"Single item invoice worth ₹{total} — verify authenticity")

    for item in items:
        qty = decimal_value(item.get("quantity")) or Decimal(0)
        if qty <= 0:
            signals.append(
                f"Item '{item.get('description', 'Unknown')}' has invalid quantity: {qty}"
            )

    return {"valid": len(signals) == 0, "signals": signals}


def calculate_health_score(data: dict) -> dict:
    score = 100
    all_issues = []
    all_warnings = []
    passed = []

    seller_gstin_result = validate_gstin(data.get("seller_gstin", ""))
    if not seller_gstin_result["valid"]:
        score -= 15
        all_issues.append(f"Seller GSTIN: {seller_gstin_result['message']}")

    else:
        passed.append("Seller GSTIN checksum")

    buyer_gstin_result = validate_gstin(data.get("buyer_gstin", ""))
    if not buyer_gstin_result["valid"]:
        score -= 15
        all_issues.append(f"Buyer GSTIN: {buyer_gstin_result['message']}")

    else:
        passed.append("Buyer GSTIN checksum")

    math_result = validate_mathematics(data)
    passed.extend(math_result["passed"])
    if not math_result["valid"]:
        score -= 20
        all_issues.extend(math_result["issues"])

    date_result = validate_invoice_date(data.get("invoice_date", ""))
    if not date_result["valid"]:
        score -= 10
        all_issues.append(f"Invoice Date: {date_result['message']}")
    elif date_result.get("warning"):
        all_warnings.append(f"Invoice Date: {date_result['message']}")

    else:
        passed.append("Invoice date")

    hsn_result = validate_hsn_codes(data)
    if not hsn_result["valid"]:
        score -= 10
        all_warnings.append(hsn_result["message"])

    else:
        passed.append("HSN format")

    fraud_result = detect_fraud_signals(data)
    if not fraud_result["valid"]:
        score -= len(fraud_result["signals"]) * 5
        all_warnings.extend(fraud_result["signals"])

    required_fields = {
        "seller_name": "Seller name",
        "buyer_name": "Buyer name",
        "invoice_number": "Invoice number",
        "invoice_date": "Invoice date",
        "total": "Total amount",
    }
    for field, label in required_fields.items():
        if not data.get(field):
            score -= 5
            all_issues.append(f"{label} is missing")

    score = max(0, score)

    if score >= 90:
        grade, status = "A", "Excellent"
    elif score >= 75:
        grade, status = "B", "Good"
    elif score >= 60:
        grade, status = "C", "Average"
    elif score >= 40:
        grade, status = "D", "Poor"
    else:
        grade, status = "F", "Critical"

    return {
        "score": score,
        "grade": grade,
        "status": status,
        "issues": all_issues,
        "warnings": all_warnings,
        "passed_checks": passed,
        "summary": f"Invoice scored {score}/100 — {status}",
    }


_GSTIN_CHARS = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _gstin_checksum_ok(gstin: str) -> bool:
    """Official GSTIN check-digit (mod 36) validation."""
    total = 0
    for i, ch in enumerate(gstin[:14]):
        value = _GSTIN_CHARS.index(ch) * (1 if i % 2 == 0 else 2)
        total += value // 36 + value % 36
    return _GSTIN_CHARS[(36 - total % 36) % 36] == gstin[14]


def repair_gstin(raw, expected=None):
    """Never force workspace identity; accept only a unique single OCR substitution."""
    if not raw:
        return raw
    s = re.sub(r"[^A-Z0-9]", "", str(raw).upper())
    if len(s) != 15 or validate_gstin(s)["valid"]:
        return s
    confusions = {"Z": "7", "7": "Z", "O": "0", "0": "O",
                  "I": "1", "1": "I", "S": "5", "5": "S", "B": "8", "8": "B"}
    candidates = set()
    for i, char in enumerate(s):
        if char in confusions:
            candidate = s[:i] + confusions[char] + s[i+1:]
            if validate_gstin(candidate)["valid"]:
                candidates.add(candidate)
    return candidates.pop() if len(candidates) == 1 else s
