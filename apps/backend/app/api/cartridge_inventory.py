from datetime import date, datetime
from io import BytesIO

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session

from app.api.auth import get_current_user
from app.db.session import get_db
from app.models import (
    CartridgeInventoryTransaction,
    PrinterCartridgeHistory,
    PrinterInstalledCartridge,
)
from app.models.enums import CartridgeTransactionType, InstalledCartridgeStatus
from app.schemas.auth import CurrentUserRead
from app.schemas.inventory import (
    CartridgeInventoryImportApplyResponse,
    CartridgeInventoryImportPreviewResponse,
    CartridgeInventoryTransactionRead,
    CartridgeStockSummaryRead,
    CorrectionRequest,
    InstallCartridgeRequest,
    PrinterCartridgeHistoryRead,
    PrinterInstalledCartridgeRead,
    RefillReturnRequest,
    RemoveCartridgeRequest,
    StockInRequest,
)
from app.services.cartridge_inventory import (
    create_correction_transaction,
    create_refill_return_transaction,
    create_stock_in_transaction,
    get_stock_summary,
    install_cartridge,
    remove_cartridge,
)
from app.services.cartridge_inventory_excel import (
    MAX_IMPORT_FILE_SIZE,
    InventoryApplyValidationError,
    InventoryExcelError,
    InventorySnapshotConflict,
    apply_inventory_import,
    build_inventory_export,
    preview_inventory_import,
)

router = APIRouter(prefix="/api")


@router.post(
    "/cartridge-transactions/stock-in",
    response_model=CartridgeInventoryTransactionRead,
    tags=["cartridge-transactions"],
)
def post_stock_in(
    payload: StockInRequest,
    db: Session = Depends(get_db),
) -> CartridgeInventoryTransaction:
    return create_stock_in_transaction(db, payload)


@router.post(
    "/cartridge-transactions/correction",
    response_model=CartridgeInventoryTransactionRead,
    tags=["cartridge-transactions"],
)
def post_correction(
    payload: CorrectionRequest,
    db: Session = Depends(get_db),
) -> CartridgeInventoryTransaction:
    return create_correction_transaction(db, payload)


@router.post(
    "/cartridge-transactions/install",
    response_model=CartridgeInventoryTransactionRead,
    tags=["cartridge-transactions"],
)
def post_install(
    payload: InstallCartridgeRequest,
    db: Session = Depends(get_db),
) -> CartridgeInventoryTransaction:
    return install_cartridge(db, payload)


@router.post(
    "/cartridge-transactions/remove",
    response_model=PrinterInstalledCartridgeRead,
    tags=["cartridge-transactions"],
)
def post_remove(
    payload: RemoveCartridgeRequest,
    db: Session = Depends(get_db),
) -> PrinterInstalledCartridge:
    return remove_cartridge(db, payload)


@router.post(
    "/cartridge-transactions/refill-return",
    response_model=CartridgeInventoryTransactionRead,
    tags=["cartridge-transactions"],
)
def post_refill_return(
    payload: RefillReturnRequest,
    db: Session = Depends(get_db),
) -> CartridgeInventoryTransaction:
    return create_refill_return_transaction(db, payload)


@router.get(
    "/cartridge-transactions",
    response_model=list[CartridgeInventoryTransactionRead],
    tags=["cartridge-transactions"],
)
def get_cartridge_transactions(
    cartridge_model_id: int | None = None,
    printer_id: int | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    transaction_type: CartridgeTransactionType | None = None,
    offset: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db),
    before_created_at: datetime | None = None,
    before_id: int | None = None,
) -> list[CartridgeInventoryTransaction]:
    query = select(CartridgeInventoryTransaction)
    if cartridge_model_id is not None:
        query = query.where(CartridgeInventoryTransaction.cartridge_model_id == cartridge_model_id)
    if printer_id is not None:
        query = query.where(CartridgeInventoryTransaction.printer_id == printer_id)
    if date_from is not None:
        query = query.where(CartridgeInventoryTransaction.created_at >= date_from)
    if date_to is not None:
        query = query.where(CartridgeInventoryTransaction.created_at <= date_to)
    if transaction_type is not None:
        query = query.where(CartridgeInventoryTransaction.transaction_type == transaction_type)

    if before_created_at is not None or before_id is not None:
        if before_created_at is None or before_id is None or offset:
            raise HTTPException(
                status_code=422,
                detail="Use before_created_at and before_id together without offset",
            )
        query = query.where(
            tuple_(CartridgeInventoryTransaction.created_at, CartridgeInventoryTransaction.id)
            < (before_created_at, before_id)
        )
    else:
        query = query.offset(offset)

    query = query.order_by(
        CartridgeInventoryTransaction.created_at.desc(),
        CartridgeInventoryTransaction.id.desc(),
    ).limit(min(limit, 500))
    return list(db.scalars(query).all())


@router.get(
    "/cartridge-stock",
    response_model=list[CartridgeStockSummaryRead],
    tags=["cartridge-stock"],
)
def get_cartridge_stock(db: Session = Depends(get_db)) -> list[CartridgeStockSummaryRead]:
    return get_stock_summary(db)


@router.get(
    "/cartridge-inventory/export.xlsx",
    tags=["cartridge-inventory"],
)
def export_cartridge_inventory(
    db: Session = Depends(get_db),
) -> StreamingResponse:
    content = build_inventory_export(db)
    filename = f"printledger_inventory_{date.today().isoformat()}.xlsx"
    return StreamingResponse(
        BytesIO(content),
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post(
    "/cartridge-inventory/import/preview",
    response_model=CartridgeInventoryImportPreviewResponse,
    tags=["cartridge-inventory"],
)
async def preview_cartridge_inventory_import(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
) -> CartridgeInventoryImportPreviewResponse:
    filename = file.filename or ""
    if not filename.lower().endswith(".xlsx"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Разрешены только файлы .xlsx.",
        )

    content = await file.read(MAX_IMPORT_FILE_SIZE + 1)
    await file.close()
    if len(content) > MAX_IMPORT_FILE_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Размер XLSX-файла не должен превышать 5 MB.",
        )
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="XLSX-файл пуст.",
        )

    try:
        return preview_inventory_import(db, content)
    except InventoryExcelError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.post(
    "/cartridge-inventory/import/apply",
    response_model=CartridgeInventoryImportApplyResponse,
    tags=["cartridge-inventory"],
)
async def apply_cartridge_inventory_import(
    file: UploadFile = File(...),
    snapshot_hash: str = Form(...),
    current_user: CurrentUserRead = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CartridgeInventoryImportApplyResponse:
    filename = file.filename or ""
    if not filename.lower().endswith(".xlsx"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Разрешены только файлы .xlsx.",
        )

    content = await file.read(MAX_IMPORT_FILE_SIZE + 1)
    await file.close()
    if len(content) > MAX_IMPORT_FILE_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Размер XLSX-файла не должен превышать 5 MB.",
        )
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="XLSX-файл пуст.",
        )

    try:
        return apply_inventory_import(
            db,
            content,
            expected_snapshot_hash=snapshot_hash,
            filename=filename,
            created_by_user_id=current_user.id,
        )
    except InventoryApplyValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except InventorySnapshotConflict as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except InventoryExcelError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.get(
    "/printers/{printer_id}/installed-cartridges",
    response_model=list[PrinterInstalledCartridgeRead],
    tags=["printers"],
)
def get_printer_installed_cartridges(
    printer_id: int,
    db: Session = Depends(get_db),
) -> list[PrinterInstalledCartridge]:
    query = (
        select(PrinterInstalledCartridge)
        .where(
            PrinterInstalledCartridge.printer_id == printer_id,
            PrinterInstalledCartridge.status == InstalledCartridgeStatus.installed,
        )
        .order_by(PrinterInstalledCartridge.installed_at.desc())
    )
    return list(db.scalars(query).all())


@router.get(
    "/cartridge-models/{cartridge_model_id}/installed-cartridges",
    response_model=list[PrinterInstalledCartridgeRead],
    tags=["cartridge-models"],
)
def get_cartridge_model_installed_cartridges(
    cartridge_model_id: int,
    db: Session = Depends(get_db),
) -> list[PrinterInstalledCartridge]:
    query = (
        select(PrinterInstalledCartridge)
        .where(
            PrinterInstalledCartridge.cartridge_model_id == cartridge_model_id,
            PrinterInstalledCartridge.status == InstalledCartridgeStatus.installed,
        )
        .order_by(PrinterInstalledCartridge.installed_at.desc())
    )
    return list(db.scalars(query).all())


@router.get(
    "/cartridge-models/{cartridge_model_id}/history",
    response_model=list[CartridgeInventoryTransactionRead],
    tags=["cartridge-models"],
)
def get_cartridge_model_history(
    cartridge_model_id: int,
    db: Session = Depends(get_db),
) -> list[CartridgeInventoryTransaction]:
    query = (
        select(CartridgeInventoryTransaction)
        .where(CartridgeInventoryTransaction.cartridge_model_id == cartridge_model_id)
        .order_by(CartridgeInventoryTransaction.created_at.desc(), CartridgeInventoryTransaction.id.desc())
    )
    return list(db.scalars(query).all())


@router.get(
    "/printers/{printer_id}/cartridge-history",
    response_model=list[PrinterCartridgeHistoryRead],
    tags=["printers"],
)
def get_printer_cartridge_history(
    printer_id: int,
    db: Session = Depends(get_db),
) -> list[PrinterCartridgeHistory]:
    query = (
        select(PrinterCartridgeHistory)
        .where(PrinterCartridgeHistory.printer_id == printer_id)
        .order_by(PrinterCartridgeHistory.installed_at.desc())
    )
    return list(db.scalars(query).all())
