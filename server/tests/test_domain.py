import pytest

from app import domain


def test_demo_totals_after_correction():
    t = domain.compute_totals(20, 19, 3)
    assert (t.available, t.held, t.missing, t.over) == (16, 3, 1, 0)


def test_initial_draft_totals():
    t = domain.compute_totals(20, 19, 2)
    assert (t.available, t.held, t.missing) == (17, 2, 1)


def test_full_undamaged_and_short_delivery():
    assert domain.compute_totals(20, 20, 0).missing == 0
    short = domain.compute_totals(20, 17, 0)
    assert (short.available, short.held, short.missing) == (17, 0, 3)


def test_over_delivery_flags_review_not_missing():
    t = domain.compute_totals(20, 22, 0)
    assert t.missing == 0 and t.over == 2
    issues = domain.validate_counts(20, 22, 0)
    assert [i.code for i in issues] == ["over_delivery"] and issues[0].blocking is False


@pytest.mark.parametrize(
    "delivered,damaged,code",
    [
        (19, 25, "damage_exceeds_delivery"),
        (-1, 0, "invalid_count"),
        (19.5, 0, "invalid_count"),
        (True, 0, "invalid_count"),
    ],
)
def test_invalid_counts(delivered, damaged, code):
    assert domain.validate_counts(20, delivered, damaged)[0].code == code


def test_compute_rejects_excess_damage():
    with pytest.raises(ValueError):
        domain.compute_totals(20, 2, 3)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Unnees crate aaye hain, do damaged hain", [19, 2]),
        ("Ruko, do nahi, teen damaged hain", [2, 3]),
        ("Nineteen crates arrived, two damaged", [19, 2]),
        ("twenty one crates", [21]),
        ("उन्नीस क्रेट आए, दो खराब", [19, 2]),
        ("Haan, post kar do", []),
        ("Ruko ek second", []),
        ("१९ आए", [19]),
    ],
)
def test_extract_numbers(text, expected):
    assert [v for v, _ in domain.extract_numbers(text)] == expected


@pytest.mark.parametrize(
    "text,digits",
    [
        ("PO one-zero-four-two, tamatar ki delivery.", "1042"),
        ("po ek shunya chaar do", "1042"),
        ("PO 1042 aaya hai", "1042"),
        ("P O number one zero four seven", "1047"),
        ("order 1047", "1047"),
        ("tamatar ki delivery", None),
    ],
)
def test_extract_po_digits(text, digits):
    assert domain.extract_po_digits(text) == digits


@pytest.mark.parametrize(
    "text,verdict",
    [
        ("Haan, ab sahi hai. Receipt post karo.", "affirm"),
        ("Yes, that's right. Post it.", "affirm"),
        ("हाँ, सही है", "affirm"),
        ("Haan, post kar do", "affirm"),
        ("Chalega, post kar do", "affirm"),
        ("nahin", "negative"),
        ("Haan... nahi ruko, chaar damaged", "negative"),
        ("Haan, chaar damaged", "unclear"),
        ("Haan, solah available", "affirm"),
        ("hmm", "unclear"),
        ("", "unclear"),
    ],
)
def test_classify_consent(text, verdict):
    assert domain.classify_consent(text, {20, 19, 3, 16, 1, 0}) == verdict


def test_units():
    assert domain.normalize_unit("Crates") == "crate"
    assert domain.normalize_unit("kilo") == "kg"
    assert domain.normalize_unit("peti") == "crate"


def test_readback_lines_carry_exact_numbers():
    lines = domain.readback_lines("PO-1042", "Tomatoes", "tamatar", "crate", domain.compute_totals(20, 19, 3))
    assert (
        "16 available" in lines["hinglish"]
        and "3 inspection" in lines["hinglish"]
        and "1 missing" in lines["hinglish"]
    )
    assert "19 crates delivered" in lines["english"]
