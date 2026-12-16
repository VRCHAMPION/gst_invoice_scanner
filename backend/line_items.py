"""Coordinate-based invoice table extraction. No external services."""
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from statistics import median

FIELDS = ("serial_number", "description", "hsn_sac", "quantity", "unit", "rate",
          "discount", "taxable_value", "gst_rate", "cgst", "sgst", "igst", "line_total")
ALIASES = {
    "serial_number": ("sr no", "s no", "sl no", "serial", "sno", "no"),
    "description": ("item description", "description", "particulars", "item", "product"),
    "hsn_sac": ("hsn sac", "hsn", "sac"), "quantity": ("quantity", "qty"),
    "unit": ("unit", "uom"), "rate": ("unit price", "rate", "price"),
    "discount": ("discount", "disc"), "taxable_value": ("taxable value", "taxable amount", "amount"),
    "gst_rate": ("gst rate", "gst %", "tax rate", "gst"),
    "cgst": ("cgst",), "sgst": ("sgst", "utgst"), "igst": ("igst",),
    "line_total": ("line total", "total amount", "total"),
}
REQUIRED = {"description", "hsn_sac", "quantity", "rate", "taxable_value"}


def decimal_value(value):
    if value is None or value == "":
        return None
    try:
        value = re.sub(r"^(?:Rs\.?|INR|₹)\s*", "", str(value).strip(), flags=re.I)
        result = Decimal(value.replace(",", "").rstrip("%").strip())
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def money(value):
    return value.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)


def cluster_words(words):
    words = [tuple(w[:5]) for w in words if str(w[4]).strip()]
    if not words:
        return []
    tolerance = max(2, median(w[3] - w[1] for w in words) * .42)
    rows = []
    for word in sorted(words, key=lambda w: ((w[1]+w[3])/2, w[0])):
        y = (word[1] + word[3]) / 2
        if not rows or abs(y - rows[-1][0]) > tolerance:
            rows.append([y, [word]])
        else:
            rows[-1][1].append(word)
    return [sorted(row, key=lambda w: w[0]) for _, row in rows]


def row_text(row):
    return " ".join(str(w[4]) for w in row)


def header_columns(row):
    tokens = [re.sub(r"[^a-z0-9% ]", "", str(w[4]).lower()) for w in row]
    found = {}
    i = 0
    while i < len(tokens):
        hit = None
        for n in (3, 2, 1):
            phrase = " ".join(tokens[i:i+n])
            if i+n <= len(tokens):
                for field, aliases in ALIASES.items():
                    if phrase in aliases and field not in found:
                        hit = (field, n)
                        break
            if hit:
                break
        if hit:
            field, n = hit
            found[field] = row[i][0]
            i += n
        else:
            i += 1
    return sorted(found.items(), key=lambda p: p[1]) if REQUIRED <= found.keys() else None


def parse_table(words, columns=None):
    items = []
    pending = []
    for row in cluster_words(words):
        header = header_columns(row)
        if header:
            columns = header
            pending = []
            continue
        if not columns:
            continue
        text = row_text(row)
        if re.match(r"^\s*(?:taxable\s+(?:value|amount)|sub\s*total|grand\s*total|total\b|cgst\b|sgst\b|igst\b|amount in words|terms|bank\b|this is)", text, re.I):
            columns = None
            pending = []
            continue
        cells = {key: [] for key, _ in columns}
        for w in row:
            field = columns[0][0]
            for key, x in columns:
                if w[0] >= x - 4:
                    field = key
                else:
                    break
            cells[field].append(str(w[4]))
        cells = {k: " ".join(v).strip() for k, v in cells.items()}
        hsn = cells.get("hsn_sac", "")
        qty = decimal_value(cells.get("quantity"))
        rate = decimal_value(cells.get("rate"))
        taxable = decimal_value(cells.get("taxable_value"))
        desc = cells.get("description", "")
        if re.fullmatch(r"\d{4,8}", hsn) and qty is not None and rate is not None and taxable is not None:
            item = {k: None for k in FIELDS}
            item.update(serial_number=len(items)+1, description=" ".join(pending + [desc]).strip(),
                        hsn_sac=hsn, unit=cells.get("unit") or None)
            pending = []
            for key in ("quantity", "rate", "discount", "taxable_value", "gst_rate", "cgst", "sgst", "igst", "line_total"):
                val = decimal_value(cells.get(key))
                item[key] = str(val) if val is not None else None
            if item["discount"] is None:
                item["discount"] = "0"
            item["amount"] = item["taxable_value"]
            items.append(item)
        elif desc and not any(v for k, v in cells.items() if k != "description"):
            if items:
                items[-1]["description"] += " " + desc
            else:
                pending.append(desc)
    return items, columns


def complete_item_taxes(items, header):
    """Derive missing line tax allocations only from explicit header tax evidence."""
    cgst, sgst, igst = (decimal_value(header.get(k)) for k in ("cgst", "sgst", "igst"))
    intra = cgst is not None and sgst is not None and cgst > 0 and sgst > 0 and not igst
    inter = igst is not None and igst > 0 and not cgst and not sgst
    for i, item in enumerate(items, 1):
        item["serial_number"] = i
        base = decimal_value(item.get("taxable_value"))
        rate = decimal_value(item.get("gst_rate"))
        if base is not None and rate is not None and (intra or inter or rate == 0):
            tax = money(base * rate / 100)
            amounts = (money(tax/2), tax-money(tax/2), Decimal(0)) if intra else (Decimal(0), Decimal(0), tax)
            for k, value in zip(("cgst", "sgst", "igst"), amounts):
                if item.get(k) is None:
                    item[k] = str(value)
            taxes = [decimal_value(item.get(k)) for k in ("cgst", "sgst", "igst")]
            if item.get("line_total") is None and all(v is not None for v in taxes):
                item["line_total"] = str(money(base + sum(taxes)))
    return items
