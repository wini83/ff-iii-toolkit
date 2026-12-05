"""Extract comparable evidence from Alior PDF and imported Firefly descriptions."""

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

_CARD_HEADER = re.compile(
    r"^transakcja kartą (?:debetową(?: z cashback)?|kredytową)(?=[ ,]|$)"
)
_CARD_DETAILS = re.compile(
    r"(?<!\w)[0-9]{4} [x*]{4} [x*]{4} [0-9]{4}(?!\w)"
    r"|\b(?:data transakcji|kwota w walucie rozliczeniowej|kod mcc):"
)
_BLIK_HEADERS = (
    "blik - płatność w internecie",
    "płatność blik w internecie",
    "transakcja blik w internecie",
)
_GENERIC_BLIK_TITLES = {
    "blik",
    "płatność blik",
    "transakcja blik",
    "płatność blik online",
    "płatność blik w sklepie",
    "płatność blik w terminalu",
}
_ACCOUNT_PREFIX = re.compile(r"^(?:pl *)?(?:[0-9]{26}|[0-9]{2}(?: [0-9]{4}){6}) +")
_DOMAIN = r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}"
_BLIK_DOMAIN = re.compile(rf"(?:^|## *)({_DOMAIN})(?=[ /]|$)")
_BLIK_REFERENCE = re.compile(
    r"\bbpid: *([a-z0-9]+)(?![a-z0-9-])|\b(xx[0-9]+xx#[0-9]+(?: [0-9]+)*) *(?=##)"
)
_BLIK_REFUND_HEADER = re.compile(
    r"^(?:blik - zwrot płatności|zwrot płatności blik)(?=[ ;]|$)"
)
_BLIK_REFUND_REFERENCE = re.compile(r"(?<!\w)([0-9]+) *; *płatność blik *;")
_P2P_HEADER = re.compile(r"^(?:przelew p2p|przelew na telefon blik)(?=[ ;]|$)")
_P2P_COUNTERPARTY = re.compile(r"^(.+?) +blik +przelew na telefon blik(?=[ ;]|$)")
_DOMESTIC_TRANSFER_HEADER = re.compile(r"^przelew (?:krajowy|własny)(?=[ ;]|$)")
_DOMESTIC_TRANSFER_COUNTERPARTY = re.compile(
    r"^(.+?) +nowa bankowość mobilna(?=[ ;]|$)"
)


@dataclass(frozen=True, slots=True)
class AliorDescriptionEvidence:
    """Comparison fields derived from a description kept unchanged by the caller."""

    kind: Literal[
        "card",
        "blik_online",
        "blik_generic",
        "blik_refund",
        "p2p",
        "domestic_transfer",
        "other",
    ]
    card_merchant: str | None = None
    payment_domain: str | None = None
    payment_reference: str | None = None
    counterparty_name: str | None = None
    payment_reference_kind: Literal["bpid", "order", "refund"] | None = None


def normalize_alior_description(description: str) -> AliorDescriptionEvidence:
    """Extract evidence without treating a category label as a merchant or a match."""
    title = " ".join(unicodedata.normalize("NFKC", description).casefold().split())
    if card := _CARD_HEADER.match(title):
        details = title[card.end() :].strip()
        # Imported titles use a comma before the merchant. PDF descriptions
        # put the masked card or another metadata label after the merchant.
        marker = _CARD_DETAILS.search(details)
        if marker is not None:
            details = details[: marker.start()]
        elif not details.startswith(","):
            return AliorDescriptionEvidence("card")
        return AliorDescriptionEvidence(
            "card", card_merchant=details.strip(" ,") or None
        )

    title = re.sub(r"^blik *[-–—] *", "blik - ", title)
    if refund := _BLIK_REFUND_HEADER.match(title):
        reference = _BLIK_REFUND_REFERENCE.search(title[refund.end() :])
        return AliorDescriptionEvidence(
            "blik_refund",
            payment_reference=reference[1] if reference else None,
            payment_reference_kind="refund" if reference else None,
        )

    if p2p := _P2P_HEADER.match(title):
        name = _counterparty_after_account(title[p2p.end() :], _P2P_COUNTERPARTY)
        return AliorDescriptionEvidence("p2p", counterparty_name=name)

    if domestic_transfer := _DOMESTIC_TRANSFER_HEADER.match(title):
        name = _counterparty_after_account(
            title[domestic_transfer.end() :], _DOMESTIC_TRANSFER_COUNTERPARTY
        )
        return AliorDescriptionEvidence("domestic_transfer", counterparty_name=name)

    for header in _BLIK_HEADERS:
        if title == header or title.startswith((f"{header} ", f"{header};")):
            details = _ACCOUNT_PREFIX.sub("", title[len(header) :].lstrip(" ;"))
            domains = {
                match[1].removeprefix("www.")
                for match in _BLIK_DOMAIN.finditer(details)
            }
            reference = _BLIK_REFERENCE.search(details)
            return AliorDescriptionEvidence(
                "blik_online",
                payment_domain=domains.pop() if len(domains) == 1 else None,
                payment_reference=(reference[1] or reference[2]) if reference else None,
                payment_reference_kind=("bpid" if reference[1] else "order")
                if reference
                else None,
            )
    if title in _GENERIC_BLIK_TITLES:
        return AliorDescriptionEvidence("blik_generic")
    return AliorDescriptionEvidence("other")


def _counterparty_after_account(details: str, pattern: re.Pattern[str]) -> str | None:
    details = details.lstrip(" ;")
    account = _ACCOUNT_PREFIX.match(details)
    counterparty = pattern.match(details[account.end() :]) if account else None
    return counterparty[1] if counterparty else None


def has_matching_card_merchant(
    statement: AliorDescriptionEvidence, firefly: AliorDescriptionEvidence
) -> bool:
    """Check merchant evidence independently of dates, amounts and uniqueness."""
    bank, imported = statement.card_merchant, firefly.card_merchant
    return bool(
        bank and imported and (bank == imported or bank.startswith(f"{imported} "))
    )
