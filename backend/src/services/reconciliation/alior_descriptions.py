"""Extract comparable evidence from Alior PDF and imported Firefly descriptions."""

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

_CARD_HEADER = re.compile(
    r"^transakcja kartą (?:debetową(?: z cashback)?|kredytową)(?=[ ,]|$)", re.IGNORECASE
)
_CARD_DETAILS = re.compile(
    r"(?<!\w)[0-9]{4} [x*]{4} [x*]{4} [0-9]{4}(?!\w)"
    r"|\b(?:data transakcji|kwota w walucie rozliczeniowej|kod mcc) *:",
    re.IGNORECASE,
)
_CARD_MCC = re.compile(r"\bkod mcc *: *([0-9]{4})(?= |$)", re.IGNORECASE)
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
_ACCOUNT_PREFIX = re.compile(
    r"^(?:pl *)?(?:[0-9]{26}|[0-9]{2}(?: [0-9]{4}){6}) +", re.IGNORECASE
)
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}")
_BLIK_DOMAIN_SEPARATOR = re.compile(r"#{2,}")
_ONLINE_FIELD_SEPARATOR = "#online#"
_WEB_PURCHASE_SUFFIX = " web_purchase"
_BLIK_REFERENCE = re.compile(
    r"\bbpid: *([a-z0-9]+)(?![a-z0-9-])|\b(xx[0-9]+xx#[0-9]+(?: [0-9]+)*) *(?=##)"
)
_BLIK_PURCHASE_METADATA = re.compile(
    r"\bblik (?:"
    r"order [0-9]+ from\b"
    r"|/opt/[a-z0-9]+/{2,}(?= xx[0-9]+xx#)"
    r"|/opt/iu/(?P<payment_id>[a-z0-9]+)/{2,} +(?P=payment_id)# *(?=##)"
    r"|payment-[0-9]+(?= *#{2,})"
    r"|opłata za bilet [0-9a-f]+\.[0-9a-f]+(?= *#{2,})"
    r"|spłata raty [a-z0-9]+- *[0-9]+(?= *#{2,})"
    # Alior can print 11 hex digits in the last segment. The identifier only
    # marks where the recipient details end.
    r"|[0-9a-f]{8}(?:- *[0-9a-f]{4}){3}- *[0-9a-f]{11,12}(?= +#{2,})"
    r")"
)
_BLIK_REFUND_HEADER = re.compile(
    r"^(?:blik - zwrot płatności|zwrot płatności blik)(?=[ ;]|$)"
)
_BLIK_REFUND_REFERENCE = re.compile(r"(?<!\w)([0-9]+) *; *płatność blik *;")
_BLIK_REFUND_DETAILS = re.compile(r"^([0-9]+) *; *płatność blik *; *zwrot\b")
_BLIK_CASHBACK_HEADER = re.compile(r"^blik - wypłata przez terminal(?= |$)")
_BLIK_CASHBACK_REFERENCE = re.compile(
    r"(?<!\w)([0-9]+) *; *płatność blik z cashbac *k *; *obciążenie\b"
)
_P2P_HEADER = re.compile(
    r"^(?:przelew p2p|przelew na telefon blik)(?=[ ;]|$)", re.IGNORECASE
)
_P2P_DETAILS = re.compile(r"^(.+?) +blik +(.+)$", re.IGNORECASE)
_GENERIC_P2P_TITLES = {"przelew p2p", "przelew na telefon blik"}
_DOMESTIC_TRANSFER_HEADER = re.compile(
    r"^(?:przelew (?:krajowy|własny|w ramach banku na rach obcy)"
    r"|przelew express elixir|zlecenie stałe|spłata kredytu)(?=[ ;]|$)",
    re.IGNORECASE,
)
_DOMESTIC_TRANSFER_COUNTERPARTY = re.compile(
    r"^(.+?) +(?:nowa bankowość mobilna|(?:nowa )?bankowość internetowa)(?: +(.+)|$)",
    re.IGNORECASE,
)
_OBA_REFERENCE = r"oba[a-z0-9]{14}"
_REVOLUT_TOPUP = re.compile(rf"(?:oba topup from .+ )?({_OBA_REFERENCE})")
_MUNICIPAL_HEADER = re.compile(
    r"^zakup biletu (?:komunikacji miejskiej|parkingowego)\b"
)
_MUNICIPAL_REFERENCE = re.compile(r"\bab[0-9]{15,30}\b")
_INTEREST_TITLE = re.compile(
    r"^kapitalizacja odsetek (?:negacr: *[0-9]*[.,][0-9]+ +)?(odsetki od .+)$"
)
_PERIODIC_FEE_TITLE = re.compile(r"^pobranie opłat okresowych +(.+)$")
_EXPRESS_FEE_TITLE = re.compile(
    r"^opłaty i prowizje(?: +nowa bankowość mobilna| *[-–—]) +(przelew express elixir)$"
)


@dataclass(frozen=True, slots=True)
class AliorDescriptionEvidence:
    """Comparison fields derived from a description kept unchanged by the caller."""

    kind: Literal[
        "card",
        "blik_online",
        "blik_generic",
        "blik_refund",
        "blik_cashback",
        "p2p",
        "domestic_transfer",
        "other",
    ]
    card_merchant: str | None = None
    merchant_category_code: str | None = None
    payment_domain: str | None = None
    payment_domain_from_statement_field: bool = False
    payment_domain_from_online_field: bool = False
    has_conflicting_payment_domains: bool = False
    has_invalid_payment_domain: bool = False
    blik_recipient_details: str | None = None
    blik_merchant_label: str | None = None
    payment_reference: str | None = None
    counterparty_name: str | None = None
    counterparty_display_name: str | None = None
    payment_reference_kind: Literal["bpid", "order", "refund", "cashback"] | None = None
    operation_title: str | None = None
    municipal_reference: str | None = None
    transfer_reference: str | None = None


def _payment_domain(host: str) -> str | None:
    domain = host.removeprefix("www.")
    if (
        len(domain) <= 253
        and _DOMAIN.fullmatch(domain)
        and all(len(label) <= 63 for label in domain.split("."))
    ):
        return domain
    return None


def _first_host(details: str) -> str:
    return details.strip().partition(" ")[0].partition("/")[0]


def _strip_web_scheme(details: str) -> str:
    if details.replace(" ", "").startswith(("http://", "https://")):
        return details.split("/", 2)[2]
    return details


def _blik_web_field_domains(host: str) -> set[str]:
    address = _strip_web_scheme(host)
    hostname, path_separator, _ = address.partition("/")
    if address != host and not path_separator:
        # A PDF can cut off a URL before the end of the hostname.
        return set()
    parts = hostname.split()
    if len(parts) > 1:
        complete = {domain for part in parts if (domain := _payment_domain(part))}
        if len(complete) > 1:
            return complete
        if _payment_domain(parts[0]):
            # A complete hostname followed by unknown text is ambiguous.
            return set()

    return {domain} if (domain := _payment_domain("".join(parts))) else set()


def _blik_payment_domains(
    details: str, *, statement: bool
) -> tuple[set[str], bool, bool]:
    if statement and details.endswith(_WEB_PURCHASE_SUFFIX):
        _, separator, host = details.removesuffix(_WEB_PURCHASE_SUFFIX).rpartition("#")
        domains = _blik_web_field_domains(host) if separator else set()
        return domains, not domains, len(domains) == 1

    intro, *fields = _BLIK_DOMAIN_SEPARATOR.split(details)
    domains = {initial} if (initial := _payment_domain(_first_host(intro))) else set()
    invalid = False
    for field in fields:
        if domain := _payment_domain(_first_host(field)):
            domains.add(domain)
        else:
            invalid = True
    return domains, invalid, False


def normalize_alior_description(description: str) -> AliorDescriptionEvidence:
    """Extract evidence without treating a category label as a merchant or a match."""
    display_title = " ".join(unicodedata.normalize("NFKC", description).split())
    title = display_title.casefold()
    if card := _CARD_HEADER.match(display_title):
        details = display_title[card.end() :].strip()
        # Imported titles use a comma before the merchant. PDF descriptions
        # put the masked card or another metadata label after the merchant.
        marker = _CARD_DETAILS.search(details)
        codes: set[str] = set()
        if marker is not None:
            codes = set(_CARD_MCC.findall(details[marker.start() :]))
            details = details[: marker.start()]
        elif not details.startswith(","):
            return AliorDescriptionEvidence("card")
        merchant = details.strip(" ,")
        return AliorDescriptionEvidence(
            "card",
            card_merchant=merchant.casefold() or None,
            counterparty_display_name=merchant or None,
            merchant_category_code=codes.pop() if len(codes) == 1 else None,
        )

    title = re.sub(r"^blik *[-–—] *", "blik - ", title)
    if refund := _BLIK_REFUND_HEADER.match(title):
        reference = _BLIK_REFUND_REFERENCE.search(title[refund.end() :])
        return AliorDescriptionEvidence(
            "blik_refund",
            payment_reference=reference[1] if reference else None,
            payment_reference_kind="refund" if reference else None,
        )
    if reference := _BLIK_REFUND_DETAILS.match(title):
        return AliorDescriptionEvidence(
            "blik_refund",
            payment_reference=reference[1],
            payment_reference_kind="refund",
        )
    if cashback := _BLIK_CASHBACK_HEADER.match(title):
        reference = _BLIK_CASHBACK_REFERENCE.search(title[cashback.end() :])
        return AliorDescriptionEvidence(
            "blik_cashback",
            payment_reference=reference[1] if reference else None,
            payment_reference_kind="cashback" if reference else None,
        )
    if reference := _BLIK_CASHBACK_REFERENCE.match(title):
        return AliorDescriptionEvidence(
            "blik_cashback",
            payment_reference=reference[1],
            payment_reference_kind="cashback",
        )

    if p2p := _P2P_HEADER.match(display_title):
        details = _details_after_account(display_title[p2p.end() :], _P2P_DETAILS)
        if details:
            operation_title = details[2].casefold()
            return AliorDescriptionEvidence(
                "p2p",
                counterparty_name=details[1].casefold(),
                counterparty_display_name=details[1],
                operation_title=operation_title
                if operation_title not in _GENERIC_P2P_TITLES
                else None,
            )
        return AliorDescriptionEvidence("p2p")

    if domestic_transfer := _DOMESTIC_TRANSFER_HEADER.match(display_title):
        details = _details_after_account(
            display_title[domestic_transfer.end() :], _DOMESTIC_TRANSFER_COUNTERPARTY
        )
        operation_title = details[2].casefold() if details and details[2] else None
        reference = re.fullmatch(
            _OBA_REFERENCE, (operation_title or "").replace(" ", "")
        )
        return AliorDescriptionEvidence(
            "domestic_transfer",
            counterparty_name=details[1].casefold() if details else None,
            counterparty_display_name=details[1] if details else None,
            operation_title=operation_title,
            transfer_reference=reference[0] if reference else None,
        )

    if _MUNICIPAL_HEADER.match(title) or _MUNICIPAL_REFERENCE.match(title):
        reference = _MUNICIPAL_REFERENCE.search(title)
        return AliorDescriptionEvidence(
            "other", municipal_reference=reference[0] if reference else None
        )
    if interest := _INTEREST_TITLE.match(title):
        return AliorDescriptionEvidence("other", operation_title=interest[1])
    if fee := _PERIODIC_FEE_TITLE.match(title) or _EXPRESS_FEE_TITLE.match(title):
        return AliorDescriptionEvidence("other", operation_title=fee[1])

    for header in _BLIK_HEADERS:
        if title == header or title.startswith((f"{header} ", f"{header};")):
            details = title[len(header) :].lstrip(" ;")
            account = _ACCOUNT_PREFIX.match(details)
            if account:
                details = details[account.end() :]
            metadata = _BLIK_PURCHASE_METADATA.search(details) if account else None
            # The online field records the payment platform.
            online_field = bool(
                metadata
                and metadata[0].startswith("blik /opt/")
                and details.endswith(_WEB_PURCHASE_SUFFIX)
                and details.find(_ONLINE_FIELD_SEPARATOR, metadata.end()) >= 0
            )
            domains, invalid_domain, found_statement_domain = _blik_payment_domains(
                details, statement=account is not None
            )
            domain = (
                next(iter(domains))
                if len(domains) == 1 and not invalid_domain
                else None
            )
            merchant_label = None
            if domain and found_statement_domain and not online_field:
                prefix = details.rpartition("#")[0]
                _, separator, label = prefix.rpartition("##")
                if separator and "#" not in label:
                    merchant_label = label.strip() or None
            reference = _BLIK_REFERENCE.search(details)
            return AliorDescriptionEvidence(
                "blik_online",
                payment_domain=domain,
                payment_domain_from_statement_field=domain is not None
                and found_statement_domain,
                payment_domain_from_online_field=online_field,
                has_conflicting_payment_domains=len(domains) > 1,
                has_invalid_payment_domain=invalid_domain,
                blik_recipient_details=details[: metadata.start()].strip()
                if metadata
                else None,
                blik_merchant_label=merchant_label,
                payment_reference=(reference[1] or reference[2]) if reference else None,
                payment_reference_kind=("bpid" if reference[1] else "order")
                if reference
                else None,
            )
    if title in _GENERIC_BLIK_TITLES:
        return AliorDescriptionEvidence("blik_generic")
    if reference := _REVOLUT_TOPUP.fullmatch(title):
        return AliorDescriptionEvidence("other", transfer_reference=reference[1])
    return AliorDescriptionEvidence("other")


def _details_after_account(
    details: str, pattern: re.Pattern[str]
) -> re.Match[str] | None:
    details = details.lstrip(" ;")
    account = _ACCOUNT_PREFIX.match(details)
    return pattern.match(details[account.end() :]) if account else None


def has_matching_card_merchant(
    statement: AliorDescriptionEvidence, firefly: AliorDescriptionEvidence
) -> bool:
    """Check merchant evidence independently of dates, amounts and uniqueness."""
    bank, imported = statement.card_merchant, firefly.card_merchant
    return bool(
        bank and imported and (bank == imported or bank.startswith(f"{imported} "))
    )
