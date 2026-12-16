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
