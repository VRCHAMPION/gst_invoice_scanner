from validator import repair_gstin, validate_gstin

COMPANY = "27AABCU9603R1ZN"
OTHER = "27AABCS1429B1ZU"


def test_unique_substitution():
    assert repair_gstin("27AABCS1429B17U", COMPANY) == OTHER


def test_spaces_and_case_cleaned():
    assert repair_gstin("27 aabcu 9603 r1zn", COMPANY) == COMPANY


def test_valid_other_gstin_unchanged():
    assert validate_gstin(OTHER)["valid"]
    assert repair_gstin(OTHER, COMPANY) == OTHER


def test_extra_char_not_silently_removed():
    assert repair_gstin("27AABCS1429B12ZU", COMPANY) == "27AABCS1429B12ZU"


def test_empty():
    assert repair_gstin(None, COMPANY) is None
    assert repair_gstin("", COMPANY) == ""
