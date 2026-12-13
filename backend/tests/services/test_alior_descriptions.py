import pytest

from services.reconciliation.alior_descriptions import (
    AliorDescriptionEvidence,
    has_matching_card_merchant,
    normalize_alior_description,
)


@pytest.mark.parametrize(
    ("merchant", "metadata", "imported", "expected"),
    [
        (
            "ZABKA Z7568 K.2",
            "1111 XXXX XXXX 9999 Data transakcji:",
            "ZABKA Z7568 K.2",
            True,
        ),
        ("ZABKA Z7568 K.20", "1111 XXXX XXXX 9999", "ZABKA Z7568 K.2", False),
        ("ESUS", "Kod MCC: 5814", "ESUS", True),
        ("ESUS", "1111 **** **** 9999", "ESUS CAFE", False),
    ],
)
def test_compares_pdf_and_importer_card_descriptions(
    merchant, metadata, imported, expected
):
    statement = normalize_alior_description(
        f"TRANSAKCJA KARTĄ DEBETOWĄ\n{merchant} POZNAN POL {metadata}"
    )
    firefly = normalize_alior_description(f"Transakcja kartą debetową, {imported}")
    assert statement.card_merchant == f"{merchant.lower()} poznan pol"
    assert has_matching_card_merchant(statement, firefly) is expected


def test_card_without_a_clear_merchant_boundary():
    evidence = normalize_alior_description("TRANSAKCJA KARTĄ DEBETOWĄ nieznane dane")
    assert evidence == AliorDescriptionEvidence("card")


@pytest.mark.parametrize(
    ("details", "expected"),
    [
        ("Kod MCC : 5812", "5812"),
        ("Kod MCC: 0051", "0051"),
        ("Kod MCC: 5812 Kod MCC: 5812", "5812"),
        ("Kod MCC: 5812 Kod MCC: 7997", None),
        ("Kod MCC: 58123", None),
        ("Kod MCC: 5812-7997", None),
        ("Informacje dodatkowe: 5812", None),
    ],
)
def test_extracts_only_an_unambiguous_labelled_card_mcc(details, expected):
    evidence = normalize_alior_description(
        f"TRANSAKCJA KARTĄ DEBETOWĄ Example Shop 1111 XXXX XXXX 9999 {details}"
    )
    assert evidence.merchant_category_code == expected


def test_blik_domain_and_reference_are_separate_from_transaction_type():
    statement = normalize_alior_description(
        "BLIK - PŁATNOŚĆ W INTERNECIE\n"
        "11 2222 3333 4444 5555 6666 7777 sinsay.com 00-000 "
        "BLIK /OPT/X///// XX0000000000XX#1234 56##www.sinsay.com WEB_PURCHASE"
    )
    firefly = normalize_alior_description(
        "BLIK - płatność w internecie;Płatność BLIK w internecie"
    )
    assert statement == AliorDescriptionEvidence(
        "blik_online",
        payment_domain="sinsay.com",
        payment_domain_from_statement_field=True,
        blik_recipient_details="sinsay.com 00-000",
        payment_reference="xx0000000000xx#1234 56",
        payment_reference_kind="order",
    )
    assert firefly == AliorDescriptionEvidence("blik_online")


@pytest.mark.parametrize("last_segment", ["456789abcdef", "456789abcde"])
def test_blik_finds_recipient_details_before_a_split_identifier(last_segment):
    evidence = normalize_alior_description(
        "BLIK - PŁATNOŚĆ W INTERNECIE 11 2222 3333 4444 5555 6666 7777 "
        "Hotel at travel.example Sample City Sample Street 597 "
        f"BLIK 12345678-9abc-4def-8123-\n{last_segment} ###travel.example/ WEB_PURCHASE"
    )
    assert evidence.blik_recipient_details == (
        "hotel at travel.example sample city sample street 597"
    )
    assert evidence.payment_domain == "travel.example"


def test_blik_keeps_a_labelled_reference_and_reads_the_final_domain():
    evidence = normalize_alior_description(
        "BLIK – płatność w internecie 11 2222 3333 4444 5555 6666 7777 "
        "broker.example BPID:AB12##www.shop.example WEB_PURCHASE"
    )
    assert evidence == AliorDescriptionEvidence(
        "blik_online",
        payment_domain="shop.example",
        payment_domain_from_statement_field=True,
        payment_reference="ab12",
        payment_reference_kind="bpid",
    )


@pytest.mark.parametrize(
    ("field", "domain", "invalid", "conflicting"),
    [
        ("www.wolczan ka.pl WEB_PURCHASE", "wolczanka.pl", False, False),
        ("www.wolczan ka.pl/checkout WEB_PURCHASE", "wolczanka.pl", False, False),
        ("www.wolczan WEB_PURCHASE", None, True, False),
        ("www.wolczan ka.pl", None, True, False),
        ("merchant.example additional text WEB_PURCHASE", None, True, False),
        ("www.shop.example other.example WEB_PURCHASE", None, False, True),
        (
            "www.wolczan ka.pl##other.example WEB_PURCHASE",
            "other.example",
            False,
            False,
        ),
        ("Amazon Marketplace PL#amazon.pl WEB_PURCHASE", "amazon.pl", False, False),
        (
            "Example Shop#www.shop.example/checkout WEB_PURCHASE",
            "shop.example",
            False,
            False,
        ),
        (
            "Example shop other.example#shop.example WEB_PURCHASE",
            "shop.example",
            False,
            False,
        ),
        (
            "dla UW-T eam.org Example Recipient#w Tpay.com# uw-team.org WEB_PURCHASE",
            "uw-team.org",
            False,
            False,
        ),
        (
            "Example shop#order#www.shop. example WEB_PURCHASE",
            "shop.example",
            False,
            False,
        ),
        (
            "Example shop#other.example#shop.example WEB_PURCHASE",
            "shop.example",
            False,
            False,
        ),
        ("Example shop#amazon.pl opis WEB_PURCHASE", None, True, False),
        ("Example shop#shop.example# WEB_PURCHASE", None, True, False),
        ("http:/ /woblink.com/ WEB_PURCHASE", "woblink.com", False, False),
        ("ht tp : / / wo blink.com / WEB_PURCHASE", "woblink.com", False, False),
        (
            "https://www. shop.example/checkout WEB_PURCHASE",
            "shop.example",
            False,
            False,
        ),
        ("https://omnis-br.p rimo.exlibrisgrou WEB_PURCHASE", None, True, False),
        ("https://shop.example opis/ WEB_PURCHASE", None, True, False),
        (
            "other.example#http:/ /woblink.com/ WEB_PURCHASE",
            "woblink.com",
            False,
            False,
        ),
        (
            "https://other.example/#http:/ /woblink.com/ WEB_PURCHASE",
            "woblink.com",
            False,
            False,
        ),
    ],
)
def test_blik_domain_field_requires_a_complete_unambiguous_hostname(
    field, domain, invalid, conflicting
):
    evidence = normalize_alior_description(
        "BLIK - PŁATNOŚĆ W INTERNECIE 11 2222 3333 4444 5555 6666 7777 "
        "PayU Example Street BLIK /OPT/X///// XX1234567890XX#Zamówien ie 12345"
        f"##{field}"
    )
    assert evidence.payment_domain == domain
    assert evidence.has_invalid_payment_domain is invalid
    assert evidence.has_conflicting_payment_domains is conflicting


def test_blik_domain_field_accepts_a_single_separator():
    description = (
        "BLIK - PŁATNOŚĆ W INTERNECIE 11 2222 3333 4444 5555 6666 7777 "
        "Example Shop BLIK order#www. shop.example/checkout WEB_PURCHASE"
    )
    evidence = normalize_alior_description(description)
    assert evidence.payment_domain == "shop.example"
    assert evidence.payment_domain_from_statement_field


def test_blik_online_marker_only_counts_in_structured_purchase_details():
    host = "#online#za pisy.activenow.pl WEB_PURCHASE"
    evidence = normalize_alior_description(
        "BLIK - PŁATNOŚĆ W INTERNECIE 11 2222 3333 4444 5555 6666 7777 "
        "PayU Example Street BLIK /OPT/X///// XX1234567890XX#Example shop" + host
    )
    assert evidence.payment_domain == "zapisy.activenow.pl"
    assert evidence.payment_domain_from_online_field
    assert evidence.payment_reference is None

    unstructured = normalize_alior_description(f"BLIK - płatność w internecie;{host}")
    assert unstructured.payment_domain is None
    assert not unstructured.payment_domain_from_online_field


def test_unrecognized_description_does_not_provide_evidence():
    assert normalize_alior_description("Faktura za BLIK - płatność w internecie") == (
        AliorDescriptionEvidence("other")
    )


def test_p2p_extracts_counterparty_from_structured_details():
    evidence = normalize_alior_description(
        "PRZELEW P2P\n11 2222 3333 4444 5555 6666 7777 Jan Testowy BLIK\n"
        "Przelew na telefon BLIK"
    )
    assert evidence == AliorDescriptionEvidence(
        "p2p", counterparty_name="jan testowy", counterparty_display_name="Jan Testowy"
    )


@pytest.mark.parametrize("title", ["Przelew P2P", "Przelew na telefon BLIK"])
def test_generic_p2p_title_provides_no_counterparty(title):
    assert normalize_alior_description(title) == AliorDescriptionEvidence("p2p")


def test_blik_refund_extracts_payment_reference_without_treating_it_as_a_purchase():
    evidence = normalize_alior_description(
        'BLIK - ZWROT PŁATNOŚCI\n11 2222 3333 4444 5555 6666 7777 "Example Shop" '
        "Warszawa Adres Testowy 142A BLIK\n"
        "12345678901;Płatność BLIK;Zwrot z dnia 2026-10-\n"
        "04,PL,Warszawa,Adres Testowy 142A WEB_RETURN"
    )
    assert evidence == AliorDescriptionEvidence(
        "blik_refund", payment_reference="12345678901", payment_reference_kind="refund"
    )


def test_generic_blik_refund_does_not_infer_a_reference_from_the_address():
    evidence = normalize_alior_description("BLIK – zwrot płatności Warszawa Adres 142")
    assert evidence == AliorDescriptionEvidence("blik_refund")


def test_domestic_transfer_extracts_name_until_the_banking_channel():
    evidence = normalize_alior_description(
        "PRZELEW KRAJOWY\n11 2222 3333 4444 5555 6666 7777 Miasto Testowe Przedszkole\n"
        "nr 99 Chatka Testowa Nowa Bankowość Mobilna Jan Testowy ul. Przykładowa 1"
    )
    assert evidence == AliorDescriptionEvidence(
        "domestic_transfer",
        counterparty_name="miasto testowe przedszkole nr 99 chatka testowa",
        counterparty_display_name="Miasto Testowe Przedszkole nr 99 Chatka Testowa",
        operation_title="jan testowy ul. przykładowa 1",
    )


@pytest.mark.parametrize(
    "description",
    [
        "Przelew krajowy",
        "Przelew krajowy 11 2222 3333 4444 5555 6666 7777 Nieokreślona granica opisu",
        "Przelew krajowy Opis bez rachunku Nowa Bankowość Mobilna",
    ],
)
def test_domestic_transfer_requires_both_boundaries_to_extract_a_name(description):
    assert normalize_alior_description(description) == AliorDescriptionEvidence(
        "domestic_transfer"
    )
