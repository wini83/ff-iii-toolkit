"""Regression cases for PDF evidence and assignment-free groups."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from ff_iii_luciferin.domain.models import AccountType, Currency, SimplifiedAccount

from services.reconciliation.alior_matching import (
    AliorManualPair,
    Evidence,
    _booking_components,
    compare_alior_operations,
)
from services.reconciliation.alior_pdf import AliorOperation, AliorStatement
from tests.services.test_reconciliation import ASSET, DAY, SHOP, transaction

ACCOUNT_NUMBER = "11222233334444555566667777"
OTHER_NUMBER = "99111122223333444455556666"
CARD = "TRANSAKCJA KARTĄ DEBETOWĄ"
BLIK = "BLIK - płatność w internecie"


def operation(description, amount="-18.00", *, counterparty=None):
    return AliorOperation(
        DAY,
        DAY - timedelta(days=2),
        Decimal(amount),
        description,
        counterparty,
        Decimal("100"),
        3,
    )


def compare(
    operations,
    transactions,
    accounts=None,
    *,
    end=DAY + timedelta(days=3),
    confirmed_pairs=None,
):
    return compare_alior_operations(
        AliorStatement(
            "0" * 26, "PLN", DAY, end, Decimal("100"), Decimal("100"), tuple(operations)
        ),
        transactions,
        ASSET.id,
        accounts or {},
        skipped_multipart=0,
        skipped_invalid=0,
        confirmed_pairs=confirmed_pairs,
    ).rows


def card_bank(merchant):
    return operation(f"{CARD} {merchant} POZNAN POL 1111 XXXX XXXX 9999 Kod MCC: 5814")


def card_imported(merchant, **kwargs):
    amount = kwargs.pop("amount", Decimal("18"))
    return transaction(
        description=f"Transakcja kartą debetową, {merchant}", amount=amount, **kwargs
    )


def test_card_merchant_requires_correct_branch_amount_currency_and_account():
    bank = card_bank("ZABKA Z7568 K.2")
    other_asset = replace(ASSET, id=22)
    result = compare(
        [bank],
        [
            card_imported("ZABKA Z7568 K.2", id=10),
            card_imported("ZABKA Z7568 K.20", id=11),
            card_imported("ZABKA Z7568 K.2", id=12, amount=Decimal("9")),
            card_imported("ZABKA Z7568 K.2", id=13, currency=Currency("EUR", "€", 2)),
            card_imported("ZABKA Z7568 K.2", id=14, source_account=other_asset),
            card_imported(
                "ZABKA Z7568 K.2", id=15, source_account=SHOP, destination_account=ASSET
            ),
        ],
    )
    pair = result[0]
    assert (pair.status, pair.reason) == ("confirmed", "card_merchant")
    assert pair.bank == [bank]
    assert pair.firefly[0].description == "Transakcja kartą debetową, ZABKA Z7568 K.2"
    assert [row.firefly[0].id for row in result[1:]] == [11, 12, 13, 15]
    assert all(row.status == "extra" for row in result[1:])


def test_esus_with_a_different_amount_cannot_be_a_candidate():
    result = compare([card_bank("ESUS")], [card_imported("ESUS", amount=Decimal("9"))])
    assert [row.status for row in result] == ["missing", "extra"]


@pytest.mark.parametrize(
    ("bank_count", "expected"), [(2, "balanced_group"), (1, "count_mismatch")]
)
def test_repeated_payments_stay_in_one_group_without_individual_pairings(
    bank_count, expected
):
    first, second = card_imported("ESUS", id=10), card_imported("ESUS", id=11)
    (row,) = compare([card_bank("ESUS")] * bank_count, [second, first])
    assert row.status == expected
    assert row.reason == "card_merchant"
    assert len(row.bank) == bank_count
    assert [entry.id for entry in row.firefly] == [10, 11]


def test_another_candidate_without_merchant_evidence_prevents_confirmation():
    (row,) = compare(
        [card_bank("ESUS")],
        [
            card_imported("ESUS", id=10),
            transaction(id=11, amount=Decimal("18"), description="Manual entry"),
        ],
    )
    assert (row.status, row.reason) == ("review", "multiple_candidates")
    assert [entry.id for entry in row.firefly] == [10, 11]


@pytest.mark.parametrize(
    ("bank_title", "firefly_title", "status", "reason"),
    [
        (BLIK, BLIK, "balanced_group", "generic_blik"),
        (BLIK, "BLIK", "balanced_group", "generic_blik"),
        (f"{BLIK} BPID:AB12", f"{BLIK}; BPID:AB12", "confirmed", "blik_reference"),
        (
            f"{BLIK} BPID:AB12",
            f"{BLIK}; XX12XX#123 12##shop.example",
            "balanced_group",
            "generic_blik",
        ),
    ],
)
def test_blik_purchase_requires_same_reference_type_and_value(
    bank_title, firefly_title, status, reason
):
    (row,) = compare(
        [operation(bank_title)],
        [transaction(description=firefly_title, amount=Decimal("18"))],
    )
    assert (row.status, row.reason) == (status, reason)


def test_different_comparable_blik_references_are_not_paired():
    rows = compare(
        [operation(f"{BLIK} BPID:AB12")],
        [transaction(description=f"{BLIK} BPID:AB13", amount=Decimal("18"))],
    )
    assert [row.status for row in rows] == ["missing", "extra"]


@pytest.mark.parametrize(
    ("candidates", "split"),
    [
        ([(11, 12), (11, 13), (11, 13)], True),
        ([(11,), (11,), (12, 13)], False),
    ],
)
def test_isolating_a_strong_pair_requires_a_complete_assignment_for_the_rest(
    candidates, split
):
    edges: dict[int, dict[int, Evidence]] = {0: {10: "counterparty_account"}}
    for bank_id, tx_ids in enumerate(candidates, 1):
        edges[bank_id] = {10: "insufficient_evidence"}
        edges[bank_id].update(dict.fromkeys(tx_ids, "generic_blik"))

    components = [
        (bank_ids, firefly_ids)
        for bank_ids, firefly_ids, _ in _booking_components(edges)
    ]

    if split:
        assert components == [([0], [10]), ([1, 2, 3], [11, 12, 13])]
    else:
        assert components == [([0, 1, 2, 3], [10, 11, 12, 13])]


@pytest.mark.parametrize(
    ("bank_count", "status"), [(2, "balanced_group"), (1, "count_mismatch")]
)
def test_repeated_generic_blik_compares_counts_without_confirming_pairs(
    bank_count, status
):
    bank = operation(BLIK)
    imported = transaction(description=BLIK, amount=Decimal("18"))
    (row,) = compare([bank] * bank_count, [imported, replace(imported, id=2)])
    assert (row.status, row.reason) == (status, "generic_blik")
    assert len(row.bank) == bank_count
    assert len(row.firefly) == 2


def test_restoring_one_card_pair_keeps_the_other_entry_unpaired():
    bank = card_bank("Example Shop")
    txs = [card_imported("Example Shop", id=i) for i in [1, 2]]
    pair = AliorManualPair(operation_index=0, transaction_id=2, revision="a" * 64)

    matched, remaining = compare([bank, bank], txs, confirmed_pairs=[pair])

    assert matched.manual_pair == pair
    assert remaining.status == "balanced_group"
    assert remaining.pairing.operation_indices == [1]
    assert [tx.id for tx in remaining.firefly] == [1]


def test_blik_refund_is_distinct_from_purchase_even_with_the_same_sign_and_amount():
    refund = "BLIK - zwrot płatności 12345;Płatność BLIK; Zwrot"
    payment = transaction(id=10, amount=Decimal("18"), description=BLIK)
    same_refund = replace(payment, id=11, description=refund)
    result = compare([operation(refund)], [payment, same_refund])
    assert [(row.status, row.firefly[0].id) for row in result] == [
        ("confirmed", 11),
        ("extra", 10),
    ]
    assert result[0].reason == "blik_reference"


@pytest.mark.parametrize(
    ("header", "tail", "direction"),
    [
        ("PRZELEW P2P", "BLIK Przelew na telefon BLIK", "-"),
        ("PRZELEW KRAJOWY", "Nowa Bankowość Mobilna", ""),
    ],
)
def test_transfer_uses_counterparty_on_correct_side_and_name_is_secondary(
    header, tail, direction
):
    bank = operation(
        f"{header} {ACCOUNT_NUMBER} Jan Testowy {tail}",
        direction + "18.00",
        counterparty=ACCOUNT_NUMBER,
    )
    linked = replace(SHOP, name="Jan Testowy", iban=f"PL {ACCOUNT_NUMBER}")
    own = replace(ASSET, iban=f"PL {OTHER_NUMBER}")
    switching = (
        {"source_account": own, "destination_account": linked}
        if direction
        else {"source_account": linked, "destination_account": own}
    )
    tx = transaction(description=header, amount=Decimal("18"), **switching)
    (row,) = compare([bank], [tx])
    assert (row.status, row.reason) == ("confirmed", "counterparty_account")

    no_number = replace(SHOP, name="Jan Testowy", iban=None)
    other_side = replace(ASSET, iban=f"PL {ACCOUNT_NUMBER}")
    tx = replace(
        tx,
        source_account=other_side if direction else no_number,
        destination_account=no_number if direction else other_side,
    )
    (row,) = compare([bank], [tx])
    assert (row.status, row.reason) == ("review", "counterparty_name")

    metadata = {
        SHOP.id: SimplifiedAccount(
            SHOP.id,
            "Jan Testowy",
            AccountType.EXPENSE.value,
            account_number=ACCOUNT_NUMBER,
        )
    }
    (row,) = compare([bank], [tx], metadata)
    assert (row.status, row.reason) == ("confirmed", "counterparty_account")
    (firefly,) = row.firefly
    assert firefly.counterparty_name == "Jan Testowy"
    assert firefly.counterparty_account_suffixes == [ACCOUNT_NUMBER[-4:]]
    assert firefly.type == tx.type
    assert firefly.notes == tx.notes
    assert firefly.tags == tx.tags

    metadata[SHOP.id] = replace(metadata[SHOP.id], account_number=OTHER_NUMBER)
    result = compare([bank], [tx], metadata)
    if header == "PRZELEW P2P":
        assert [(row.status, row.reason) for row in result] == [
            ("review", "counterparty_name")
        ]
    else:
        assert [row.status for row in result] == ["missing", "extra"]


@pytest.mark.parametrize(
    ("statement_title", "firefly_title", "reason"),
    [
        (
            f"ZAKUP BILETU KOMUNIKACJI MIEJSKIEJ {ACCOUNT_NUMBER} Operator "
            "Nowa Bankowość Mobilna AB000000000000000000001 Dobowy N st refa 1",
            "AB000000000000000000001 Dobowy N strefa 1",
            "municipal_reference",
        ),
        (
            f"ZAKUP BILETU PARKINGOWEGO {ACCOUNT_NUMBER} Operator "
            "Nowa Bankowość Mobilna AB000000000000000000002 Śród miejska",
            "AB000000000000000000002 Śródmiejska",
            "municipal_reference",
        ),
        (
            f"SPŁATA KREDYTU {ACCOUNT_NUMBER} Jan Testowy Nowa Bankowość Mobilna Rata kredytu",
            "Rata kredytu",
            "exact_description",
        ),
        (
            f"ZLECENIE STAŁE {ACCOUNT_NUMBER} Dostawca Nowa Bankowość Mobilna IDK: 10000",
            "IDK: 10000",
            "exact_description",
        ),
        (
            f"BLIK - WYPŁATA PRZEZ TERMINAL {ACCOUNT_NUMBER} Sklep BLIK "
            "12345678901;Płatność BLIK z Cashbac k;Obciążenie z dnia 2026-01-16",
            "12345678901;Płatność BLIK z Cashback;Obciążenie z dnia 2026-01-16",
            "blik_reference",
        ),
        (
            f"BLIK - ZWROT PŁATNOŚCI {ACCOUNT_NUMBER} Sklep BLIK "
            "12345678902;Płatność BLIK;Zwrot z d nia 2026-01-30",
            "12345678902;Płatność BLIK;Zwrot z dnia 2026-01-30",
            "blik_reference",
        ),
        (
            "KAPITALIZACJA ODSETEK NEGACR:1.19892 Odsetki od limitu: 1.20 Odsetki od debetu: 0.00",
            "Odsetki od limitu: 1.20 Odsetki od debetu: 0.00",
            "exact_description",
        ),
        (
            f"PRZELEW W RAMACH BANKU NA RACH OBCY {ACCOUNT_NUMBER} Klub Testowy "
            "Nowa Bankowość Mobilna Składka + licencja",
            "Składka + licencja",
            "exact_description",
        ),
        (
            "POBRANIE OPŁAT OKRESOWYCH Przedłużenie limitu w rachunku: 100.00",
            "Przedłużenie limitu w rachunku: 100.00",
            "exact_description",
        ),
        (
            f"PRZELEW EXPRESS ELIXIR {ACCOUNT_NUMBER} Jan Testowy Nowa Bankowość Mobilna Rata testowa",
            "Rata testowa",
            "exact_description",
        ),
        (
            "OPŁATY I PROWIZJE Nowa Bankowość Mobilna Przelew Express Elixir",
            "Opłaty i prowizje - Przelew Express Elixir",
            "exact_description",
        ),
        (
            "KAPITALIZACJA ODSETEK NEGACR:.46995 Odsetki od limitu: 0.47 Odsetki od debetu: 0.00",
            "Odsetki od limitu: 0.47 Odsetki od debetu: 0.00",
            "exact_description",
        ),
    ],
)
def test_statement_metadata_does_not_hide_reference_or_title(
    statement_title, firefly_title, reason
):
    (row,) = compare(
        [operation(statement_title, counterparty=ACCOUNT_NUMBER)],
        [transaction(description=firefly_title, amount=Decimal("18"))],
    )
    assert (row.status, row.reason) == ("confirmed", reason)


def test_different_municipal_reference_does_not_match():
    rows = compare(
        [operation("ZAKUP BILETU PARKINGOWEGO AB000000000000000000001")],
        [transaction(description="AB000000000000000000002", amount=Decimal("18"))],
    )
    assert [row.status for row in rows] == ["missing", "extra"]


@pytest.mark.parametrize(
    ("copy_iban", "reason"),
    [(None, "exact_description"), (ACCOUNT_NUMBER, "multiple_candidates")],
)
def test_fragmented_domestic_title_surfaces_an_extra_copy(copy_iban, reason):
    bank = operation(
        f"PRZELEW KRAJOWY {ACCOUNT_NUMBER} Jan Testowy Nowa Bankowość Mobilna Opłata SP n r 10",
        "-355.50",
        counterparty=ACCOUNT_NUMBER,
    )
    tx = transaction(id=10, description="Opłata SP nr 10", amount=Decimal("355.50"))
    copy = replace(tx, id=11, destination_account=replace(SHOP, iban=copy_iban))
    (row,) = compare([bank], [tx, copy])
    assert (row.status, row.reason) == ("count_mismatch", reason)
    assert [entry.id for entry in row.firefly] == [10, 11]


def test_revolut_topup_reference_exposes_two_imports_as_a_count_mismatch():
    reference = "OBATEST0000000001"
    bank = operation(
        f"PRZELEW KRAJOWY {ACCOUNT_NUMBER} Jan Testowy Nowa Bankowość Internetowa {reference}",
        "-2200.00",
        counterparty=ACCOUNT_NUMBER,
    )
    imported = transaction(id=10, amount=Decimal("2200"), description=reference)
    revolut = replace(
        imported, id=11, description=f"OBA topup from Jan Testowy {reference}"
    )

    (row,) = compare([bank], [imported, revolut])

    assert (row.status, row.reason) == ("count_mismatch", "transfer_reference")
    assert [entry.id for entry in row.firefly] == [10, 11]


@pytest.mark.parametrize(
    ("reference", "iban", "expected"),
    [
        ("OBATEST0000000001", ACCOUNT_NUMBER, ("confirmed", "transfer_reference")),
        ("OBATEST0000000001", OTHER_NUMBER, ("review", "insufficient_evidence")),
        ("OBATEST0000000002", ACCOUNT_NUMBER, ("missing", "no_candidate")),
    ],
)
def test_revolut_topup_requires_a_compatible_reference_and_account(
    reference, iban, expected
):
    bank = operation(
        f"PRZELEW KRAJOWY {ACCOUNT_NUMBER} Jan Testowy Nowa Bankowość Internetowa OBATEST000 0000001",
        counterparty=ACCOUNT_NUMBER,
    )
    imported = transaction(
        description=f"OBA topup from Jan Testowy {reference}",
        amount=Decimal("18"),
        destination_account=replace(SHOP, iban=iban),
    )
    rows = compare([bank], [imported])

    assert (rows[0].status, rows[0].reason) == expected
    assert [row.status for row in rows[1:]] == (
        ["extra"] if expected[0] == "missing" else []
    )


def test_unique_strong_titles_disambiguate_equal_amount_transfers():
    titles = ["Prezent pierwszy", "Prezent drugi", "Prezent trzeci", "Podziękowanie"]
    bank = [
        operation(
            f"PRZELEW P2P {ACCOUNT_NUMBER} Nadawca BLIK {title}",
            "78.05",
            counterparty=ACCOUNT_NUMBER,
        )
        for title in titles[:3]
    ]
    bank.append(
        operation(
            f"PRZELEW EXPRESS ELIXIR {OTHER_NUMBER} Nadawca Bankowość Internetowa {titles[3]}",
            "78.05",
            counterparty=OTHER_NUMBER,
        )
    )
    imported = [
        transaction(
            id=index,
            description=title,
            amount=Decimal("78.05"),
            source_account=SHOP,
            destination_account=ASSET,
        )
        for index, title in enumerate(titles, start=10)
    ]
    rows = compare(bank, list(reversed(imported)))
    assert [(row.status, row.reason, row.firefly[0].id) for row in rows] == [
        ("confirmed", "exact_description", tx.id) for tx in imported
    ]


@pytest.mark.parametrize(
    ("statement_title", "firefly_title", "expected"),
    [
        ("Przelew na telefon BLIK", "Przelew na telefon BLIK", ["review"]),
        ("Składka testowa", "Składka testowa", ["confirmed"]),
        ("Zdjęcia klasowe Zo sia", "Zdjęcia klasowe Zosia", ["confirmed"]),
        ("komunia, ręk awiczki", "komunia, rękawiczki", ["confirmed"]),
        ("Składka do mnie", "Składka dom nie", ["missing", "extra"]),
        ("Składka testowa", "Składka zawodowa", ["missing", "extra"]),
    ],
)
def test_p2p_description_can_match_with_a_different_firefly_account_number(
    statement_title, firefly_title, expected
):
    bank = operation(
        f"PRZELEW P2P {ACCOUNT_NUMBER} Jan Testowy BLIK {statement_title}",
        counterparty=ACCOUNT_NUMBER,
    )
    tx = transaction(
        description=firefly_title,
        amount=Decimal("18"),
        destination_account=replace(SHOP, iban=OTHER_NUMBER),
    )
    assert [row.status for row in compare([bank], [tx])] == expected


@pytest.mark.parametrize("duplicate_title", [False, True])
def test_p2p_title_with_placeholder_can_disambiguate_an_equal_amount_card_payment(
    duplicate_title,
):
    p2p = operation(
        f"PRZELEW P2P {ACCOUNT_NUMBER} Odbiorca Przykładowy BLIK SŁAWOMIR",
        "-10.00",
        counterparty=ACCOUNT_NUMBER,
    )
    card = replace(card_bank("TERMY MALTANSKIE 02"), amount=Decimal("-10"))
    placeholder = replace(SHOP, name="(unknown destination account)", iban=OTHER_NUMBER)
    imported_p2p = transaction(
        id=11,
        description="SŁAWOMIR",
        amount=Decimal("10"),
        destination_account=placeholder,
    )
    imported_card = card_imported(
        "TERMY MALTANSKIE 02",
        id=12,
        amount=Decimal("10"),
        destination_account=placeholder,
    )
    transactions = [imported_card, imported_p2p]
    if duplicate_title:
        transactions.append(replace(imported_p2p, id=13))

    rows = compare([p2p, card], transactions)

    if duplicate_title:
        (row,) = rows
        assert (row.status, row.reason) == ("review", "multiple_candidates")
        assert [entry.id for entry in row.firefly] == [11, 12, 13]
    else:
        assert [
            (row.bank, row.status, row.reason, row.firefly[0].id) for row in rows
        ] == [
            ([p2p], "confirmed", "exact_description", 11),
            ([card], "confirmed", "card_merchant", 12),
        ]


def test_standing_order_to_own_account_matches_via_counterparty_number():
    bank = operation(
        f"ZLECENIE STAŁE {ACCOUNT_NUMBER} Przelew własny Nowa Bankowość Mobilna Przelew własny",
        counterparty=ACCOUNT_NUMBER,
    )
    tx = transaction(
        description="Przelew własny",
        amount=Decimal("18"),
        destination_account=replace(SHOP, iban=ACCOUNT_NUMBER),
    )
    (row,) = compare([bank], [tx])
    assert (row.status, row.reason) == ("confirmed", "counterparty_account")


def test_generic_domestic_transfer_title_alone_cannot_confirm_a_pair():
    (row,) = compare(
        [operation("Przelew krajowy")],
        [transaction(description="Przelew krajowy", amount=Decimal("18"))],
    )
    assert (row.status, row.reason) == ("review", "insufficient_evidence")


@pytest.mark.parametrize("placeholder_number", [ACCOUNT_NUMBER, OTHER_NUMBER])
@pytest.mark.parametrize(
    ("bank_title", "firefly_title"),
    [("PRZELEW KRAJOWY", "Faktura 123"), ("PRZELEW WŁASNY", "Przelew własny")],
)
def test_placeholder_counterparty_number_is_not_evidence(
    placeholder_number, bank_title, firefly_title
):
    bank = operation(bank_title, counterparty=ACCOUNT_NUMBER)
    placeholder = replace(
        SHOP, name="(unknown destination account)", iban=f"PL {placeholder_number}"
    )
    tx = transaction(
        description=firefly_title, amount=Decimal("18"), destination_account=placeholder
    )
    (row,) = compare([bank], [tx])
    assert (row.status, row.reason) == ("review", "unknown_counterparty")
    assert row.firefly[0].id == tx.id


def test_booking_date_takes_precedence_and_adjacent_evidence_stays_separate():
    bank = card_bank("ESUS")
    previous = card_imported("ESUS", id=10, date=DAY - timedelta(days=1))
    (row,) = compare([bank], [previous])
    assert (row.status, row.reason) == ("review", "date_difference")
    (difference,) = row.date_differences
    assert (difference.bank, difference.firefly, difference.days) == (
        DAY,
        previous.date,
        -1,
    )

    same_day = card_imported("ESUS", id=11, date=DAY)
    (row,) = compare([bank], [previous, same_day])
    assert row.status == "confirmed"
    assert row.firefly[0].id == 11
    assert row.date_differences == []


def test_operation_date_is_considered_before_weak_same_day_candidates():
    bank = card_bank("ESUS")
    actual_day = card_imported("ESUS", id=10, date=bank.operation_date)
    weak = transaction(id=11, description="Manual entry", amount=Decimal("18"))
    row, extra = compare([bank], [actual_day, weak])
    assert (row.status, row.reason) == ("review", "date_difference")
    assert row.firefly[0].id == 10
    assert row.date_differences[0].days == -2
    assert extra.status == "extra"
    assert extra.firefly[0].id == 11
