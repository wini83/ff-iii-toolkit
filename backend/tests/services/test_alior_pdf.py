from datetime import date
from decimal import Decimal

import pytest

from services.reconciliation.alior_pdf import AliorPdfParseError, parse_pdf

ACCOUNT = "11 2222 3333 4444 5555 6666 7777"
COUNTERPARTY = "99 8888 7777 6666 5555 4444 3333"
DEPOSIT_NOTICE = (
    "Środki pieniężne zgromadzone na rachunku bankowym, "
    "dla którego został wygenerowany niniejszy wyciąg, chronione są w ustawowym zakresie."
)


def _pdf(streams: list[list[str]]) -> bytes:
    """Build a synthetic PDF from drawing commands with Polish glyphs."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
        b"/Encoding << /BaseEncoding /WinAnsiEncoding "
        b"/Differences [140 /Sacute 165 /Aogonek 179 /lslash 185 /aogonek 191 /zdotaccent 202 /Eogonek "
        b"234 /eogonek 241 /nacute] >> >>",
    ]
    page_ids = []
    for commands in streams:
        page_id = len(objects) + 1
        page_ids.append(f"{page_id} 0 R")
        stream = "\n".join(commands).encode("cp1250")
        objects.extend(
            [
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
                f"/Resources << /Font << /F1 3 0 R >> >> "
                f"/Contents {page_id + 1} 0 R >>".encode(),
                f"<< /Length {len(stream)} >>\nstream\n".encode()
                + stream
                + b"\nendstream",
            ]
        )
    objects[1] = (
        f"<< /Type /Pages /Count {len(page_ids)} /Kids [{' '.join(page_ids)}] >>".encode()
    )
    payload = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(payload))
        payload.extend(f"{number} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(payload)
    size = len(objects) + 1
    payload.extend(f"xref\n0 {size}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        payload.extend(f"{offset:010} 00000 n \n".encode())
    payload.extend(
        f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    )
    return bytes(payload)


def _text(x: float, y: float, value: str) -> str:
    return f"BT /F1 8 Tf {x} {y} Td ({value}) Tj ET"


def _statement_page(
    index: int,
    total: int,
    rows: list[tuple[str, str, str, str, str]],
    closing: str = "1 047,66",
    statement_number: str = "10",
) -> list[str]:
    commands = [
        _text(70, 810, f"Nr wyciągu: {statement_number}"),
        _text(70, 795, "Wyciąg za okres: 2026.09.01 - 2026.09.30"),
        _text(70, 775, f"Strona {index} z {total}"),
        _text(70, 760, "Wyciąg z rachunku bankowego"),
    ]
    top = 709
    if index == 1:
        commands.extend(
            [
                _text(70, 555, f"Numer rachunku: {ACCOUNT}"),
                _text(328, 555, "Saldo początkowe: 1 000,00"),
                _text(328, 545, f"Saldo końcowe: {closing}"),
                _text(70, 525, "Waluta rachunku: PLN"),
                _text(70, 367, "DATA KSIĘGOWANIA"),
                _text(163, 367, "OPIS"),
                _text(455, 367, "KWOTA"),
                _text(525, 367, "SALDO"),
            ]
        )
        top = 348
    commands.extend(
        [
            f"70.5 {top} m 70.5 145 l S",
            f"565.5 {top} m 565.5 145 l S",
            f"70 {top} m 565 {top} l S",
        ]
    )
    for i, (booking, operation, description, amount, balance) in enumerate(rows):
        y = top - 12 - i * 64
        commands.extend(
            [
                _text(71, y, booking),
                _text(71, y - 10, operation),
                _text(445, y, amount),
                _text(510, y, balance),
            ]
        )
        for line, text in enumerate(description.splitlines()):
            commands.append(_text(163, y - line * 10, text))
        commands.append(f"70 {y - 52} m 565 {y - 52} l S")
    commands.append(_text(70, 125, "Alior Bank SA"))
    return commands


@pytest.fixture
def statement_pages():
    return [
        _statement_page(
            1,
            2,
            [
                (
                    "2026.09.01",
                    "2026.08.31",
                    "PLATNOSC KARTA\nExample shop 0000 XXXX XXXX 0000\nKod MCC: 1000",
                    "-12,34",
                    "987,66",
                ),
                ("2026.09.15", "", "ZWROT", "+10,00", "997,66"),
            ],
        ),
        _statement_page(
            2,
            2,
            [
                (
                    "2026.09.30",
                    "2026.09.30",
                    f"PRZELEW\n{COUNTERPARTY} Example Business\nFaktura testowa",
                    "+50,00",
                    "1 047,66",
                ),
            ],
        ),
        [_text(56, 770, "Zestawienie opłat"), _text(480, 50, "Strona 1 z 2")],
        [
            _text(56, 790, "Szczegółowe zestawienie zapłaconych opłat za rachunek"),
            _text(480, 50, "Strona 2 z 2"),
        ],
    ]


def test_extracts_statement_and_preserves_operation_evidence(statement_pages, tmp_path):
    path = tmp_path / "synthetic.pdf"
    path.write_bytes(_pdf(statement_pages))
    statement = parse_pdf(path)

    assert statement.account == ACCOUNT.replace(" ", "")
    assert statement.currency == "PLN"
    assert statement.date_from == date(2026, 9, 1)
    assert statement.date_to == date(2026, 9, 30)
    assert statement.opening_balance == Decimal("1000.00")
    assert statement.closing_balance == Decimal("1047.66")
    card, refund, transfer = statement.operations
    assert card.booking_date == date(2026, 9, 1)
    assert card.operation_date == date(2026, 8, 31)
    assert card.amount == Decimal("-12.34")
    assert card.running_balance == Decimal("987.66")
    assert (
        card.description
        == "PLATNOSC KARTA Example shop 0000 XXXX XXXX 0000 Kod MCC: 1000"
    )
    assert card.counterparty_account is None
    assert refund.operation_date is None
    assert transfer.amount == Decimal("50.00")
    assert transfer.counterparty_account == COUNTERPARTY.replace(" ", "")
    assert (
        transfer.description
        == f"PRZELEW {COUNTERPARTY} Example Business Faktura testowa"
    )
    assert [operation.page for operation in statement.operations] == [1, 1, 2]


@pytest.mark.parametrize(
    ("original", "replacement", "error"),
    [
        ("+50,00", "+51,00", "running balance mismatch at operation 3"),
        ("+50,00", "invalid", "invalid operation amount"),
        ("697 Td (2026.09.30", "697 Td (2026.09.31", "invalid calendar date"),
        ("697 Td (2026.09.30", "697 Td (2026.08.31", "booking date outside"),
        (
            "697 Td (2026.09.30",
            "697 Td (",
            "booking date and amounts are on different lines",
        ),
        ("Strona 2 z 2", "Strona 1 z 2", "page sequence differs"),
        ("565.5 709 m 565.5 145 l S", "", "invalid operations table frame"),
    ],
)
def test_reports_inconsistent_page(statement_pages, original, replacement, error):
    statement_pages[1] = [
        command.replace(original, replacement) for command in statement_pages[1]
    ]
    with pytest.raises(AliorPdfParseError, match=rf"Page 2: .*{error}") as exc:
        parse_pdf(_pdf(statement_pages))
    assert exc.value.page == 2


def test_reports_last_statement_page_when_closing_balance_differs(statement_pages):
    statement_pages[0] = [
        command.replace("1 047,66", "1 047,67") for command in statement_pages[0]
    ]
    with pytest.raises(AliorPdfParseError, match="Page 2: .*closing balance on page 1"):
        parse_pdf(_pdf(statement_pages))


def test_reports_missing_statement_page(statement_pages):
    with pytest.raises(AliorPdfParseError, match="Page 2: missing statement page"):
        parse_pdf(_pdf(statement_pages[:1]))


@pytest.mark.parametrize("notice", ["Komunikaty", DEPOSIT_NOTICE])
@pytest.mark.parametrize(
    ("extra_command", "error"),
    [
        (None, None),
        (_text(70, 600, "2026.09.30 wejście w życie nowej tabeli opłat"), None),
        (_text(71, 712, "2026.09.30"), "missing or invalid operations table frame"),
        ("70.5 709 m 70.5 145 l S", "missing or invalid operations table frame"),
    ],
)
def test_last_statement_page_may_contain_only_notices(
    statement_pages, notice, extra_command, error
):
    for index in (1, 2):
        statement_pages[index - 1] = [
            line.replace(f"Strona {index} z 2", f"Strona {index} z 3")
            for line in statement_pages[index - 1]
        ]
    notices = [
        _text(70, 810, "Nr wyciągu: 10"),
        _text(70, 795, "Wyciąg za okres: 2026.09.01 - 2026.09.30"),
        _text(70, 775, "Strona 3 z 3"),
        _text(70, 760, "Wyciąg z rachunku bankowego"),
        _text(74, 680, notice),
        _text(70, 625, "Informacja dla klienta"),
    ]
    if notice == DEPOSIT_NOTICE:
        notices.extend(
            [
                _text(70, 785, "Data wyciągu: 2026.09.30"),
                _text(
                    70, 730, "Numer rachunku sprzed przeniesienia do Alior Banku SA:"
                ),
                _text(70, 720, ACCOUNT),
            ]
        )
    if extra_command is not None:
        notices.append(extra_command)
    statement_pages.insert(2, notices)

    if error is not None:
        with pytest.raises(AliorPdfParseError, match=f"Page 3: {error}"):
            parse_pdf(_pdf(statement_pages))
    else:
        statement = parse_pdf(_pdf(statement_pages))
        assert [operation.page for operation in statement.operations] == [1, 1, 2]
        assert statement.closing_balance == Decimal("1047.66")


@pytest.mark.parametrize("amount_offset", [0, 10])
@pytest.mark.parametrize("notice", ["Komunikaty", DEPOSIT_NOTICE])
def test_notices_page_with_offsetting_operations_and_no_frame_is_rejected(
    amount_offset, notice
):
    first = _statement_page(1, 2, [], closing="1 000,00")
    last = [
        _text(70, 810, "Nr wyciągu: 10"),
        _text(70, 795, "Wyciąg za okres: 2026.09.01 - 2026.09.30"),
        _text(70, 775, "Strona 2 z 2"),
        _text(70, 760, "Wyciąg z rachunku bankowego"),
        _text(74, 680, notice),
        _text(71, 625, "2026.09.30"),
        _text(163, 625, "Przelew"),
        _text(445, 625 - amount_offset, "-50,00"),
        _text(510, 625 - amount_offset, "950,00"),
        _text(71, 570, "2026.09.30"),
        _text(163, 570, "Zwrot"),
        _text(445, 570 - amount_offset, "+50,00"),
        _text(510, 570 - amount_offset, "1 000,00"),
    ]
    with pytest.raises(
        AliorPdfParseError, match="Page 2: missing or invalid operations table frame"
    ):
        parse_pdf(_pdf([first, last]))


def test_deposit_footer_does_not_hide_unreadable_operations():
    first = _statement_page(1, 2, [], closing="1 000,00")
    last = [
        _text(70, 810, "Nr wyciągu: 10"),
        _text(70, 795, "Wyciąg za okres: 2026.09.01 - 2026.09.30"),
        _text(70, 775, "Strona 2 z 2"),
        _text(70, 760, "Wyciąg z rachunku bankowego"),
        _text(71, 697, "2026.09.3?"),
        _text(163, 697, "Przelew"),
        _text(445, 697, "-50,00"),
        _text(510, 697, "950,00"),
        _text(71, 626, "2026.09.3?"),
        _text(163, 626, "Zwrot"),
        _text(445, 626, "+50,00"),
        _text(510, 626, "1 000,00"),
        _text(70, 212, DEPOSIT_NOTICE),
    ]
    with pytest.raises(
        AliorPdfParseError, match="Page 2: missing or invalid operations table frame"
    ):
        parse_pdf(_pdf([first, last]))


@pytest.mark.parametrize("appendix_number", [2, 1])
def test_fee_appendix_can_report_no_fees(statement_pages, appendix_number):
    statement_pages[-1] = [
        _text(101, 781, "Brak opłat i naliczonych odsetek w okresie rozliczeniowym"),
        _text(61, 744, "Informacje dodatkowe"),
        _text(480, 50, f"Strona {appendix_number} z 2"),
    ]
    if appendix_number == 1:
        with pytest.raises(AliorPdfParseError, match="Page 4: unexpected page"):
            parse_pdf(_pdf(statement_pages))
    else:
        assert len(parse_pdf(_pdf(statement_pages)).operations) == 3


@pytest.mark.parametrize("opening_label", ["Saldo początkowe", "Saldo poczatkowe"])
def test_accepts_empty_period_with_equal_balances(opening_label):
    page = _statement_page(1, 1, [], closing="1 000,00")
    page = [command.replace("Saldo początkowe", opening_label) for command in page]
    statement = parse_pdf(_pdf([page]))
    assert statement.opening_balance == Decimal("1000.00")
    assert statement.operations == ()


def test_rejects_non_pdf():
    with pytest.raises(AliorPdfParseError, match="Page 1: cannot open the PDF"):
        parse_pdf(b"invalid")


def test_rejects_counterparty_number_in_place_of_statement_account():
    page = _statement_page(
        1,
        1,
        [
            (
                "2026.09.01",
                "",
                f"PRZELEW\nNumer rachunku: {COUNTERPARTY}",
                "+50,00",
                "1 050,00",
            ),
        ],
        closing="1 050,00",
    )
    page.remove(_text(70, 555, f"Numer rachunku: {ACCOUNT}"))

    with pytest.raises(
        AliorPdfParseError, match="Page 1: missing or invalid account number"
    ):
        parse_pdf(_pdf([page]))


def test_rejects_pages_from_different_statements(statement_pages):
    statement_pages[1] = [
        command.replace("Nr wyciągu: 10", "Nr wyciągu: 11")
        for command in statement_pages[1]
    ]

    with pytest.raises(AliorPdfParseError, match="Page 2: statement number differs"):
        parse_pdf(_pdf(statement_pages))


@pytest.mark.parametrize("page", [1, 2])
@pytest.mark.parametrize("number_line", ["", "Nr wyciągu:", "Nr wyciągu: 11 A"])
def test_rejects_missing_or_invalid_statement_number(
    statement_pages, page, number_line
):
    commands = statement_pages[page - 1]
    commands.remove(_text(70, 810, "Nr wyciągu: 10"))
    if number_line:
        commands.append(_text(70, 810, number_line))

    with pytest.raises(
        AliorPdfParseError, match=f"Page {page}: missing or invalid statement number"
    ) as exc:
        parse_pdf(_pdf(statement_pages))
    assert exc.value.page == page


def test_rejects_empty_operation_rows_even_when_balances_match():
    first = _statement_page(1, 2, [], closing="1 000,00")
    second = _statement_page(
        2,
        2,
        [
            ("2026.09.01", "", "PAYMENT", "-10,00", "990,00"),
            ("2026.09.01", "", "REFUND", "+10,00", "1 000,00"),
        ],
    )
    second = [
        command
        for command in second
        if not command.startswith("BT")
        or any(
            text in command for text in ("Nr wyciągu", "Wyciąg", "Strona", "Alior Bank")
        )
    ]

    with pytest.raises(
        AliorPdfParseError, match="Page 2: operation row 1 has no extractable text"
    ):
        parse_pdf(_pdf([first, second]))


@pytest.mark.parametrize(
    ("credits", "debits", "error"),
    [
        ("+60,00", "-12,34", None),
        ("+61,00", "12,34", "credits"),
        ("+60,00", "13,34", "debits"),
    ],
)
def test_validates_printed_totals_independently_of_running_balance(
    statement_pages, credits, debits, error
):
    statement_pages[0].extend(
        [
            _text(328, 535, f"Uznania ogółem: {credits}"),
            _text(328, 525, f"Obciążenia ogółem {debits}"),
        ]
    )
    content = _pdf(statement_pages)

    if error is None:
        assert len(parse_pdf(content).operations) == 3
    else:
        with pytest.raises(AliorPdfParseError, match=f"Page 1: computed {error}"):
            parse_pdf(content)
