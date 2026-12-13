"""Authenticated review and repair of Alior statement operations."""

import asyncio
from contextlib import suppress
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from ff_iii_luciferin.api import FireflyAPIError, FireflyClient
from pydantic import BaseModel, Field
from redis.exceptions import LockError, RedisError
from starlette.concurrency import run_in_threadpool

from api.deps_services import get_firefly_client
from services.guards import require_active_user
from services.infrastructure.redis_previews import PreviewLimitReached, PreviewNotFound
from services.matching_cache.backend import MatchCacheUnavailable
from services.reconciliation.alior_corrections import (
    ALIOR_WRITE_LOCK,
    CORRECTIONS_TIMEOUT_SECONDS,
    CorrectionBatch,
    CorrectionResult,
    CorrectionsChanged,
    apply_corrections,
)
from services.reconciliation.alior_matching import MAX_MANUAL_PAIRS, AliorManualPair
from services.reconciliation.alior_pairing import ManualPairContext, ManualPairsChanged
from services.reconciliation.alior_pdf import (
    AliorOperation,
    AliorPdfParseError,
    AliorStatement,
    parse_pdf,
)
from services.reconciliation.alior_preview import AliorPreview, RedisAliorPreviewStore
from services.reconciliation.alior_review import (
    AliorReview,
    InvalidReviewAccount,
    MonthlyBalances,
    compare_alior_statement,
    read_monthly_balances,
)
from services.reconciliation.alior_transfers import (
    OwnTransferChanged,
    OwnTransferUnverified,
    apply_own_transfer,
    transfer_candidate_revision,
)
from services.snapshot.redis_store import SnapshotStoreUnavailable
from settings import settings

MAX_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_PDF_PAGES = 100


def no_cache(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/api/reconciliation/alior",
    tags=["alior-review"],
    dependencies=[Depends(require_active_user), Depends(no_cache)],
)

User = Annotated[UUID, Depends(require_active_user)]


def get_preview_store(request: Request) -> RedisAliorPreviewStore:
    store = getattr(request.app.state, "alior_preview_store", None)
    if store is None:
        raise HTTPException(503, "Statement review requires Redis preview storage.")
    return store


Store = Annotated[RedisAliorPreviewStore, Depends(get_preview_store)]


class StatementPreview(BaseModel):
    id: UUID
    expires_at: datetime
    account: str
    currency: str
    date_from: date
    date_to: date
    opening_balance: Decimal
    closing_balance: Decimal
    operations: tuple[AliorOperation, ...]


class ClearStatementPreviewsResult(BaseModel):
    removed: int


class OwnTransferAction(BaseModel):
    account_id: int = Field(gt=0)
    operation_key: str = Field(pattern=r"^[a-f0-9]{64}$")
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    keep_id: int = Field(gt=0)
    duplicate_id: int | None = Field(default=None, gt=0)


class OwnTransferResult(BaseModel):
    kept_id: int
    marked_id: int | None = None


def preview_response(entry: AliorPreview) -> StatementPreview:
    statement = entry.statement
    return StatementPreview(
        id=entry.id,
        expires_at=entry.expires_at,
        account=statement.account,
        currency=statement.currency,
        date_from=statement.date_from,
        date_to=statement.date_to,
        opening_balance=statement.opening_balance,
        closing_balance=statement.closing_balance,
        operations=statement.operations,
    )


async def parse_upload(file: UploadFile) -> AliorStatement:
    try:
        if not file.filename or not file.filename.lower().endswith(".pdf"):
            raise HTTPException(400, "Choose an Alior statement PDF.")
        content = await file.read(MAX_UPLOAD_BYTES + 1)
        if len(content) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "PDF exceeds the 2 MiB upload limit.")
        if not content.startswith(b"%PDF-"):
            raise HTTPException(400, "The uploaded file is not a PDF.")
        try:
            statement = await run_in_threadpool(
                parse_pdf, content, max_pages=MAX_PDF_PAGES
            )
        except AliorPdfParseError as exc:
            raise HTTPException(422, str(exc)) from exc
        if statement.date_from == date.min:
            raise HTTPException(
                422, "The statement must start after the earliest supported date."
            )
        return statement
    finally:
        await file.close()


async def owned_preview(
    store: RedisAliorPreviewStore, preview_id: UUID, user: UUID
) -> AliorPreview:
    try:
        return await store.get(preview_id, user)
    except PreviewNotFound:
        raise HTTPException(
            404, "Preview expired or unavailable. Upload the PDF again."
        ) from None


def review_client() -> FireflyClient:
    if not settings.FIREFLY_URL or not settings.FIREFLY_TOKEN:
        raise HTTPException(503, "Firefly is not configured.")
    return get_firefly_client()


@router.post("/previews", status_code=201)
async def upload_statement(
    user: User, store: Store, file: UploadFile = File(...)
) -> StatementPreview:
    statement = await parse_upload(file)
    try:
        entry = await store.create(user, statement)
    except PreviewLimitReached:
        raise HTTPException(
            429, "Too many active statement previews. Retry after a preview expires."
        ) from None
    return preview_response(entry)


@router.delete("/previews")
async def clear_statement_previews(
    user: User, store: Store
) -> ClearStatementPreviewsResult:
    return ClearStatementPreviewsResult(removed=await store.remove_owned(user))


@router.get("/previews/{preview_id}")
async def get_statement(preview_id: UUID, user: User, store: Store) -> StatementPreview:
    return preview_response(await owned_preview(store, preview_id, user))


@router.get("/previews/{preview_id}/daily-balances")
async def get_daily_balances(
    preview_id: UUID,
    user: User,
    store: Store,
    account_id: Annotated[int, Query(gt=0)],
    month: date,
) -> MonthlyBalances:
    statement = (await owned_preview(store, preview_id, user)).statement
    if not (
        statement.date_from.replace(day=1)
        <= month.replace(day=1)
        <= statement.date_to.replace(day=1)
    ):
        raise HTTPException(422, "Choose a month within the statement period.")
    try:
        return await read_monthly_balances(
            review_client(), statement, account_id=account_id, month=month
        )
    except TimeoutError:
        raise HTTPException(504, "Timed out checking the Firefly account.") from None
    except InvalidReviewAccount as exc:
        raise HTTPException(422, str(exc)) from exc
    except FireflyAPIError:
        raise HTTPException(502, "Could not read Firefly accounts.") from None


@router.get("/previews/{preview_id}/comparison")
async def get_comparison(
    preview_id: UUID,
    user: User,
    store: Store,
    account_id: Annotated[int | None, Query(gt=0)] = None,
) -> AliorReview:
    return await _comparison(preview_id, user, store, account_id)


class ManualComparisonRequest(BaseModel):
    account_id: int = Field(gt=0)
    manual_pairs: list[AliorManualPair] = Field(max_length=MAX_MANUAL_PAIRS)


@router.post("/previews/{preview_id}/comparison")
async def compare_manual_pairs(
    preview_id: UUID,
    body: ManualComparisonRequest,
    user: User,
    store: Store,
) -> AliorReview:
    return await _comparison(
        preview_id, user, store, body.account_id, body.manual_pairs
    )


async def _comparison(
    preview_id: UUID,
    user: User,
    store: Store,
    account_id: int | None,
    manual_pairs: list[AliorManualPair] | None = None,
) -> AliorReview:
    entry = await owned_preview(store, preview_id, user)
    client = review_client()
    try:
        review = await compare_alior_statement(
            client,
            entry.statement,
            account_id=account_id,
            preview_id=preview_id,
            manual_pairs=manual_pairs,
        )
        return review.model_copy(update={"firefly_url": settings.FIREFLY_URL})
    except InvalidReviewAccount as exc:
        raise HTTPException(422, str(exc)) from exc
    except ManualPairsChanged as exc:
        raise HTTPException(409, str(exc)) from exc
    except FireflyAPIError:
        raise HTTPException(
            502, "Could not read Firefly accounts or transactions."
        ) from None


@router.post("/previews/{preview_id}/own-transfers")
async def repair_own_transfer(
    preview_id: UUID,
    body: OwnTransferAction,
    user: User,
    store: Store,
    request: Request,
) -> OwnTransferResult:
    entry = await owned_preview(store, preview_id, user)
    client = review_client()
    try:
        # A transfer may be visible on either bank's preview. Serialize these
        # repairs across statement previews for the configured Firefly server.
        async with store.redis.lock(ALIOR_WRITE_LOCK, timeout=60, blocking=False):
            async with asyncio.timeout(45):
                review = await compare_alior_statement(
                    client, entry.statement, account_id=body.account_id
                )
                plan = (
                    next(
                        (
                            row.own_transfer
                            for row in review.comparison.rows
                            if row.own_transfer
                            and row.own_transfer.operation_key == body.operation_key
                        ),
                        None,
                    )
                    if review.comparison
                    else None
                )
                if plan is None or plan.manual_reason or plan.revision != body.revision:
                    raise OwnTransferChanged(
                        "The transfer proposal changed. Refresh the comparison."
                    )

                selected = {candidate.id: candidate for candidate in plan.candidates}
                ids = [body.keep_id]
                if body.duplicate_id is not None:
                    if len(selected) != 2 or body.duplicate_id == body.keep_id:
                        raise OwnTransferChanged(
                            "Select the other entry in the verified pair."
                        )
                    ids.append(body.duplicate_id)
                if any(transaction_id not in selected for transaction_id in ids):
                    raise OwnTransferChanged(
                        "The selected entry is outside this transfer proposal."
                    )
                current = await asyncio.gather(
                    *(client.get_transaction(transaction_id) for transaction_id in ids)
                )
                if any(
                    tx.id != transaction_id
                    or transfer_candidate_revision(tx)
                    != selected[transaction_id].revision
                    for transaction_id, tx in zip(ids, current, strict=True)
                ):
                    raise OwnTransferChanged(
                        "A Firefly entry changed. Refresh the comparison."
                    )
                try:
                    await apply_own_transfer(
                        client,
                        plan,
                        current[0],
                        duplicate=current[1] if len(current) == 2 else None,
                    )
                finally:
                    if (
                        snapshot := getattr(request.app.state, "snapshot_store", None)
                    ) is not None:
                        await snapshot.invalidate()
                    if (
                        matching := getattr(request.app.state, "matching_backend", None)
                    ) is not None:
                        await matching.invalidate_all()
    except InvalidReviewAccount as exc:
        raise HTTPException(422, str(exc)) from exc
    except (LockError, OwnTransferChanged) as exc:
        detail = (
            "Another transfer repair is in progress. Refresh the comparison before trying again."
            if isinstance(exc, LockError)
            else str(exc)
        )
        raise HTTPException(409, detail) from exc
    except OwnTransferUnverified as exc:
        raise HTTPException(502, str(exc)) from exc
    except FireflyAPIError as exc:
        raise HTTPException(
            502, "Could not verify the Firefly entries. Refresh the comparison."
        ) from exc
    except TimeoutError as exc:
        raise HTTPException(
            504,
            "The Firefly result is unknown. Refresh the comparison before trying again.",
        ) from exc
    except RedisError as exc:
        raise HTTPException(503, "Transfer repair is temporarily unavailable.") from exc
    return OwnTransferResult(kept_id=body.keep_id, marked_id=body.duplicate_id)


@router.post("/previews/{preview_id}/corrections")
async def apply_statement_corrections(
    preview_id: UUID,
    body: CorrectionBatch,
    user: User,
    store: Store,
    request: Request,
    x_progress_id: Annotated[UUID | None, Header()] = None,
) -> CorrectionResult:
    entry = await owned_preview(store, preview_id, user)
    client = review_client()

    async def progress(result: CorrectionResult) -> None:
        if x_progress_id is not None:
            with suppress(RedisError, TimeoutError):
                async with asyncio.timeout(0.1):
                    await store.redis.set(
                        f"alior-corrections:{user}:{preview_id}:{x_progress_id}",
                        result.model_dump_json(),
                        ex=300,
                    )

    try:
        # Include preview validation, progress checkpoints and cache invalidation.
        async with store.redis.lock(
            ALIOR_WRITE_LOCK, timeout=CORRECTIONS_TIMEOUT_SECONDS + 45, blocking=False
        ):
            async with asyncio.timeout(20):
                review = await compare_alior_statement(
                    client,
                    entry.statement,
                    account_id=body.account_id,
                    preview_id=preview_id,
                    manual_pairs=body.manual_pairs,
                    require_current_pairs=True,
                )
            result = await apply_corrections(
                client,
                store.redis,
                review.comparison.rows if review.comparison else [],
                body.selections,
                progress=progress if x_progress_id is not None else None,
                pairing_context=ManualPairContext(preview_id, body.account_id),
            )
            if snapshot := getattr(request.app.state, "snapshot_store", None):
                with suppress(RedisError, SnapshotStoreUnavailable, TimeoutError):
                    async with asyncio.timeout(2):
                        await snapshot.invalidate()
            if matching := getattr(request.app.state, "matching_backend", None):
                with suppress(RedisError, MatchCacheUnavailable, TimeoutError):
                    async with asyncio.timeout(2):
                        await matching.invalidate_all()
            return result
    except InvalidReviewAccount as exc:
        raise HTTPException(422, str(exc)) from exc
    except (CorrectionsChanged, ManualPairsChanged) as exc:
        raise HTTPException(409, str(exc)) from exc
    except LockError as exc:
        raise HTTPException(409, "Another statement update is in progress.") from exc
    except FireflyAPIError as exc:
        raise HTTPException(502, "Could not verify the current Firefly data.") from exc
    except TimeoutError as exc:
        raise HTTPException(504, "Timed out checking the Firefly data.") from exc
    except RedisError as exc:
        raise HTTPException(
            503, "Statement updates are temporarily unavailable."
        ) from exc


@router.get("/previews/{preview_id}/corrections/progress/{progress_id}")
async def correction_progress(
    preview_id: UUID, progress_id: UUID, user: User, store: Store
) -> CorrectionResult:
    await owned_preview(store, preview_id, user)
    try:
        payload = await store.redis.get(
            f"alior-corrections:{user}:{preview_id}:{progress_id}"
        )
    except RedisError as exc:
        raise HTTPException(
            503, "Correction progress is temporarily unavailable."
        ) from exc
    return (
        CorrectionResult.model_validate_json(payload)
        if payload
        else CorrectionResult(outcomes=[])
    )
