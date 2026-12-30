"""Subject-line pattern categories used by protect/analyse tooling.

We split protect-worthy subjects into four orthogonal categories so an
LLM can see *why* a sender is protected, not just that they are. Each
pattern is a single regex compiled with ``re.IGNORECASE``.

Categories
----------

* **transactional** - invoices, receipts, orders, payments, security &
  password mail. The strongest "do not delete" signal. Covers Danish
  and English keywords.
* **personal** - subjects that start with a reply/forward prefix (Re:,
  Sv:, Fwd:, Vs:, …) which imply you've been part of a thread.
* **account** - welcome / signup / membership / subscription
  confirmations - important so we don't accidentally unsubscribe from
  something the user just signed up for.
* **official** - Danish public-sector / e-government keywords (Skat,
  Borger.dk, MitID, Digital Post, etc.). Almost certainly important to
  a Danish user regardless of volume.

The keyword lists are deliberately broad. False positives here are
cheap (a sender lands on the protect list and the LLM merely needs to
look at the sample subjects); false negatives are expensive (a real
invoice ends up in `MCP-Trashed`).

No list knows every receipt. So a subject without a keyword only means
"unknown", never "newsletter": ``bulk_action`` also wants an unsubscribe
link before it moves a message (``MessageRef.has_unsubscribe``).
"""

from __future__ import annotations

import re
from typing import Literal

CategoryKey = Literal["transactional", "personal", "account", "official"]


# ---------------------------------------------------------------------------
# Source keyword groups
# ---------------------------------------------------------------------------

_TRANSACTIONAL_TERMS = [
    # English
    "invoice",
    "receipt",
    "order",
    "shipment",
    "shipped",
    "delivery",
    "tracking",
    "booking",
    "reservation",
    "confirmation",
    "payment",
    "paid",
    "refund",
    "password",
    "verify",
    "verification",
    "one-time",
    "one time code",
    "otp",
    "2fa",
    "action required",
    "security",
    "sign-in",
    "sign in",
    "login",
    "renewal",
    "renew",
    "expire",
    "expiring",
    "expires",
    "contract",
    "agreement",
    "tax",
    "legal",
    "purchase",
    "ticket",
    "itinerary",
    "boarding",
    "statement",
    "billing",
    "parcel",
    "delivered",
    "insurance",
    "warranty",
    "payslip",
    "transaction",
    "withdrawal",
    "deposit",
    "transfer",
    "rental",
    "credit note",
    "your claim",
    "your trip",
    "cancel",
    # Danish. Short words are anchored: "køb" is also in "København".
    r"\b(ind)?k(ø|oe)b(et|t|te)?\b",
    "bestilling",
    "billet",
    r"\bpakke(n|nr|label)?\b",
    "afhent",
    "afsendt",
    "leveret",
    "leveres",
    "betalt",
    r"\bregning",
    r"\bretur",
    "opkræv",
    "opkraev",
    "reserver",
    "rejseplan",
    "forsikring",
    r"\bgaranti",
    "lønseddel",
    "loenseddel",
    "opgørelse",
    "opgoerelse",
    "transaktion",
    "overførsel",
    "overfoersel",
    "kreditnota",
    "din rejse",
    "din leje",
    "annuller",
    "opsig",
    "faktura",
    "kvittering",
    "ordre",
    "leverance",
    "levering",
    "forsendelse",
    "bekræft",
    "bekraeft",
    "betaling",
    "adgangskode",
    "verifik",
    "engangsadgangskode",
    "engangskode",
    "sikkerhed",
    "logind",
    "log ind",
    "forny",
    "udlb",  # "udløb" w/o accent fallback
    "udløb",
    "kontrakt",
    "aftale",
    "skat",
    "tilbagebetal",
]

_PERSONAL_PREFIXES = ["re:", "sv:", "fwd:", "fw:", "vs:", "vedr:", "videresendt:"]

_ACCOUNT_TERMS = [
    # English
    "welcome",
    "signed up",
    "account",
    "membership",
    "subscriber",
    "subscription",
    # Danish
    "velkommen",
    "tilmeld",
    "tilmelding",
    "abonnement",
    "medlem",
    "medlemsskab",
    "medlemskab",
    "bekræft.*konto",
    "bekraeft.*konto",
]

_CHARGE_TERMS = [
    # Tighter than _TRANSACTIONAL_TERMS - only subjects that indicate
    # money actually moved (or is about to move on a renewal). Used by
    # find_recurring_charges to surface forgotten subscriptions. Does
    # NOT include password / login / verify / order-shipped which are
    # transactional but not recurring charges.
    # English
    "invoice",
    "receipt",
    "payment received",
    "payment confirmation",
    "paid",
    "charged",
    "billed",
    "billing",
    "renewal",
    "renewed",
    "subscription",
    "monthly bill",
    "your bill",
    # Danish
    "faktura",
    "kvittering",
    "betalingsbek",  # "Betalingsbekræftelse"
    "betalt",
    "opkrævning",
    "opkraevning",
    "trukket fra",
    "fornyelse",
    "fornyet",
    "abonnement",
    "abonnementet",
    "månedlig betaling",
    "maanedlig betaling",
]

_OFFICIAL_TERMS = [
    # Danish public sector / e-government
    "borger.dk",
    "borgerdk",
    "skat.dk",
    "mitid",
    "nemid",
    "digital post",
    "digitalpost",
    "e-boks",
    "eboks",
    "kommune",
    "sundhed.dk",
    "sundhedsplatformen",
    "ssi.dk",
    "politi.dk",
    "udbetaling danmark",
    "udbetalingdanmark",
    "atp",
    # Generic but high-signal
    "officiel meddelelse",
    "official notice",
]


def _compile_any(terms: list[str]) -> re.Pattern[str]:
    """Compile ``(term1|term2|...)`` with IGNORECASE."""
    return re.compile("|".join(terms), re.IGNORECASE)


def _compile_prefix_any(prefixes: list[str]) -> re.Pattern[str]:
    """Compile ``^\\s*(prefix1|prefix2|...)`` - anchored to start."""
    escaped = [re.escape(p) for p in prefixes]
    return re.compile(r"^\s*(" + "|".join(escaped) + ")", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Compiled patterns + dispatch table
# ---------------------------------------------------------------------------


CATEGORIES: dict[CategoryKey, re.Pattern[str]] = {
    "transactional": _compile_any(_TRANSACTIONAL_TERMS),
    "personal": _compile_prefix_any(_PERSONAL_PREFIXES),
    "account": _compile_any(_ACCOUNT_TERMS),
    "official": _compile_any(_OFFICIAL_TERMS),
}


RECURRING_CHARGE_PATTERN: re.Pattern[str] = _compile_any(_CHARGE_TERMS)
"""Subject pattern that indicates a money-moved or renewal event.

Used by ``find_recurring_charges`` to filter messages before cadence
analysis. Tighter than ``CATEGORIES["transactional"]`` because
recurring-charge detection only wants subjects that imply a periodic
billing event - not password resets or shipment notifications which
also live in the transactional bucket."""


def classify_subject(subject: str) -> set[CategoryKey]:
    """Return every category that ``subject`` matches.

    A subject can fall into multiple categories at once (e.g. ``"Re:
    Faktura"`` is both ``personal`` and ``transactional``). Returns an
    empty set if nothing matches, which means "unknown".
    """
    if not subject:
        return set()
    out: set[CategoryKey] = set()
    for key, pat in CATEGORIES.items():
        if pat.search(subject):
            out.add(key)
    return out


PROTECT_CATEGORIES: frozenset[CategoryKey] = frozenset(
    {"transactional", "account", "official"}
)
"""Categories that stop a purge. ``personal`` is left out: spam uses reply
prefixes too, and a real reply is found in the Sent mailbox instead."""


def is_protected_subject(subject: str) -> bool:
    """``True`` if mail with this subject must not be purged.

    The one rule for "looks important". ``find_buried_important`` shows such
    senders to the user and ``bulk_action`` refuses to purge them.
    """
    return not PROTECT_CATEGORIES.isdisjoint(classify_subject(subject))
