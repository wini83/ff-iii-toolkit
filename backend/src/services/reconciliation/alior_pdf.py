"""Read and validate the text-based Alior account statement layout."""

import re
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from io import BytesIO
from os import PathLike
from typing import BinaryIO

import pdfplumber
from pdfplumber.page import Page

from services.csv_reader import parse_amount

_DATE = r"[0-9]{4}\.[0-9]{2}\.[0-9]{2}"
_MONEY = r"[+\-−]?(?:[0-9]+|[0-9]{1,3}(?: [0-9]{3})+),[0-9]{2}"
_ACCOUNT = r"(?:[0-9]{26}|[0-9]{2}(?: [0-9]{4}){6})(?![0-9])"
_PERIOD = rf"^Wyciąg za okres: *({_DATE}) *[-–] *({_DATE})$"
_PAGE_NUMBER = r"^Strona ([1-9][0-9]*) z ([1-9][0-9]*)$"
_STATEMENT_NUMBER = r"^Nr wyciągu: *([^\s]+)$"
_STATEMENT_TITLE = "Wyciąg z rachunku bankowego"
_OPERATIONS_HEADER = "DATA KSIĘGOWANIA OPIS KWOTA SALDO"
_NOTICES_TITLE = "Komunikaty"
_DEPOSIT_NOTICE_START = (
    "Środki pieniężne zgromadzone na rachunku bankowym, "
    "dla którego został wygenerowany niniejszy wyciąg,"
)
_PREVIOUS_ACCOUNT_LABEL = "Numer rachunku sprzed przeniesienia do Alior Banku SA:"
_CONTINUATION_HEADER_LINE = re.compile(
    rf"(?:{_STATEMENT_NUMBER}|{_PERIOD}|{_PAGE_NUMBER}"
    rf"|Data wyciągu: *{_DATE}|{re.escape(_STATEMENT_TITLE)})"
)
_APPENDIX_TITLE = "Zestawienie opłat"
_APPENDIX_CONTINUATION = "Szczegółowe zestawienie zapłaconych opłat za rachunek"
_APPENDIX_NO_FEES = "Brak opłat i naliczonych odsetek w okresie rozliczeniowym"

# Coordinates in PDF points for the Alior A4 statement. The row rules span
# the table, but its four columns have no internal vertical rules.
_LEFT, _RIGHT = 70.5, 565.5
_COLUMN_STARTS = (160, 430, 498)


class AliorPdfParseError(ValueError):
    """A statement cannot be read or its printed balances disagree."""

    def __init__(self, page: int, message: str) -> None:
        self.page = page
        super().__init__(f"Page {page}: {message}")


@dataclass(frozen=True, slots=True)
class AliorOperation:
    booking_date: date
    operation_date: date | None
    amount: Decimal
    description: str
    counterparty_account: str | None
    running_balance: Decimal
    page: int


@dataclass(frozen=True, slots=True)
class AliorStatement:
    account: str
    currency: str
    date_from: date
    date_to: date
    opening_balance: Decimal
    closing_balance: Decimal
    operations: tuple[AliorOperation, ...]


def parse_pdf(
    source: str | PathLike[str] | BinaryIO | bytes, *, max_pages: int | None = None
) -> AliorStatement:
    """Read one Alior statement in PDF order and verify each booked balance.

    Booking dates must be within the statement period. Operation dates can
    precede it. All statement pages must carry the same statement number.
    The last statement page may contain only notices or the legal footer.
    Optional fee-summary appendix pages carry separate numbering.
    Descriptions include the original detail lines, including any names,
    merchant text, payment references and account evidence printed by Alior.
    """
    try:
        document = pdfplumber.open(
            BytesIO(source) if isinstance(source, bytes) else source
        )
    except Exception:
        raise AliorPdfParseError(1, "cannot open the PDF") from None

    with document as pdf:
        try:
            pages = pdf.pages
        except Exception:
            raise AliorPdfParseError(1, "cannot read PDF pages") from None
        if not pages:
            raise AliorPdfParseError(1, "PDF contains no pages")
        if max_pages is not None and len(pages) > max_pages:
            raise AliorPdfParseError(1, f"PDF exceeds the {max_pages}-page limit")

        first = _page_text(pages[0])
        first_frame = _table_frame(pages[0], 1)
        assert first_frame is not None
        header = _statement_header(pages[0], first_frame[0])
        date_from, date_to = _statement_period(header, 1)
        statement_pages = _numbering(header, 1)[1]
        statement_number = _statement_number(header, 1)
        account = _required(
            rf"\bNumer rachunku: *({_ACCOUNT})(?= |$)", header, 1, "account number"
        )[1]
        currency = _required(
            r"\bWaluta rachunku: *([A-Z]{3})(?= |$)", header, 1, "account currency"
        )[1]
        opening = _money(
            _required(
                rf"\bSaldo pocz[ąa]tkowe: *({_MONEY})$", header, 1, "opening balance"
            )[1]
        )
        closing = _money(
            _required(rf"\bSaldo końcowe: *({_MONEY})$", header, 1, "closing balance")[
                1
            ]
        )

        expected_credits = _printed_total(header, "Uznania ogółem")
        expected_debits = _printed_total(header, "Obciążenia ogółem")
        operations: list[AliorOperation] = []
        balance = opening
        appendix_pages = len(pages) - statement_pages
        for number, page in enumerate(pages, start=1):
            try:
                page_text = first if number == 1 else _page_text(page)
                if number > statement_pages:
                    _validate_appendix(
                        page_text, number, number - statement_pages, appendix_pages
                    )
                    continue
                if number == 1:
                    frame, page_header = first_frame, header
                else:
                    notices_header = (
                        _notices_header(page_text)
                        if number == statement_pages
                        else None
                    )
                    frame = _table_frame(
                        page, number, allow_missing=notices_header is not None
                    )
                    if frame is None:
                        assert notices_header is not None
                        _validate_notices_columns(page, number)
                        page_header = notices_header
                    else:
                        page_header = _statement_header(page, frame[0])
                if (
                    _STATEMENT_TITLE not in page_header.splitlines()
                    or _numbering(page_header, number) != (number, statement_pages)
                    or _statement_period(page_header, number) != (date_from, date_to)
                ):
                    raise AliorPdfParseError(
                        number, "statement header or page sequence differs"
                    )
                if (
                    number > 1
                    and _statement_number(page_header, number) != statement_number
                ):
                    raise AliorPdfParseError(number, "statement number differs")
                if frame is None:
                    continue
                for operation in _page_operations(page, page_text, number, frame):
                    if not date_from <= operation.booking_date <= date_to:
                        raise AliorPdfParseError(
                            number, "booking date outside the statement period"
                        )
                    balance += operation.amount
                    if balance != operation.running_balance:
                        raise AliorPdfParseError(
                            number,
                            f"running balance mismatch at operation {len(operations) + 1}",
                        )
                    operations.append(operation)
            finally:
                page.close()

        if statement_pages > len(pages):
            raise AliorPdfParseError(len(pages) + 1, "missing statement page")
        if balance != closing:
            raise AliorPdfParseError(
                statement_pages,
                "computed balance does not match the closing balance on page 1",
            )
        if (
            expected_credits is not None
            and sum(op.amount for op in operations if op.amount > 0) != expected_credits
        ):
            raise AliorPdfParseError(
                1, "computed credits do not match the printed total"
            )
        if expected_debits is not None and -sum(
            op.amount for op in operations if op.amount < 0
        ) != abs(expected_debits):
            raise AliorPdfParseError(
                1, "computed debits do not match the printed total"
            )
        return AliorStatement(
            account=account.replace(" ", ""),
            currency=currency,
            date_from=date_from,
            date_to=date_to,
            opening_balance=opening,
            closing_balance=closing,
            operations=tuple(operations),
        )


def _page_text(page: Page) -> str:
    try:
        text = page.extract_text()
    except Exception:
        raise AliorPdfParseError(page.page_number, "cannot extract PDF text") from None
    if not text.strip():
        raise AliorPdfParseError(page.page_number, "page has no extractable text")
    return "\n".join(" ".join(line.split()) for line in text.splitlines())


def _statement_header(page: Page, table_top: float) -> str:
    x0, top, x1, _ = page.bbox
    return _page_text(page.within_bbox((x0, top, x1, table_top)))


def _notices_header(text: str) -> str | None:
    marker = re.search(
        rf"^(?:{_NOTICES_TITLE}$|{_DEPOSIT_NOTICE_START})", text, re.MULTILINE
    )
    if marker is None:
        return None
    header = text[: marker.start()]
    if marker[0] == _DEPOSIT_NOTICE_START:
        # The deposit notice also appears below transactions on ordinary pages.
        header = _deposit_footer_header(header)
        if header is None:
            return None
    notices = text[marker.end() :]
    if (
        _OPERATIONS_HEADER not in text.splitlines()
        and not re.search(rf"^{_DATE}(?= |$)", header, re.MULTILINE)
        and not re.search(
            rf"^{_DATE} (?:.+? )?{_MONEY} {_MONEY}$", notices, re.MULTILINE
        )
    ):
        return header
    return None


def _deposit_footer_header(text: str) -> str | None:
    header, account_label, account = text.strip().partition(
        f"\n{_PREVIOUS_ACCOUNT_LABEL}\n"
    )
    if account_label and not re.fullmatch(rf"(?:{_ACCOUNT}|[-–—])", account):
        return None
    if not all(
        _CONTINUATION_HEADER_LINE.fullmatch(line) for line in header.splitlines()
    ):
        return None
    return header


def _statement_number(header: str, page: int) -> str:
    return _required(_STATEMENT_NUMBER, header, page, "statement number")[1]


def _printed_total(header: str, label: str) -> Decimal | None:
    prefix = rf"\b{re.escape(label)}(?=[: ]|$) *:?"
    if not re.search(prefix, header, re.MULTILINE):
        return None
    match = _required(rf"{prefix} *({_MONEY})(?= |$)", header, 1, label)
    return _money(match[1])


def _required(pattern: str, text: str, page: int, field: str) -> re.Match[str]:
    match = re.search(pattern, text, re.MULTILINE)
    if match is None:
        raise AliorPdfParseError(page, f"missing or invalid {field}")
    return match


def _numbering(text: str, page: int) -> tuple[int, int]:
    match = _required(_PAGE_NUMBER, text, page, "printed page number")
    return int(match[1]), int(match[2])


def _validate_appendix(text: str, page: int, index: int, total: int) -> None:
    titles = {_APPENDIX_TITLE} if index == 1 else {_APPENDIX_CONTINUATION}
    if index == total == 2:
        titles.add(_APPENDIX_NO_FEES)
    if titles.isdisjoint(text.splitlines()) or _numbering(text, page) != (index, total):
        raise AliorPdfParseError(page, "unexpected page after the statement")


def _statement_period(text: str, page: int) -> tuple[date, date]:
    match = _required(_PERIOD, text, page, "statement period")
    start, end = _date(match[1], page), _date(match[2], page)
    if start > end:
        raise AliorPdfParseError(page, "statement period ends before it starts")
    return start, end


def _date(value: str, page: int) -> date:
    if re.fullmatch(_DATE, value):
        try:
            return date.fromisoformat(value.replace(".", "-"))
        except ValueError:
            pass
    raise AliorPdfParseError(page, "invalid calendar date")


def _money(value: str) -> Decimal:
    return parse_amount(value.replace("−", "-"))


def _table_frame(
    page: Page, number: int, *, allow_missing: bool = False
) -> tuple[float, float] | None:
    try:
        lines = page.lines
    except Exception:
        raise AliorPdfParseError(
            number, "cannot extract the operations table"
        ) from None

    left = [
        line
        for line in lines
        if abs(line["x0"] - _LEFT) <= 1 and line["width"] == 0 and line["height"] > 0
    ]
    right = [
        line
        for line in lines
        if abs(line["x0"] - _RIGHT) <= 1 and line["width"] == 0 and line["height"] > 0
    ]
    if allow_missing and not left and not right:
        return None
    if (
        len(left) != 1
        or len(right) != 1
        or any(abs(left[0][edge] - right[0][edge]) > 1 for edge in ("top", "bottom"))
    ):
        raise AliorPdfParseError(number, "missing or invalid operations table frame")
    return left[0]["top"], left[0]["bottom"]


def _page_operations(
    page: Page, text: str, number: int, frame: tuple[float, float]
) -> list[AliorOperation]:
    if number == 1 and _OPERATIONS_HEADER not in text.splitlines():
        raise AliorPdfParseError(number, "missing Alior operations header")
    words = _extract_words(page, number)

    top, bottom = frame
    rules = sorted(
        {
            line["top"]
            for line in page.lines
            if line["height"] == 0
            and abs(line["x0"] - _LEFT) <= 1
            and abs(line["x1"] - _RIGHT) <= 1
            and top + 1 < line["top"] < bottom - 1
        }
    )
    rows: dict[int, list[dict]] = {}
    for word in words:
        if top <= word["top"] < bottom and _LEFT - 1 <= word["x0"] < _RIGHT:
            rows.setdefault(bisect_right(rules, word["top"]), []).append(word)
    # Each internal separator closes an operation row. The open band below
    # the last separator can be unused space in Alior's table frame.
    for index in range(len(rules)):
        if index not in rows:
            raise AliorPdfParseError(
                number, f"operation row {index + 1} has no extractable text"
            )
    return [_operation(rows[index], number) for index in sorted(rows)]


def _extract_words(page: Page, number: int) -> list[dict]:
    try:
        return page.extract_words()
    except Exception:
        raise AliorPdfParseError(
            number, "cannot extract the operations table"
        ) from None


def _validate_notices_columns(page: Page, number: int) -> None:
    words = [
        word
        for word in _extract_words(page, number)
        if _LEFT - 1 <= word["x0"] < _RIGHT
    ]
    dates, _, amounts, balances = map(_column_lines, _operation_columns(words))
    # A missing frame can split a booking date from its amounts in extracted
    # text. Detect the table's column signature independently of line alignment.
    if (
        any(re.fullmatch(_DATE, value) for value in dates)
        and any(re.fullmatch(_MONEY, value) for value in amounts)
        and any(re.fullmatch(_MONEY, value) for value in balances)
    ):
        raise AliorPdfParseError(number, "missing or invalid operations table frame")


def _operation_columns(words: list[dict]) -> list[list[dict]]:
    columns: list[list[dict]] = [[], [], [], []]
    for word in words:
        columns[bisect_right(_COLUMN_STARTS, word["x0"])].append(word)
    return columns


def _operation(words: list[dict], page: int) -> AliorOperation:
    columns = _operation_columns(words)
    dates, description, amounts, balances = map(_column_lines, columns)
    if not 1 <= len(dates) <= 2 or not description:
        raise AliorPdfParseError(page, "invalid operation dates or missing description")
    if any(
        len(values) != 1 or not re.fullmatch(_MONEY, values[0])
        for values in (amounts, balances)
    ):
        raise AliorPdfParseError(
            page, "missing or invalid operation amount or running balance"
        )
    booking_top, amount_top, balance_top = (
        min(word["top"] for word in columns[index]) for index in (0, 2, 3)
    )
    if (
        max(booking_top, amount_top, balance_top)
        - min(booking_top, amount_top, balance_top)
        > 3
    ):
        raise AliorPdfParseError(
            page, "booking date and amounts are on different lines"
        )

    details = " ".join(description[1:])
    account = re.match(rf"(?:PL *)?({_ACCOUNT})(?= |$)", details)
    return AliorOperation(
        booking_date=_date(dates[0], page),
        operation_date=_date(dates[1], page) if len(dates) == 2 else None,
        amount=_money(amounts[0]),
        description=" ".join(description),
        counterparty_account=account[1].replace(" ", "") if account else None,
        running_balance=_money(balances[0]),
        page=page,
    )


def _column_lines(words: list[dict]) -> list[str]:
    lines: list[list[dict]] = []
    for word in sorted(words, key=lambda word: word["top"]):
        if not lines or word["top"] - lines[-1][0]["top"] > 3:
            lines.append([])
        lines[-1].append(word)
    return [
        " ".join(word["text"] for word in sorted(line, key=lambda word: word["x0"]))
        for line in lines
    ]
