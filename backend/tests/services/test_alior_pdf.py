from datetime import date
from decimal import Decimal

import pytest

from services.reconciliation.alior_pdf import AliorPdfParseError, parse_pdf

ACCOUNT = "11 2222 3333 4444 5555 6666 7777"
COUNTERPARTY = "99 8888 7777 6666 5555 4444 3333"


def _pdf(streams: list[list[str]]) -> bytes:
    """Build a synthetic PDF from drawing commands with Polish glyphs."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
        b"/Encoding << /BaseEncoding /WinAnsiEncoding "
        b"/Differences [179 /lslash 185 /aogonek 202 /Eogonek "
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
) -> list[str]:
    commands = [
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


def test_accepts_empty_period_with_equal_balances():
    statement = parse_pdf(_pdf([_statement_page(1, 1, [], closing="1 000,00")]))
    assert statement.operations == ()


def test_rejects_non_pdf():
    with pytest.raises(AliorPdfParseError, match="Page 1: cannot open the PDF"):
        parse_pdf(b"invalid")
