"""Build read-only correction proposals from an Alior comparison."""

import hashlib
import json
import re
from collections import Counter, defaultdict
from decimal import Decimal

from ff_iii_luciferin.domain.models import SimplifiedAccount, SimplifiedTx

from services.domain.bank_record import BankRecord
from services.domain.transaction import TxTag
from services.mappers.firefly import tx_from_ff_tx
from services.reconciliation.alior_descriptions import (
    AliorDescriptionEvidence,
    has_matching_card_merchant,
    normalize_alior_description,
)
from services.reconciliation.alior_matching import (
    AliorAccountCandidate,
    AliorBlikProposal,
    AliorCounterpartyProposal,
    AliorMccProposal,
    AliorOperationResult,
    AliorTransactionProposals,
    has_matching_transfer_title,
)
from services.reconciliation.alior_pdf import AliorOperation
from services.reconciliation.alior_transfers import transfer_candidate_revision
from services.reconciliation.matching import UNKNOWN_ACCOUNTS, normalize_title
from services.statement_counterparties import (
    NON_COUNTERPARTY_TYPES,
    assignment_restriction,
    canonical_number,
    card_candidates,
    card_merchant,
    eligible_counterparty,
    numbers,
)

# Match the fields written together by BankRecord, rather than a free-form
# mention of the recipient anywhere in the note.
_BLIK_NOTE = re.compile(
    r"^date: (\d{4}-\d{2}-\d{2})\r?\n"
    r"amount: (-[0-9]+(?:\.[0-9]+)?) ([A-Z]{3})\r?\n"
    r"details: [^\r\n]+\r?\n"
    r"recipient: ([^\r\n]+)\r?\noperation_amount: ",
    re.MULTILINE,
)
_INCOMPLETE_CARD_COMPANY_NAME = re.compile(r"\bsp\. *z[0-9]+$")
_MCC_TAG = re.compile(r"mcc-[0-9]{4}", re.IGNORECASE)
_BLIK_COMPANY_SUFFIX = re.compile(
    r" (?:ltd\.?|limited|sp\. z o\.o\.|spółka z ograniczoną odpowiedzialnością)$"
)
_BLIK_BRAND_SEPARATORS = str.maketrans("", "", " -")
_BLIK_BANK_SUFFIX = " bank polska"
_BLIK_QUOTED_COMPANY = re.compile(
    r'^"([^"]+)" (spółka(?: akcyjna| z ograniczoną odpowiedzialnością)?)(?= |$)'
)


def proposal_revision(
    bank: AliorOperation,
    proposal: AliorTransactionProposals,
    tx: SimplifiedTx,
    operation_index: int | None = None,
) -> str:
    fields = [
        transfer_candidate_revision(tx),
        tx.source_account.name if tx.source_account else None,
        tx.destination_account.name if tx.destination_account else None,
        bank.description,
        proposal.model_dump(mode="json", exclude={"revision"}),
    ]
    if operation_index is not None:
        fields.append(operation_index)
    data = json.dumps(fields, sort_keys=True)
    return hashlib.sha256(data.encode()).hexdigest()


def _mcc_proposal(code: str, tags: list[str]) -> AliorMccProposal | None:
    tag = f"mcc-{code}"
    conflicts = sorted(
        existing
        for existing in set(tags)
        if _MCC_TAG.fullmatch(existing) and existing.casefold() != tag
    )
    if not conflicts and any(existing.casefold() == tag for existing in tags):
        return None
    return AliorMccProposal(tag=tag, conflicting_tags=conflicts)


def _blik_note_recipients(tx: SimplifiedTx, amount: Decimal) -> dict[str, str]:
    return {
        normalize_title(recipient): recipient.strip()
        for day, note_amount, currency, recipient in _BLIK_NOTE.findall(tx.notes or "")
        if day == tx.date.isoformat()
        and Decimal(note_amount) == amount
        and currency == tx.currency.code
        and recipient.strip()
    }


def _blik_label_matches(evidence: AliorDescriptionEvidence, name: str) -> bool:
    if not evidence.payment_domain or not evidence.blik_merchant_label:
        return False
    country = evidence.payment_domain.rsplit(".", 1)[-1]
    label = normalize_title(evidence.blik_merchant_label)
    return label == name or (len(country) == 2 and label == f"{name} {country}")


def _matching_blik_recipient(
    evidence: AliorDescriptionEvidence,
    recipients: dict[str, str],
    *,
    accept_legacy_company_format: bool = False,
) -> str | None:
    if len(recipients) != 1:
        return None

    name, display_name = next(iter(recipients.items()))
    domain = evidence.payment_domain
    if evidence.blik_recipient_details == name or domain == name.removeprefix("www."):
        return display_name
    if accept_legacy_company_format and _blik_label_matches(evidence, name):
        return display_name
    if (
        accept_legacy_company_format
        and domain
        and (
            company := _BLIK_QUOTED_COMPANY.match(evidence.blik_recipient_details or "")
        )
        and f"{company[1]} {company[2]}" == name
    ):
        return display_name

    # Alior may join the recipient name and address. Require corroboration
    # from the merchant domain before trusting a prefix of that field.
    if not domain or not (evidence.blik_recipient_details or "").startswith(f"{name} "):
        return None
    if re.search(rf"(?<![\w.-]){re.escape(domain)}(?![\w.-])", name):
        return display_name
    company = _BLIK_COMPANY_SUFFIX.sub("", name)
    if accept_legacy_company_format:
        company = company.removesuffix(_BLIK_BANK_SUFFIX)
    if company != name and domain.count(".") == 1:
        brand = domain.split(".", 1)[0]
        if company.translate(_BLIK_BRAND_SEPARATORS) == brand.translate(
            _BLIK_BRAND_SEPARATORS
        ):
            return display_name
    return None


def _blik_account_history(
    transactions: list[SimplifiedTx],
    accounts: list[SimplifiedAccount],
) -> dict[tuple[str, str | None], dict[int, SimplifiedAccount]]:
    expenses = {
        account.id: account for account in accounts if account.type == "expense"
    }
    history: dict[tuple[str, str | None], dict[int, SimplifiedAccount]] = defaultdict(
        dict
    )
    for tx in transactions:
        target = tx.destination_account
        if (
            tx.type.value != "withdrawal"
            or TxTag.blik_done not in tx.tags
            or TxTag.duplicate_delete in tx.tags
            or target is None
            or normalize_title(target.name) in UNKNOWN_ACCOUNTS
        ):
            continue
        account = expenses.get(target.id)
        domain = normalize_alior_description(tx.description).payment_domain
        if account and domain and normalize_title(account.name) not in UNKNOWN_ACCOUNTS:
            history[(domain, None)][account.id] = account
            recipients = _blik_note_recipients(tx, tx.amount.copy_abs().copy_negate())
            if len(recipients) == 1:
                history[(domain, next(iter(recipients)))][account.id] = account
    return history


def _blik_expense_candidates(
    domain: str,
    by_name: dict[str, list[SimplifiedAccount]],
    historical: dict[int, SimplifiedAccount],
    recipient_accounts: list[SimplifiedAccount],
) -> tuple[list[SimplifiedAccount], bool]:
    candidates = {
        **historical,
        **{
            account.id: account
            for account in recipient_accounts
            if account.type == "expense"
        },
    }
    for name in (domain, f"www.{domain}"):
        for account in by_name.get(name, []):
            if account.type == "expense":
                candidates[account.id] = account
    if candidates or domain.count(".") != 1:
        return list(candidates.values()), False

    # A domain label can suggest a merchant name for manual review.
    label = domain.split(".", 1)[0]
    for name in {label, label.replace("-", " ")}:
        for account in by_name.get(name, []):
            if account.type == "expense":
                candidates[account.id] = account
    return list(candidates.values()), bool(candidates)


def _legacy_blik_base(tx: SimplifiedTx) -> str | None:
    if TxTag.blik_done not in tx.tags:
        return None
    base, _, suffix = tx.description.partition(";")
    if (
        normalize_title(base) == "blik - płatność w internecie"
        and normalize_title(suffix) == "płatność blik w internecie"
    ):
        return base.strip()
    return None


def _blik_proposal(
    bank: AliorOperation,
    evidence: AliorDescriptionEvidence,
    imported: AliorDescriptionEvidence,
    tx: SimplifiedTx,
    currency: str,
    manual_reason: str | None,
    legacy_base: str | None = None,
) -> AliorBlikProposal | None:
    if legacy_base and (domain := evidence.payment_domain):
        return AliorBlikProposal(
            evidence=f"Payment domain: {domain}",
            description=None if manual_reason else f"{legacy_base};##{domain}",
            manual_reason=manual_reason,
        )
    if not evidence.kind.startswith("blik_") or TxTag.blik_done in tx.tags:
        return None
    parts = []
    title_details = []
    if evidence.payment_reference:
        label = (
            "BPID" if evidence.payment_reference_kind == "bpid" else "Payment reference"
        )
        parts.append(f"{label}: {evidence.payment_reference}")
        if (evidence.payment_reference_kind, evidence.payment_reference) != (
            imported.payment_reference_kind,
            imported.payment_reference,
        ):
            reference = evidence.payment_reference
            title_details.append(f"BPID:{reference}" if label == "BPID" else reference)
    if evidence.payment_domain:
        parts.append(f"Payment domain: {evidence.payment_domain}")
        if evidence.payment_domain != imported.payment_domain:
            title_details.append(f"##{evidence.payment_domain}")
    if not parts:
        return None
    details = " · ".join(parts)
    if manual_reason:
        return AliorBlikProposal(evidence=details, manual_reason=manual_reason)

    record = BankRecord(
        date=bank.booking_date,
        amount=bank.amount,
        details=details,
        recipient="",
        operation_amount=Decimal(0),
        account_currency=currency,
    )
    current = tx_from_ff_tx(tx)
    if not record.compare(current):
        return AliorBlikProposal(
            evidence=details, manual_reason="The booking date or amount differs."
        )
    update = record.build_tx_update(
        current, description_details=" ".join(title_details)
    )
    notes_prefix = current.notes + "\n" if current.notes else ""
    return AliorBlikProposal(
        evidence=details,
        description=update.description,
        notes_to_append=(update.notes or "").removeprefix(notes_prefix),
        tag=TxTag.blik_done,
    )


def _card_display_name(evidence: AliorDescriptionEvidence, merchant: str) -> str:
    parts = (evidence.counterparty_display_name or "").split()
    prefix = " ".join(parts[: len(merchant.split())])
    return prefix if normalize_title(prefix) == merchant else merchant


def _counterparty_proposal(
    bank: AliorOperation,
    evidence: AliorDescriptionEvidence,
    imported: AliorDescriptionEvidence,
    tx: SimplifiedTx,
    by_name: dict[str, list[SimplifiedAccount]],
    by_number: dict[str, list[SimplifiedAccount]],
    expense_names: dict[str, list[SimplifiedAccount]],
    card_history: Counter[tuple[str, int]],
    blik_history: dict[tuple[str, str | None], dict[int, SimplifiedAccount]],
    manual_reason: str | None,
    *,
    matched_blik_reference: bool,
    blik_recipient: str | None,
    confirm_p2p_pair: bool,
    prefer_blik_domain_name: bool = False,
) -> AliorCounterpartyProposal | None:
    outgoing = bank.amount < 0
    current = tx.destination_account if outgoing else tx.source_account
    has_existing_assignment = (
        current is not None and normalize_title(current.name) not in UNKNOWN_ACCOUNTS
    )
    confirm_p2p_pair = (
        confirm_p2p_pair and current is not None and not has_existing_assignment
    )
    if confirm_p2p_pair:
        manual_reason = None
    number = ""
    if evidence.kind == "domestic_transfer":
        if normalize_title(bank.description).startswith("przelew własny"):
            return None
        number = canonical_number(bank.counterparty_account or "")
    numbered = by_number.get(number, [])
    if any(account.type in NON_COUNTERPARTY_TYPES for account in numbered):
        return None

    merchant = None
    domain = None
    if (
        evidence.kind == "card"
        and evidence.card_merchant
        and (
            outgoing
            or (
                manual_reason is None and has_matching_card_merchant(evidence, imported)
            )
        )
    ):
        merchant = imported.card_merchant or evidence.card_merchant
    elif outgoing and evidence.kind == "blik_online":
        domain = evidence.payment_domain
        if domain and evidence.payment_domain_from_online_field:
            return AliorCounterpartyProposal(
                evidence=f"Online payment domain: {domain}",
                has_existing_assignment=has_existing_assignment,
                manual_reason=manual_reason
                or "Verify the merchant in Firefly before assigning a counterparty.",
            )
        if (
            not domain
            and matched_blik_reference
            and not evidence.has_conflicting_payment_domains
            and not evidence.has_invalid_payment_domain
        ):
            domain = imported.payment_domain
    name = (
        _card_display_name(evidence, merchant)
        if merchant
        else blik_recipient or domain or evidence.counterparty_display_name
    )
    if not name and not number:
        if evidence.has_conflicting_payment_domains:
            return AliorCounterpartyProposal(
                evidence="The PDF contains several payment domains.",
                has_existing_assignment=has_existing_assignment,
                manual_reason=manual_reason,
            )
        return None
    details = []
    if domain:
        source = (
            "Payment domain" if evidence.payment_domain else "Firefly payment domain"
        )
        details.append(f"{source}: {domain}")
    if blik_recipient:
        details.append(f"Same recipient in the PDF and BLIK notes: {blik_recipient}")
    elif name and not domain:
        details.append(f"Counterparty: {name}")
    if number:
        details.append(f"Statement account •••• {number[-4:]}")
    if merchant and evidence.card_merchant != merchant:
        details.append(f"Statement merchant: {evidence.counterparty_display_name}")

    named = by_name.get(normalize_title(name or ""), [])
    candidates = numbered if number else named
    if not outgoing and merchant and evidence.card_merchant != merchant:
        # A card credit can use either exact spelling, but only a revenue account.
        candidates = [*candidates, *by_name.get(evidence.card_merchant or "", [])]
    if domain:
        recipient_key = normalize_title(blik_recipient) if blik_recipient else None
        historical = blik_history.get((domain, recipient_key), {})
        candidates, name_only = _blik_expense_candidates(
            domain, by_name, historical, named if blik_recipient else []
        )
        if historical:
            details.append("Same domain on previously enriched BLIK payments")
        if not candidates and recipient_key and blik_history.get((domain, None)):
            manual_reason = (
                manual_reason
                or "Past payments to this domain do not confirm this recipient's account."
            )
        if name_only:
            manual_reason = (
                manual_reason
                or "The expense account name matches part of the domain. Verify the merchant."
            )
    targets = [
        AliorAccountCandidate(id=account.id, name=account.name)
        for account in candidates
        if eligible_counterparty(account, outgoing)
    ]
    exact_card_match = False
    partial_card_choice = False
    shortened_card_name = False
    if outgoing and merchant:
        statement_merchant = evidence.card_merchant or merchant
        matches = card_candidates(
            merchant, statement_merchant, expense_names, card_history
        )
        if statement_merchant != merchant:
            candidates = [*candidates, *by_name.get(statement_merchant, [])]
        exact = [
            match
            for match in matches
            if match.match in {"both", "merchant", "statement"}
        ]
        exact_card_match = bool(exact)
        targets = [
            AliorAccountCandidate(id=match.id, name=match.name)
            for match in exact or matches
        ]
        incomplete = _INCOMPLETE_CARD_COMPANY_NAME.search(merchant)
        if (
            incomplete
            and not exact
            and (short_name := merchant[: incomplete.start()].strip())
        ):
            aliases = (
                short_name,
                f"{short_name} sp. z o.o.",
                f"{short_name} spółka z ograniczoną odpowiedzialnością",
            )
            similar = [
                account for alias in aliases for account in by_name.get(alias, [])
            ]
            candidates = [*candidates, *similar]
            alias_targets = [
                AliorAccountCandidate(id=account.id, name=account.name)
                for account in similar
                if eligible_counterparty(account, outgoing=True)
            ]
            if alias_targets or not matches:
                targets = alias_targets
                name = _card_display_name(evidence, short_name)
                shortened_card_name = True
        if matches and not exact and not shortened_card_name:
            partial_card_choice = manual_reason is None and bool(targets)
            manual_reason = manual_reason or "Only partial merchant names match."

    expected_type = "expense" if outgoing else "revenue"
    numbered_account_choice = False
    if number and name:
        competing = {account.id for account in named if account.type == expected_type}
        if competing - {account.id for account in numbered}:
            numbered_account_choice = manual_reason is None and bool(targets)
            manual_reason = (
                manual_reason
                or "The statement name and account number point to different accounts."
            )
    inactive = any(
        account.type == expected_type and account.active is not True
        for account in candidates
    )
    if inactive:
        manual_reason = (
            manual_reason or "A matching account is inactive or its status is unknown."
        )
    if (
        not manual_reason
        and current
        and len(targets) == 1
        and current.id == targets[0].id
    ):
        return None
    if current and has_existing_assignment:
        if (
            not targets
            and not manual_reason
            and (not name or normalize_title(current.name) == normalize_title(name))
        ):
            return None
        manual_reason = (
            manual_reason or "The transaction already has a different counterparty."
        )
    restriction = assignment_restriction(tx, outgoing)
    requires_name_confirmation = (
        shortened_card_name
        and not has_existing_assignment
        and manual_reason is None
        and restriction is None
    )
    allows_candidate_choice = (
        (
            exact_card_match
            and len(targets) > 1
            and not has_existing_assignment
            and manual_reason is None
            and restriction is None
        )
        or (
            (partial_card_choice or numbered_account_choice)
            and not inactive
            and not has_existing_assignment
            and restriction is None
        )
        or (requires_name_confirmation and bool(targets))
    )
    target_names = {target.name for target in targets}
    has_case_variants = len({name.casefold() for name in target_names}) < len(
        target_names
    )
    if len(targets) > 1 and not requires_name_confirmation:
        manual_reason = manual_reason or (
            "Matching Firefly accounts differ only in letter case. Choose the destination account."
            if has_case_variants and allows_candidate_choice
            else "Several Firefly accounts match this evidence."
        )

    manual_reason = manual_reason or restriction
    if (
        merchant
        and not targets
        and not shortened_card_name
        and _INCOMPLETE_CARD_COMPANY_NAME.search(merchant)
    ):
        manual_reason = (
            manual_reason
            or "The statement merchant name appears incomplete. Verify the expense account name."
        )
    # A merchant name or payment domain can name a new expense account. A
    # transfer account number by itself cannot name one.
    new_name = None
    if outgoing and name and not targets and not manual_reason:
        new_name = domain if prefer_blik_domain_name and domain else name
    if requires_name_confirmation:
        manual_reason = (
            "The statement merchant name appears incomplete. Confirm the account name."
        )
    if not targets and not new_name:
        manual_reason = (
            manual_reason or "No active Firefly counterparty matches this evidence."
        )
    return AliorCounterpartyProposal(
        evidence=" · ".join(details),
        has_existing_assignment=has_existing_assignment,
        requires_pair_confirmation=confirm_p2p_pair and manual_reason is None,
        requires_name_confirmation=requires_name_confirmation,
        allows_candidate_choice=allows_candidate_choice,
        preferred_account_id=targets[0].id
        if allows_candidate_choice and not requires_name_confirmation
        else None,
        candidates=sorted(
            targets, key=lambda account: (account.name.casefold(), account.id)
        ),
        new_account_name=new_name,
        creation_group=new_name,
        manual_reason=manual_reason,
    )


def add_alior_proposals(
    rows: list[AliorOperationResult],
    transactions: list[SimplifiedTx],
    accounts: list[SimplifiedAccount],
) -> None:
    txs = {tx.id: tx for tx in transactions}
    by_name: dict[str, list[SimplifiedAccount]] = defaultdict(list)
    by_number: dict[str, list[SimplifiedAccount]] = defaultdict(list)
    expense_names: dict[str, list[SimplifiedAccount]] = defaultdict(list)
    for account in accounts:
        name = normalize_title(account.name)
        by_name[name].append(account)
        if eligible_counterparty(account, outgoing=True):
            expense_names[name].append(account)
        for number in numbers(account):
            by_number[number].append(account)
    blik_history = _blik_account_history(transactions, accounts)
    card_history: Counter[tuple[str, int]] = Counter()
    for tx in transactions:
        if (
            tx.type.value == "withdrawal"
            and tx.destination_account
            and TxTag.duplicate_delete not in tx.tags
            and (merchant := card_merchant(tx.description))
        ):
            card_history[merchant, tx.destination_account.id] += 1

    creations: dict[str, list[tuple[str, AliorCounterpartyProposal]]] = defaultdict(
        list
    )
    for row in rows:
        if not row.bank or not row.firefly:
            continue
        if row.pairing is not None or len(row.bank) != 1 or len(row.firefly) != 1:
            if any(
                normalize_alior_description(bank.description).kind != "other"
                for bank in row.bank
            ):
                row.proposal_review = (
                    "Review the operations individually before choosing corrections."
                )
            continue
        bank = row.bank[0]
        tx = txs[row.firefly[0].id]
        if tx.type.value == "transfer" or TxTag.duplicate_delete in tx.tags:
            continue
        evidence = normalize_alior_description(bank.description)
        imported = normalize_alior_description(tx.description)
        blik_recipients = (
            _blik_note_recipients(tx, bank.amount)
            if evidence.kind == "blik_online"
            and TxTag.blik_done in tx.tags
            and tx.type.value == "withdrawal"
            and bank.booking_date == tx.date
            else {}
        )
        legacy_base = _legacy_blik_base(tx)
        same_domain = (
            evidence.payment_domain is not None
            and evidence.payment_domain == imported.payment_domain
        )
        blik_recipient = _matching_blik_recipient(
            evidence,
            blik_recipients,
            accept_legacy_company_format=legacy_base is not None or same_domain,
        )
        legacy_repair = (
            legacy_base if blik_recipient and evidence.payment_domain else None
        )
        strong_pair = (
            row.status == "confirmed"
            or (
                row.reason == "unknown_counterparty"
                and has_matching_transfer_title(evidence, imported, tx.description)
            )
            or (row.reason == "generic_blik" and (same_domain or blik_recipient))
        )
        confirm_blik_pair = (
            (not strong_pair or legacy_repair is not None)
            and row.status == "balanced_group"
            and row.reason == "generic_blik"
            and evidence.kind == imported.kind == "blik_online"
            and evidence.payment_domain is not None
            and (
                legacy_repair is not None
                or (
                    TxTag.blik_done not in tx.tags
                    and (
                        evidence.payment_domain_from_statement_field
                        or evidence.blik_recipient_details is not None
                    )
                )
            )
            and imported.payment_domain is None
            and imported.payment_reference is None
            and tx.type.value == "withdrawal"
            and bank.booking_date == tx.date
        )
        manual_reason = (
            None
            if strong_pair or confirm_blik_pair
            else "Verify which Firefly transaction matches this evidence."
        )
        if row.reason == "date_difference":
            manual_reason = "The booking dates differ."
        if evidence.payment_domain and imported.payment_domain and not same_domain:
            manual_reason = "The payment domains in Alior and Firefly differ."
        domain_issue = None
        if (
            evidence.has_conflicting_payment_domains
            or imported.has_conflicting_payment_domains
        ):
            domain_issue = "Several payment domains appear in the evidence."
        elif evidence.has_invalid_payment_domain or imported.has_invalid_payment_domain:
            domain_issue = "The BLIK payment domain is incomplete or unreadable."
        if domain_issue:
            manual_reason = domain_issue
        if (
            blik_recipients
            and (evidence.blik_recipient_details or evidence.payment_domain)
            and not blik_recipient
        ):
            manual_reason = (
                manual_reason
                or "The BLIK notes do not confirm the recipient shown on the statement."
            )
        if tx.transaction_journal_id is None:
            manual_reason = "Firefly did not provide a transaction journal ID."

        blik = _blik_proposal(
            bank, evidence, imported, tx, row.currency, manual_reason, legacy_repair
        )
        code = evidence.merchant_category_code
        mcc = (
            _mcc_proposal(code, tx.tags)
            if code and row.status == "confirmed" and manual_reason is None
            else None
        )
        counterparty = _counterparty_proposal(
            bank,
            evidence,
            imported,
            tx,
            by_name,
            by_number,
            expense_names,
            card_history,
            blik_history,
            manual_reason,
            matched_blik_reference=row.reason == "blik_reference",
            blik_recipient=blik_recipient,
            prefer_blik_domain_name=legacy_repair is not None
            or (
                same_domain
                and blik_recipient is not None
                and (
                    (evidence.blik_recipient_details or "").startswith('"')
                    or normalize_title(blik_recipient).endswith(_BLIK_BANK_SUFFIX)
                    or _blik_label_matches(evidence, normalize_title(blik_recipient))
                )
            ),
            confirm_p2p_pair=(
                row.reason == "unknown_counterparty"
                and evidence.kind == imported.kind == "p2p"
                and evidence.operation_title is None
                and imported.operation_title is None
                and bank.booking_date == tx.date
            ),
        )
        if domain_issue and not (blik or counterparty):
            row.proposal_review = domain_issue
        if blik or mcc or counterparty:
            row.proposals = AliorTransactionProposals(
                transaction_id=tx.id,
                page=bank.page,
                requires_blik_pair_confirmation=confirm_blik_pair
                and manual_reason is None,
                blik=blik,
                mcc=mcc,
                counterparty=counterparty,
            )
        if counterparty and counterparty.creation_group:
            number = (
                canonical_number(bank.counterparty_account or "")
                if evidence.kind == "domestic_transfer"
                else ""
            )
            # Compare evidence across spelling variants without changing the new account name.
            creations[normalize_title(counterparty.creation_group)].append(
                (number, counterparty)
            )

    for group in creations.values():
        if len({number for number, _ in group if number}) > 1:
            for _, proposal in group:
                proposal.manual_reason = (
                    "This name appears with different account numbers."
                )
                proposal.new_account_name = None
                proposal.creation_group = None
                proposal.requires_pair_confirmation = False
                proposal.requires_name_confirmation = False

    for row in rows:
        if (proposal := row.proposals) is not None:
            proposal.revision = proposal_revision(
                row.bank[0],
                proposal,
                txs[proposal.transaction_id],
                row.manual_pair.operation_index if row.manual_pair else None,
            )
