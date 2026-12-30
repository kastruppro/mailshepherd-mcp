"""Tests for ``mailshepherd_mcp.classify.patterns``."""

from __future__ import annotations

import pytest

from mailshepherd_mcp.classify.patterns import (
    CATEGORIES,
    classify_subject,
    is_protected_subject,
)


@pytest.mark.parametrize(
    "subject,expected",
    [
        # Transactional - English
        ("Invoice #4242", {"transactional"}),
        ("Your order has shipped", {"transactional"}),
        ("Password reset code", {"transactional"}),
        ("Security alert: new sign-in", {"transactional"}),
        # Transactional - Danish
        ("Faktura #161056 fra Footstore", {"transactional"}),
        ("Bookingbekræftelse", {"transactional"}),
        ("Engangsadgangskode til login", {"transactional"}),
        ("Din ordre er afsendt", {"transactional"}),
        # Personal (reply prefix anchored at start)
        ("Re: lunch tomorrow", {"personal"}),
        ("Sv: roadmap", {"personal"}),
        ("Fwd: see this", {"personal"}),
        ("Vedr: status", {"personal"}),
        # Account / membership
        ("Welcome to Substack!", {"account"}),
        ("Bekræft din konto", {"transactional", "account"}),
        ("Your account statement is ready", {"transactional", "account"}),
        ("Tilmeld dig nyhedsbrev", {"account"}),
        # Official Danish
        ("Ny meddelelse fra borger.dk", {"official"}),
        ("Skat.dk: din årsopgørelse", {"transactional", "official"}),
        ("MitID login", {"transactional", "official"}),
        # Multi-category
        ("Re: Faktura #999", {"personal", "transactional"}),
        # No match
        ("Tilbud denne uge — Spar 30%", set()),
        ("This week in Bulky", set()),
        ("", set()),
    ],
)
def test_classify_subject(subject: str, expected: set[str]) -> None:
    assert classify_subject(subject) == expected


def test_personal_prefix_must_be_at_start() -> None:
    """``Re:`` mid-subject shouldn't trigger the personal category."""
    assert "personal" not in classify_subject("Notice: Re: was sent")


@pytest.mark.parametrize(
    "word",
    # Every word that has ever stopped a purge must keep doing so.
    [
        "invoice",
        "receipt",
        "order",
        "booking",
        "reservation",
        "account",
        "password",
        "verify",
        "verification",
        "security",
        "payment",
        "contract",
        "tax",
        "legal",
        "expire",
        "expiring",
        "faktura",
        "kvittering",
        "ordre",
        "bekræft",
        "adgangskode",
        "sikkerhed",
        "betaling",
        "forny",
        "udløb",
        "action required",
        "velkommen",
        "borger.dk",
    ],
)
def test_protected_words_stay_protected(word: str) -> None:
    assert is_protected_subject(f"Important {word.upper()} notice")


@pytest.mark.parametrize("subject", ["", "Tilbud denne uge", "Re: lunch"])
def test_ordinary_subjects_are_not_protected(subject: str) -> None:
    """A reply prefix alone is no protect signal: spam uses it too."""
    assert not is_protected_subject(subject)


def test_categories_cover_all_keys() -> None:
    """The four documented category keys are all present."""
    assert set(CATEGORIES) == {
        "transactional",
        "personal",
        "account",
        "official",
    }


@pytest.mark.parametrize(
    "subject",
    [
        "Tak for dit køb",
        "Dit indkøb hos Butik A/S",
        "Vi har modtaget din bestilling",
        "Din billet til lørdag",
        "Her er dine billetter",
        "Din pakke er klar",
        "Pakken kan afhentes i dag",
        "Dine varer er afsendt",
        "Du har betalt 199 kr.",
        "Din returnering er modtaget",
        "Din regning for maj",
        "Vi har leveret dine varer",
        "Din rejseplan",
        "Din forsikring er ændret",
        "Lønseddel for maj",
        "Årsopgørelse 2026",
        "Thank you for your purchase",
        "Your e-ticket",
        "Your boarding pass",
        "Your itinerary",
        "Your statement is ready",
        "Your parcel was delivered",
        "Your transaction ID",
        "Withdrawal successful",
        "Your deposit has been received",
        "Transfer completed",
        "Your rental was ended",
        "Notice about credit note",
        "We have received your claim",
        "All set for your trip to Budapest",
        "Your web hosting has been canceled",
        "Overførsel gennemført",
        "Kreditnota 17",
        "Din rejse ABC123",
        "Din leje blev afsluttet",
        "Din booking er annulleret",
        "Opsigelse modtaget",
    ],
)
def test_purchases_and_tickets_are_protected(subject: str) -> None:
    assert is_protected_subject(subject)


@pytest.mark.parametrize(
    "subject",
    ["Nyheder fra København", "Købmandens bedste råd", "Julepakkeleg med venner"],
)
def test_words_that_only_contain_a_receipt_word_are_not_protected(
    subject: str,
) -> None:
    assert not is_protected_subject(subject)
