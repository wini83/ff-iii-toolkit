from dataclasses import replace
from decimal import Decimal

import pytest
from ff_iii_luciferin.domain.models import AccountType, SimplifiedAccount, TxType

from services.reconciliation.alior_corrections import (
    CorrectionsChanged,
    CorrectionSelection,
    validate_selection,
)
from services.reconciliation.alior_descriptions import normalize_alior_description
from services.reconciliation.alior_proposals import add_alior_proposals
from tests.services.test_alior_matching import (
    ACCOUNT_NUMBER,
    BLIK,
    OTHER_NUMBER,
    card_bank,
    card_imported,
    compare,
    operation,
)
from tests.services.test_reconciliation import ASSET, SHOP, transaction

PLACEHOLDER = replace(SHOP, name="(unknown destination account)")
PAYMENT = f"{BLIK} shop.example BPID:AB12"


def payment(transaction_id=1, **changes):
    return replace(
        transaction(
            id=transaction_id,
            description=f"{BLIK}; BPID:AB12",
            destination_account=PLACEHOLDER,
            amount=Decimal("18"),
            tags=["existing"],
        ),
        **changes,
    )


def propose(operations, transactions, accounts=()):
    rows = compare(
        operations, transactions, {account.id: account for account in accounts}
    )
    add_alior_proposals(rows, transactions, list(accounts))
    return rows


def test_blik_and_assignment_share_one_transaction_and_pdf_page():
    current = payment()
    shop = SimplifiedAccount(9, "Shop.Example", "expense", active=True)
    (row,) = propose([operation(PAYMENT)], [current], [shop])

    proposal = row.proposals
    assert (proposal.transaction_id, proposal.page) == (current.id, 3)
    assert proposal.blik.manual_reason is None
    assert proposal.blik.tag == "blik_done"
    assert "shop.example" in proposal.blik.description
    assert "BPID: ab12" in proposal.blik.notes_to_append
    assert "keep notes" not in proposal.blik.notes_to_append
    assert proposal.counterparty.manual_reason is None
    assert not proposal.counterparty.has_existing_assignment
    assert [candidate.id for candidate in proposal.counterparty.candidates] == [shop.id]
    assert current.tags == ["existing"]
    assert current.destination_account == PLACEHOLDER


def test_blik_reuses_the_destination_of_an_enriched_payment_for_the_same_domain():
    shop = SimplifiedAccount(19, "Merchant Ltd", "expense", active=True)
    history = payment(
        2,
        amount=Decimal("10"),
        description=f"{BLIK}; ##shop.example BPID:AB13",
        destination_account=replace(SHOP, id=shop.id, name=shop.name),
        tags=["blik_done"],
    )
    row, _ = propose([operation(PAYMENT)], [payment(), history], [shop])
    assert row.proposals.blik.tag == "blik_done"
    account = row.proposals.counterparty
    assert account.manual_reason is None
    assert [candidate.id for candidate in account.candidates] == [shop.id]
    assert "previously enriched BLIK" in account.evidence

    named_for_domain = SimplifiedAccount(9, "shop.example", "expense", active=True)
    row, _ = propose(
        [operation(PAYMENT)], [payment(), history], [shop, named_for_domain]
    )
    account = row.proposals.counterparty
    assert {candidate.id for candidate in account.candidates} == {
        shop.id,
        named_for_domain.id,
    }
    assert "Several" in account.manual_reason
    assert account.new_account_name is None

    ignored = replace(history, tags=["blik_done", "do-usuniecia"])
    row, _ = propose([operation(PAYMENT)], [payment(), ignored], [shop])
    assert row.proposals.counterparty.new_account_name == "shop.example"


def test_blik_can_suggest_an_existing_merchant_name_for_manual_review():
    shop = SimplifiedAccount(9, "Super Sklep", "expense", active=True)
    bank = operation(f"{BLIK} super-sklep.example BPID:AB12")
    (row,) = propose([bank], [payment()], [shop])
    proposal = row.proposals.counterparty
    assert [candidate.id for candidate in proposal.candidates] == [shop.id]
    assert "Verify the merchant" in proposal.manual_reason
    assert proposal.new_account_name is None


def test_blik_uses_the_imported_domain_only_with_a_matching_payment_reference():
    shop = SimplifiedAccount(9, "www.shop.example", "expense", active=True)
    current = payment(description=f"{BLIK} shop.example BPID:AB12")
    (matched,) = propose([operation(f"{BLIK} BPID:AB12")], [current], [shop])
    proposal = matched.proposals.counterparty
    assert proposal.evidence == "Firefly payment domain: shop.example"
    assert [candidate.id for candidate in proposal.candidates] == [shop.id]
    assert proposal.manual_reason is None

    (weak,) = propose([operation(BLIK)], [current], [shop])
    assert weak.proposals is None

    conflicting = operation(
        f"{BLIK} broker.example BPID:AB12##merchant.example WEB_PURCHASE"
    )
    (review,) = propose([conflicting], [current], [shop])
    assert review.reason == "blik_reference"
    proposal = review.proposals.counterparty
    assert "Several payment domains" in proposal.manual_reason
    assert not proposal.candidates
    assert proposal.new_account_name is None


def test_blik_matches_a_recipient_from_existing_enrichment_notes_against_the_pdf():
    bank = operation(
        f"{BLIK} 11 2222 3333 4444 5555 6666 7777 "
        "EXAMPLE BOOKS LTD Sample City Sample Street 24 "
        "BLIK Order 123456 from Publisher#Example Books##examplebooks.eu WEB_PURCHASE",
        amount="-86.00",
    )
    notes = (
        f"Earlier notes\ndate: {bank.booking_date}\n"
        "amount: -86.00 PLN\ndetails: Płatność BLIK w internecie\n"
        "recipient: EXAMPLE BOOKS LTD\noperation_amount: -86.00 PLN"
    )
    current = payment(
        description=f"{BLIK};Płatność BLIK w internecie",
        amount=Decimal("86"),
        notes=notes,
        tags=["blik_done"],
    )
    shop = SimplifiedAccount(21, "Example Books Ltd", "expense", active=True)
    (row,) = propose([bank], [current], [shop])
    assert row.reason == "generic_blik"
    assert row.proposals.blik is None
    account = row.proposals.counterparty
    assert account.manual_reason is None
    assert [candidate.id for candidate in account.candidates] == [shop.id]
    assert (
        "Same recipient in the PDF and BLIK notes: EXAMPLE BOOKS LTD"
        in account.evidence
    )

    (new,) = propose([bank], [current])
    assert new.proposals.counterparty.new_account_name == "EXAMPLE BOOKS LTD"
    assert new.proposals.counterparty.creation_group == "EXAMPLE BOOKS LTD"

    (ambiguous,) = propose([bank, bank], [current, replace(current, id=22)])
    assert not ambiguous.proposals

    for modified in (
        "recipient: EXAMPLE BOOKS LTD",
        notes.replace("amount: -86.00 PLN", "amount: -85.00 PLN", 1),
        notes.replace("EXAMPLE BOOKS LTD", "EXAMPLE BOOKS LIMITED"),
        notes.replace("EXAMPLE BOOKS LTD", "EXAMPLE BOOKS"),
        notes + "\n" + notes.replace("EXAMPLE BOOKS LTD", "SOMEONE ELSE"),
    ):
        (unverified,) = propose([bank], [replace(current, notes=modified)], [shop])
        assert unverified.proposals.counterparty.manual_reason
        assert unverified.proposals.counterparty.new_account_name is None


def test_blik_domain_history_for_a_different_recipient_cannot_choose_an_account():
    bank = operation(
        f"{BLIK} 11 2222 3333 4444 5555 6666 7777 "
        "SELLER B BLIK Order 123456 from Merchant#Seller B##market.example WEB_PURCHASE"
    )

    def notes(recipient, amount):
        return (
            f"date: {bank.booking_date}\n"
            f"amount: -{amount} PLN\ndetails: Płatność BLIK w internecie\n"
            f"recipient: {recipient}\noperation_amount: -{amount} PLN"
        )

    current = payment(
        description=BLIK, tags=["blik_done"], notes=notes("SELLER B", "18.00")
    )
    account = SimplifiedAccount(21, "Marketplace spending", "expense", active=True)
    history = payment(
        2,
        amount=Decimal("10"),
        description=f"{BLIK} market.example BPID:AB13",
        destination_account=replace(SHOP, id=account.id, name=account.name),
        notes=notes("SELLER A", "10.00"),
        tags=["blik_done"],
    )
    row, _ = propose([bank], [current, history], [account])
    proposal = row.proposals.counterparty
    assert "Same recipient in the PDF and BLIK notes: SELLER B" in proposal.evidence
    assert "Past payments" in proposal.manual_reason
    assert not proposal.candidates
    assert proposal.new_account_name is None

    same_recipient = replace(history, notes=notes("SELLER B", "10.00"))
    row, _ = propose([bank], [current, same_recipient], [account])
    proposal = row.proposals.counterparty
    assert proposal.manual_reason is None
    assert [candidate.id for candidate in proposal.candidates] == [account.id]


def test_blik_matches_a_domain_from_existing_enrichment_notes_to_the_pdf():
    bank = operation(
        f"{BLIK} 11 2222 3333 4444 5555 6666 7777 "
        "shop.example 00-000 Sample City Sample Street 24 "
        "BLIK /OPT/X///// XX123456XX#Shop.example - zamówienie nr#123456#www .shop.example WEB_PURCHASE",
        amount="-119.97",
    )
    note = (
        f"date: {bank.booking_date}\n"
        "amount: -119.97 PLN\ndetails: Płatność BLIK w internecie\n"
        "recipient: shop.example\noperation_amount: -119.97 PLN"
    )
    current = payment(
        amount=Decimal("119.97"),
        description=f"{BLIK};Płatność BLIK w internecie",
        notes=note,
        tags=["blik_done"],
    )
    shop = SimplifiedAccount(21, "shop.example", "expense", active=True)
    (row,) = propose([bank], [current], [shop])
    assert row.reason == "generic_blik"
    assert row.proposals.blik is None
    account = row.proposals.counterparty
    assert account.manual_reason is None
    assert [candidate.id for candidate in account.candidates] == [shop.id]
    assert "Same recipient in the PDF and BLIK notes: shop.example" in account.evidence

    (new,) = propose([bank], [current])
    assert new.proposals.counterparty.new_account_name == "shop.example"

    mismatch = replace(current, notes=note.replace("shop.example", "other.example"))
    (unverified,) = propose([bank], [mismatch], [shop])
    assert unverified.proposals.counterparty.manual_reason


def test_blik_assigns_a_domain_account_when_the_pdf_confirms_a_named_recipient():
    bank = operation(
        f"{BLIK} 11 2222 3333 4444 5555 6666 7777 "
        "Hotel at travel.example Sample City Sample Street 597 "
        "BLIK 12345678-9abc-4def-8123- 456789abcde ###travel.example/ WEB_PURCHASE",
        amount="-298.48",
    )
    notes = (
        f"date: {bank.booking_date}\n"
        "amount: -298.48 PLN\ndetails: Płatność BLIK w internecie\n"
        "recipient: Hotel at travel.example\noperation_amount: -298.48 PLN"
    )
    current = payment(
        amount=Decimal("298.48"),
        description=f"{BLIK};Płatność BLIK w internecie",
        notes=notes,
        tags=["blik_done"],
    )
    travel = SimplifiedAccount(21, "TRAVEL.EXAMPLE", "expense", active=True)
    (row,) = propose([bank], [current], [travel])
    assert row.proposals.blik is None
    account = row.proposals.counterparty
    assert account.manual_reason is None
    assert [candidate.id for candidate in account.candidates] == [travel.id]
    assert (
        "Same recipient in the PDF and BLIK notes: Hotel at travel.example"
        in account.evidence
    )

    mismatched = replace(current, notes=notes.replace("Hotel at", "Other seller at"))
    (unverified,) = propose([bank], [mismatched], [travel])
    assert unverified.proposals.counterparty.manual_reason


def test_repeated_blik_and_conflicting_assignments_require_manual_review():
    bank = operation(PAYMENT)
    (repeated,) = propose([bank, bank], [payment(), payment(2)])
    assert repeated.status == "balanced_group"
    assert repeated.proposals is None
    assert repeated.proposal_review

    shop = SimplifiedAccount(9, "shop.example", "expense", active=True)
    (conflict,) = propose([bank], [payment(destination_account=SHOP)], [shop])
    assert conflict.proposals.blik.manual_reason is None
    account = conflict.proposals.counterparty
    assert account.has_existing_assignment
    assert [candidate.id for candidate in account.candidates] == [shop.id]
    assert "different counterparty" in account.manual_reason
    assert account.creation_group is None


def test_unreferenced_or_conflicting_blik_domains_are_manual():
    (generic,) = propose([operation(PAYMENT)], [payment(description=BLIK)])
    assert generic.proposals.blik.manual_reason
    assert generic.proposals.blik.tag is None
    assert generic.proposals.counterparty.creation_group is None

    (conflict,) = propose(
        [operation(PAYMENT)],
        [payment(description=f"{BLIK} other.example BPID:AB12")],
    )
    assert "domains" in conflict.proposals.blik.manual_reason
    assert conflict.proposals.counterparty.creation_group is None


def test_generic_online_blik_with_statement_merchant_requires_explicit_pair_confirmation():
    domain = "portal.utility.example"
    bank = operation(
        f"{BLIK} {ACCOUNT_NUMBER} Payment Processor Example Street 12 "
        f"BLIK /OPT/X///// XX1234567890XX#P.12345 67.00001.26##{domain} WEB_PURCHASE",
        counterparty=ACCOUNT_NUMBER,
    )
    current = payment(description=BLIK)
    (row,) = propose([bank], [current])

    assert (row.status, row.reason) == ("balanced_group", "generic_blik")
    proposal = row.proposals
    assert proposal.requires_blik_pair_confirmation
    assert proposal.blik.manual_reason is None
    assert f"##{domain}" in proposal.blik.description
    assert proposal.blik.tag == "blik_done"
    assert proposal.counterparty.new_account_name == domain

    account = SimplifiedAccount(21, domain, "expense", active=True)
    (known,) = propose([bank], [current], [account])
    assert known.proposals.requires_blik_pair_confirmation
    assert [candidate.id for candidate in known.proposals.counterparty.candidates] == [
        account.id
    ]
    assert known.proposals.counterparty.new_account_name is None

    (assigned,) = propose([bank], [replace(current, destination_account=SHOP)])
    assert assigned.proposals.requires_blik_pair_confirmation
    assert assigned.proposals.counterparty.has_existing_assignment
    assert assigned.proposals.counterparty.manual_reason
    assert assigned.proposals.counterparty.new_account_name is None

    (ambiguous,) = propose([bank, bank], [current, replace(current, id=22)])
    assert ambiguous.proposals is None
    assert ambiguous.proposal_review

    for ineligible in (
        replace(current, description=f"{BLIK} ##another.example"),
        replace(current, description=f"{BLIK} BPID:AB12"),
        replace(current, transaction_journal_id=None),
    ):
        (unverified,) = propose([bank], [ineligible])
        assert not unverified.proposals.requires_blik_pair_confirmation
        assert unverified.proposals.blik.manual_reason
        assert unverified.proposals.counterparty.new_account_name is None


def test_vinted_payment_can_enrich_a_raw_online_blik_after_pair_confirmation():
    bank = operation(
        f"{BLIK.upper()} {ACCOUNT_NUMBER} VINTED Purchase Vilnius Example Street "
        "BLIK payment-1234567890###vinted.com/ WEB_PURCHASE",
        "-7.59",
        counterparty=ACCOUNT_NUMBER,
    )
    tx = payment(description=BLIK, amount=Decimal("7.59"), tags=["booked"])
    account = SimplifiedAccount(21, "vinted.com", "expense", active=True)

    evidence = normalize_alior_description(bank.description)
    assert evidence.blik_recipient_details == "vinted purchase vilnius example street"
    assert evidence.payment_reference is None

    (row,) = propose([bank], [tx], [account])

    assert (row.status, row.reason) == ("balanced_group", "generic_blik")
    proposal = row.proposals
    assert proposal.requires_blik_pair_confirmation
    assert proposal.blik.manual_reason is None
    assert "##vinted.com" in proposal.blik.description
    assert "payment-1234567890" not in proposal.blik.description
    assert proposal.counterparty.manual_reason is None
    assert [candidate.id for candidate in proposal.counterparty.candidates] == [
        account.id
    ]
    selection = CorrectionSelection(
        transaction_id=tx.id,
        revision=proposal.revision,
        enrich_blik=True,
        account_id=account.id,
    )
    with pytest.raises(CorrectionsChanged, match="Confirm the BLIK pair"):
        validate_selection(selection, proposal)
    validate_selection(selection.model_copy(update={"confirm_pair": True}), proposal)


def test_distinct_pairs_at_the_same_merchant_share_one_new_account():
    rows = propose(
        [card_bank("ESUS"), replace(card_bank("ESUS"), amount=Decimal("-9"))],
        [
            card_imported("ESUS", id=10, destination_account=PLACEHOLDER),
            card_imported(
                "ESUS", id=11, amount=Decimal("9"), destination_account=PLACEHOLDER
            ),
        ],
    )
    counterparty = [row.proposals.counterparty for row in rows]
    assert len(counterparty) == 2
    assert {item.new_account_name for item in counterparty} == {"ESUS"}
    assert {item.creation_group for item in counterparty} == {"ESUS"}
    assert all(item.manual_reason is None for item in counterparty)


def test_different_statement_account_numbers_block_creation_across_case_variants():
    rows = propose(
        [
            operation(
                f"PRZELEW KRAJOWY {ACCOUNT_NUMBER} Example Shop "
                "Nowa bankowość mobilna Faktura 123",
                counterparty=ACCOUNT_NUMBER,
            ),
            operation(
                f"PRZELEW KRAJOWY {OTHER_NUMBER} EXAMPLE SHOP "
                "Nowa bankowość mobilna Faktura 456",
                "-19",
                counterparty=OTHER_NUMBER,
            ),
        ],
        [
            payment(1, description="Faktura 123"),
            payment(2, description="Faktura 456", amount=Decimal("19")),
        ],
    )

    assert len(rows) == 2
    for row in rows:
        counterparty = row.proposals.counterparty
        assert (
            counterparty.manual_reason
            == "This name appears with different account numbers."
        )
        assert counterparty.creation_group is None
        assert counterparty.new_account_name is None


@pytest.mark.parametrize(
    ("revenue_names", "expected_names", "can_apply"),
    [
        (["Allegro"], ["Allegro"], True),
        (["Allegro Poznan POL"], ["Allegro Poznan POL"], True),
        (["Allegro", "Allegro Poznan POL"], ["Allegro", "Allegro Poznan POL"], False),
        (["Allegro Marketplace"], [], False),
        ([], [], False),
    ],
)
def test_positive_card_payment_only_suggests_exact_existing_revenue_accounts(
    revenue_names, expected_names, can_apply
):
    bank = replace(card_bank("Allegro"), amount=Decimal("67.77"))
    current = card_imported(
        "Allegro",
        amount=bank.amount,
        type=TxType.DEPOSIT,
        source_account=replace(
            SHOP, type=AccountType.REVENUE, name="(unknown source account)"
        ),
        destination_account=ASSET,
    )
    accounts = [
        SimplifiedAccount(20, "Allegro", "expense", active=True),
        *(
            SimplifiedAccount(i, name, "revenue", active=True)
            for i, name in enumerate(revenue_names, 21)
        ),
    ]

    (row,) = propose([bank], [current], accounts)

    assert (row.status, row.reason) == ("confirmed", "card_merchant")
    proposal = row.proposals
    counterparty = proposal.counterparty
    assert [candidate.name for candidate in counterparty.candidates] == expected_names
    assert counterparty.new_account_name is None
    assert not counterparty.allows_candidate_choice
    if can_apply:
        assert counterparty.manual_reason is None
        validate_selection(
            CorrectionSelection(
                transaction_id=current.id,
                revision=proposal.revision,
                account_id=counterparty.candidates[0].id,
            ),
            proposal,
        )
    else:
        assert counterparty.manual_reason


def test_card_account_choice_requires_eligible_candidates_and_a_placeholder():
    bank = card_bank("Example Vending 2")
    current = card_imported("Example Vending 2", destination_account=PLACEHOLDER)
    accounts = [
        SimplifiedAccount(21, "EXAMPLE VENDING 2", "expense", active=True),
        SimplifiedAccount(22, "Example Vending 2", "expense", active=True),
    ]
    (row,) = propose([bank], [current], accounts)
    proposal = row.proposals.counterparty
    assert [candidate.id for candidate in proposal.candidates] == [21, 22]
    assert proposal.manual_reason
    assert proposal.allows_candidate_choice
    assert proposal.preferred_account_id == 21

    history = card_imported(
        "Example Vending 2",
        id=23,
        amount=Decimal("3"),
        destination_account=replace(SHOP, id=22, name=accounts[1].name),
    )
    row, _ = propose([bank], [current, history], accounts)
    assert row.proposals.counterparty.preferred_account_id == 22

    duplicate = replace(history, tags=["do-usuniecia"])
    row, _ = propose([bank], [current, duplicate], accounts)
    assert row.proposals.counterparty.preferred_account_id == 21

    distinct_names = [
        accounts[0],
        replace(accounts[1], name="Example Vending 2 Poznan POL"),
    ]
    (row,) = propose([bank], [current], distinct_names)
    assert row.proposals.counterparty.preferred_account_id == 21
    row, _ = propose([bank], [current, history], distinct_names)
    assert row.proposals.counterparty.preferred_account_id == 22
    row, _ = propose([bank], [current, duplicate], distinct_names)
    assert row.proposals.counterparty.preferred_account_id == 21

    (single,) = propose([bank], [current], accounts[:1])
    assert single.proposals.counterparty.manual_reason is None
    assert not single.proposals.counterparty.allows_candidate_choice

    (assigned,) = propose(
        [bank], [replace(current, destination_account=SHOP)], accounts
    )
    assert not assigned.proposals.counterparty.allows_candidate_choice

    (partial,) = propose(
        [bank],
        [current],
        [replace(account, name="Example Vending") for account in accounts],
    )
    assert partial.proposals.counterparty.allows_candidate_choice
    assert partial.proposals.counterparty.preferred_account_id == 21


def test_incomplete_card_company_name_offers_a_short_name_for_confirmation():
    merchant = "EXAMPLE CLIMB sp. z12345"
    bank = card_bank(merchant)
    current = card_imported(merchant, destination_account=PLACEHOLDER)
    (row,) = propose([bank], [current])
    proposal = row.proposals.counterparty
    assert "name appears incomplete" in proposal.manual_reason
    assert proposal.new_account_name == "EXAMPLE CLIMB"
    assert proposal.requires_name_confirmation

    legal_name = SimplifiedAccount(
        22, "Example Climb sp. z o.o.", "expense", active=True
    )
    (alias,) = propose([bank], [current], [legal_name])
    proposal = alias.proposals.counterparty
    assert proposal.requires_name_confirmation
    assert proposal.allows_candidate_choice
    assert proposal.preferred_account_id is None
    assert proposal.new_account_name is None
    assert [candidate.id for candidate in proposal.candidates] == [legal_name.id]

    account = SimplifiedAccount(21, merchant, "expense", active=True)
    (matched,) = propose([bank], [current], [account])
    assert matched.proposals.counterparty.manual_reason is None
    assert matched.proposals.counterparty.candidates[0].id == account.id

    inactive = replace(legal_name, active=False)
    (blocked,) = propose([bank], [current], [inactive])
    assert not blocked.proposals.counterparty.requires_name_confirmation
    assert blocked.proposals.counterparty.new_account_name is None


@pytest.mark.parametrize(
    ("merchant", "mcc"),
    [("Google GOOGLE*ONE 23M", "7372"), ("Spotify T72Q51B64R", "5815")],
)
def test_new_card_account_uses_the_casing_from_the_pdf(merchant, mcc):
    bank = card_bank(merchant)
    bank = replace(bank, description=bank.description.replace("5814", mcc))
    current = card_imported(merchant.lower(), destination_account=PLACEHOLDER)

    (row,) = propose([bank], [current])

    assert row.status == "confirmed"
    assert row.proposals.mcc.tag == f"mcc-{mcc}"
    proposal = row.proposals.counterparty
    assert proposal.new_account_name == merchant
    assert proposal.creation_group == merchant
    assert proposal.manual_reason is None
    assert not proposal.requires_name_confirmation
    assert f"Counterparty: {merchant}" in proposal.evidence


def test_inactive_account_with_full_card_statement_name_blocks_creation():
    bank = card_bank("Example Climb")
    current = card_imported("Example Climb", destination_account=PLACEHOLDER)
    account = SimplifiedAccount(21, "Example Climb Poznan Pol", "expense", active=False)
    (row,) = propose([bank], [current], [account])
    assert "inactive" in row.proposals.counterparty.manual_reason
    assert row.proposals.counterparty.new_account_name is None


def test_card_mcc_is_a_separate_proposed_tag_for_a_confirmed_pair():
    bank = operation(
        "TRANSAKCJA KARTĄ DEBETOWĄ Example Shop 1111 XXXX XXXX 9999 Kod MCC: 5812"
    )
    current = card_imported("Example Shop", destination_account=PLACEHOLDER)
    (row,) = propose([bank], [current])
    assert row.proposals.mcc.tag == "mcc-5812"
    assert not row.proposals.mcc.conflicting_tags
    assert row.proposals.counterparty
    assert current.tags == []

    (tagged,) = propose([bank], [replace(current, tags=["MCC-5812"])])
    assert tagged.proposals.mcc is None

    (conflict,) = propose([bank], [replace(current, tags=["mcc-7997", "unrelated"])])
    assert conflict.proposals.mcc.conflicting_tags == ["mcc-7997"]

    (ambiguous,) = propose([bank, bank], [current, replace(current, id=22)])
    assert ambiguous.proposals is None


def test_p2p_placeholder_can_be_replaced_after_explicit_confirmation_of_one_pair():
    bank = operation(
        f"PRZELEW P2P {ACCOUNT_NUMBER} Example Recipient BLIK Przelew na telefon BLIK",
        amount="-5.00",
        counterparty=ACCOUNT_NUMBER,
    )
    current = payment(description="Przelew na telefon BLIK", amount=Decimal("5"))
    (row,) = propose([bank], [current])
    assert (row.status, row.reason) == ("review", "unknown_counterparty")
    proposal = row.proposals.counterparty
    assert proposal.manual_reason is None
    assert proposal.requires_pair_confirmation
    assert proposal.new_account_name == "Example Recipient"
    assert ACCOUNT_NUMBER not in proposal.evidence

    account = SimplifiedAccount(21, "Example Recipient", "expense", active=True)
    (existing,) = propose([bank], [current], [account])
    proposal = existing.proposals.counterparty
    assert proposal.requires_pair_confirmation
    assert [candidate.id for candidate in proposal.candidates] == [account.id]
    assert proposal.new_account_name is None

    (ambiguous,) = propose([bank], [current, replace(current, id=22)])
    assert ambiguous.proposals is None
    assert ambiguous.proposal_review

    (inactive,) = propose([bank], [current], [replace(account, active=False)])
    assert inactive.proposals.counterparty.manual_reason
    assert not inactive.proposals.counterparty.requires_pair_confirmation
    assert inactive.proposals.counterparty.new_account_name is None

    (journal_missing,) = propose(
        [bank], [replace(current, transaction_journal_id=None)]
    )
    assert journal_missing.proposals.counterparty.manual_reason
    assert not journal_missing.proposals.counterparty.requires_pair_confirmation


def test_domestic_transfer_to_a_known_account_requires_independent_title_evidence():
    bank = operation(
        f"PRZELEW KRAJOWY {ACCOUNT_NUMBER} Example Shop Nowa bankowość mobilna Faktura 123",
        counterparty=ACCOUNT_NUMBER,
    )
    shop = SimplifiedAccount(
        9, "Example Shop", "expense", iban=f"PL{ACCOUNT_NUMBER}", active=True
    )
    current = payment(description="Faktura 123")
    (row,) = propose([bank], [current], [shop])
    assert row.reason == "unknown_counterparty"
    account = row.proposals.counterparty
    assert account.manual_reason is None
    assert account.candidates[0].id == shop.id
    assert ACCOUNT_NUMBER not in account.evidence

    (weak,) = propose([bank], [replace(current, description="Other invoice")], [shop])
    assert weak.proposals.counterparty.manual_reason
    (own,) = propose([bank], [current], [replace(shop, type="asset")])
    assert own.proposals is None


def test_partial_card_merchants_offer_explicit_account_choice():
    for merchant, names in (
        ("TERMY MALTANSKIE 02", ["TERMY MALTANSKIE", "Termy Maltanskie"]),
        ("SPAR / INTERSPAR", ["SPAR"]),
    ):
        accounts = [
            SimplifiedAccount(30 + index, name, "expense", active=True)
            for index, name in enumerate(names)
        ]
        bank = card_bank(merchant)
        current = card_imported(merchant, destination_account=PLACEHOLDER)
        (row,) = propose([bank], [current], accounts)
        proposal = row.proposals.counterparty
        assert proposal.allows_candidate_choice
        assert proposal.preferred_account_id == accounts[0].id
        assert {candidate.id for candidate in proposal.candidates} == {
            account.id for account in accounts
        }
        assert "partial merchant" in proposal.manual_reason
        assert proposal.new_account_name is None

        validate_selection(
            CorrectionSelection(
                transaction_id=current.id,
                revision=row.proposals.revision,
                account_id=accounts[0].id,
            ),
            row.proposals,
        )

        (assigned,) = propose(
            [bank], [replace(current, destination_account=SHOP)], accounts
        )
        assert not assigned.proposals.counterparty.allows_candidate_choice
        (inactive,) = propose(
            [bank], [current], [replace(account, active=False) for account in accounts]
        )
        assert not inactive.proposals.counterparty.allows_candidate_choice


def test_domestic_transfer_prefers_statement_number_over_another_named_account():
    bank = operation(
        f"PRZELEW KRAJOWY {ACCOUNT_NUMBER} Orange Polska S.A. "
        "Nowa Bankowość Mobilna faktura 26110186648939",
        counterparty=ACCOUNT_NUMBER,
    )
    numbered = SimplifiedAccount(
        30,
        f"Orange Polska S.A. (PL{ACCOUNT_NUMBER})",
        "expense",
        iban=f"PL{ACCOUNT_NUMBER}",
        active=True,
    )
    named = SimplifiedAccount(31, "Orange Polska S.A.", "expense", active=True)
    current = payment(description="faktura 26110186648939")
    (row,) = propose([bank], [current], [numbered, named])
    proposal = row.proposals.counterparty
    assert proposal.allows_candidate_choice
    assert proposal.preferred_account_id == numbered.id
    assert [candidate.id for candidate in proposal.candidates] == [numbered.id]
    validate_selection(
        CorrectionSelection(
            transaction_id=current.id,
            revision=row.proposals.revision,
            account_id=numbered.id,
        ),
        row.proposals,
    )

    (weak,) = propose(
        [bank], [replace(current, description="Other invoice")], [numbered, named]
    )
    assert not weak.proposals.counterparty.allows_candidate_choice
    (inactive,) = propose([bank], [current], [replace(numbered, active=False), named])
    assert not inactive.proposals.counterparty.allows_candidate_choice
