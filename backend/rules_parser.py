"""Local-first header parsing and conservative token-only AI fallback."""
import re
from datetime import datetime
from line_items import decimal_value

FIELDS = ("seller_name", "seller_gstin", "buyer_name", "buyer_gstin",
          "invoice_number", "invoice_date", "subtotal", "cgst", "sgst", "igst", "total")
GSTIN = re.compile(r"\b[0-9A-Z]{15}\b", re.I)
DATE = re.compile(r"(?<![\w/.-])(?:invoice\s+)?date\s*[:\-]?\s*(\d{1,2}(?:-\d{1,2}-|/\d{1,2}/|\.\d{1,2}\.)\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|\d{4}-\d{2}-\d{2})(?![\w/.-])", re.I)
HEADING = re.compile(r"^(?:(?:tax\s+)?invoice|original(?:\s+for\s+recipient)?|duplicate(?:\s+for\s+transporter)?|triplicate(?:\s+for\s+supplier)?|goods and services tax invoice|seller details|supplier details|bill from)\s*[:\-]?$", re.I)
DATE_FORMATS = ("%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d %b %Y", "%d %B %Y", "%Y-%m-%d")


def normalise_date(value):
    if not value:
        return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(str(value).strip(), fmt).date().isoformat()
        except ValueError:
            continue
    return None
AMOUNT = re.compile(r"(?<![\w.])(?:\d{1,3}(?:,\d{2,3})+|\d+)(?:\.\d{1,4})?(?![\w.%])")
ANCHORS = {
    "subtotal": r"(?:taxable\s+(?:value|amount)(?:\s*\(subtotal\))?|sub\s*total|net\s+taxable)",
    "cgst": r"(?:CGST|C-GST|central\s+(?:tax|GST))",
    "sgst": r"(?:SGST|S-GST|UTGST|state\s+(?:tax|GST))",
    "igst": r"(?:IGST|I-GST|integrated\s+(?:tax|GST))",
    "total": r"(?:grand\s+total|invoice\s+total|total\s+invoice\s+value|amount\s+payable)",
}
SELLER = re.compile(r"^\s*(?:seller(?:\s+details)?|supplier(?:\s+details)?|bill\s+from|sold\s+by)\s*:?\s*(.*)$", re.I)
BUYER = re.compile(r"^\s*(?:buyer(?:\s+details)?|customer(?:\s+details)?|bill\s+to|billed\s+to|recipient)\s*:?\s*(.*)$", re.I)
GST_LABEL = re.compile(r"\bGSTIN\s*[:\-]?\s*([A-Z0-9]{15})\b", re.I)


def _amount(line, anchor):
    match = re.match(r"^\s*" + anchor + r"\s*(?:@?\s*\d+(?:\.\d+)?\s*%)?\s*[:\-]?\s*(?:Rs\.?|INR|₹)?\s*(.+)$", line, re.I)
    if not match:
        return None
    tail = match.group(1)
    # A table header or data line is not a summary amount.
    if re.search(r"\b(?:HSN|qty|quantity|rate|GST\s*%)\b", tail, re.I):
        return None
    vals = AMOUNT.findall(tail)
    if len(vals) != 1 or "%" in tail:
        return None
    amount = decimal_value(vals[0])
    return str(amount) if amount is not None else None


def extract_invoice_date(lines):
    # Prefer explicit invoice dates regardless of document order.
    explicit = re.compile(DATE.pattern.replace(r"(?:invoice\s+)?", r"invoice\s+"), re.I)
    for line in lines:
        for match in explicit.finditer(line):
            value = normalise_date(match.group(1))
            if value:
                return value
    # Accept only a standalone Date label or Date following an invoice/bill number.
    # Do not match arbitrary "... Date" labels (due, delivery, order, payment, etc.).
    generic = re.compile(DATE.pattern.replace(r"(?:invoice\s+)?", ""), re.I)
    for line in lines:
        for match in generic.finditer(line):
            prefix = line[:match.start()].strip(" |")
            if prefix and not re.fullmatch(r"(?:invoice|bill)\s*(?:no\.?|number|#)\s*[:#\-]?\s*[A-Z0-9][A-Z0-9/_\-]*", prefix, re.I):
                continue
            value = normalise_date(match.group(1))
            if value:
                return value
    return None


def parse_header(text):
    result = dict.fromkeys(FIELDS)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    result["invoice_date"] = extract_invoice_date(lines)
    role = None
    # Unlabelled supplier masthead: first non-heading line before first GSTIN.
    for line in lines:
        if GST_LABEL.search(line) or BUYER.match(line):
            break
        if HEADING.fullmatch(line) or re.search(r"\b(?:invoice\s*(?:no|number|date)|date|phone|email|address)\s*[:#]", line, re.I):
            continue
        if "|" not in line and not SELLER.match(line):
            result["seller_name"] = line.split(",", 1)[0].strip()
            break
    for line in lines:
        # Columns emitted as pipe-separated blocks for side-by-side parties.
        parts = [p.strip() for p in line.split(" | ")]
        if len(parts) == 2 and SELLER.match(parts[0]) and BUYER.match(parts[1]):
            role = "both"
            for who, part, pat in (("seller", parts[0], SELLER), ("buyer", parts[1], BUYER)):
                name = pat.match(part).group(1).strip()
                if name:
                    result[who+"_name"] = name.split(",", 1)[0].strip() if who == "buyer" else name
            continue
        if role == "both" and len(parts) == 2:
            for who, part in zip(("seller", "buyer"), parts):
                m = GST_LABEL.search(part)
                if m:
                    result[who+"_gstin"] = m.group(1).upper()
                elif not result[who+"_name"] and not re.search(r"GSTIN|address|phone|invoice|HSN", part, re.I):
                    result[who+"_name"] = part
        for who, pat in (("seller", SELLER), ("buyer", BUYER)):
            m = pat.match(line)
            if m and " | " not in line:
                role = who
                name = m.group(1).strip()
                if name and not GST_LABEL.search(name):
                    result[who+"_name"] = name.split(",", 1)[0].strip() if who == "buyer" else name
                break
        else:
            m = GST_LABEL.search(line)
            if m and role in ("seller", "buyer"):
                result[role+"_gstin"] = m.group(1).upper()
            elif m and role is None and not result["seller_gstin"]:
                result["seller_gstin"] = m.group(1).upper()
            elif role in ("seller", "buyer") and not result[role+"_name"] and not re.search(r"GSTIN|address|phone|invoice|HSN|taxable|date", line, re.I):
                result[role+"_name"] = line
        match = re.search(r"\b(?:invoice\s*(?:no\.?|number|#)|bill\s*(?:no\.?|number))\s*[:#\-]?\s*([A-Z0-9][A-Z0-9/_\-]*)", line, re.I)
        if match:
            result["invoice_number"] = match.group(1)
        for key, anchor in ANCHORS.items():
            val = _amount(line.replace(" | ", " "), anchor)
            if val is not None:
                result[key] = val
    # Unlabelled GSTIN order is used only when there are exactly two candidates.
    candidates = list(dict.fromkeys(m.group(1).upper() for m in GST_LABEL.finditer(text)))
    if len(candidates) == 2:
        for k, v in zip(("seller_gstin", "buyer_gstin"), candidates):
            if not result[k]:
                result[k] = v
    return result


# Only structural words are sent unmasked. Everything else, including all
# numbers, unknown labels, party names, addresses and bank information, is
# replaced with an opaque token. The model can associate a token with a label,
# not inspect its contents. Raw invoice text is never included in the request.
SAFE = set("seller supplier buyer customer recipient bill billed sold from to details name gstin invoice no number date taxable value amount subtotal net cgst sgst igst utgst central state integrated tax gst grand total payable hsn qty quantity rate discount description item unit phone address bank account ifsc".split())
TOKEN = re.compile(r"\bTOKEN_\d{5}\b")


def tokenise(text):
    mapping = {}
    def replace(m):
        word = m.group(0)
        if word.lower() in SAFE:
            return word.lower()
        token = "TOKEN_%05d" % len(mapping)
        mapping[token] = word
        return token
    # Retain only whitespace and harmless separators; tokenise every other span.
    redacted = re.sub(r"[^\s:|]+", replace, text[:8000])
    return redacted, mapping


def restore_field(value, mapping):
    if not isinstance(value, str):
        return None
    pieces = value.split()
    if not pieces or any(p not in mapping for p in pieces):
        return None
    return " ".join(mapping[p] for p in pieces)
