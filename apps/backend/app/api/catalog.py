import re
from collections.abc import Callable
from typing import Any, TypeVar

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.auth import require_admin
from app.db.session import get_db
from app.models import (
    Branch,
    CartridgeInventoryTransaction,
    CartridgeModel,
    Location,
    Organization,
    Printer,
    PrinterCartridgeHistory,
    PrinterInstalledCartridge,
    PrinterLocationHistory,
    PrinterModel,
    PrinterModelCompatibleCartridge,
)
from app.models.enums import PrinterStatus
from app.schemas.catalog import (
    BranchCreate,
    BranchRead,
    BranchUpdate,
    CartridgeModelCreate,
    CartridgeModelRead,
    CartridgeModelUpdate,
    CompatiblePrinterModelCreate,
    LocationCreate,
    LocationRead,
    LocationUpdate,
    OrganizationCreate,
    OrganizationRead,
    OrganizationUpdate,
    PrinterCreate,
    PrinterModelCreate,
    PrinterModelRead,
    PrinterModelUpdate,
    PrinterRead,
    PrinterUpdate,
)
from app.services.cartridge_catalog import acquire_cartridge_catalog_mutation_lock

router = APIRouter(prefix="/api")

ModelT = TypeVar("ModelT")
CreateSchemaT = TypeVar("CreateSchemaT", bound=BaseModel)
UpdateSchemaT = TypeVar("UpdateSchemaT", bound=BaseModel)


def _get_or_404(db: Session, model: type[ModelT], item_id: int) -> ModelT:
    item = db.get(model, item_id)
    if item is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")
    return item


def _commit_or_409(db: Session, item: ModelT) -> ModelT:
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Database constraint violation",
        ) from exc
    db.refresh(item)
    return item


def _delete_or_409(db: Session, item: ModelT) -> dict[str, Any]:
    item_data = {column.name: getattr(item, column.name) for column in item.__table__.columns}
    db.delete(item)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Database constraint violation",
        ) from exc
    return item_data


def normalize_text(value: object) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value).strip()).lower()


def clean_text(value: object) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value).strip())


def _raise_duplicate(detail: str) -> None:
    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def _has_duplicate(
    db: Session,
    model: type[ModelT],
    predicate: Callable[[ModelT], bool],
    exclude_id: int | None = None,
) -> bool:
    items = db.scalars(select(model)).all()
    return any(
        getattr(item, "id", None) != exclude_id and predicate(item)
        for item in items
    )


def _ensure_unique(
    db: Session,
    model: type[ModelT],
    predicate: Callable[[ModelT], bool],
    detail: str,
    exclude_id: int | None = None,
) -> None:
    if _has_duplicate(db, model, predicate, exclude_id):
        _raise_duplicate(detail)


def _merged_value(item: ModelT, updates: dict[str, Any], field: str) -> Any:
    if field in updates:
        return updates[field]
    return getattr(item, field)


def _relation_exists(db: Session, model: type[ModelT], field: Any, value: int) -> bool:
    return db.scalar(select(model.id).where(field == value).limit(1)) is not None


def _ensure_printer_model_can_be_deleted(db: Session, printer_model_id: int) -> None:
    if _relation_exists(db, Printer, Printer.printer_model_id, printer_model_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Нельзя удалить модель принтера: она используется в принтерах. Модель используется. Ее нельзя удалить, но можно деактивировать.",
        )
    if _relation_exists(
        db,
        PrinterModelCompatibleCartridge,
        PrinterModelCompatibleCartridge.printer_model_id,
        printer_model_id,
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Нельзя удалить модель принтера: она используется в совместимостях. Модель используется. Ее нельзя удалить, но можно деактивировать.",
        )


def _ensure_cartridge_model_can_be_deleted(db: Session, cartridge_model_id: int) -> None:
    relation_checks = (
        (CartridgeInventoryTransaction, CartridgeInventoryTransaction.cartridge_model_id),
        (PrinterInstalledCartridge, PrinterInstalledCartridge.cartridge_model_id),
        (PrinterCartridgeHistory, PrinterCartridgeHistory.cartridge_model_id),
        (PrinterModelCompatibleCartridge, PrinterModelCompatibleCartridge.cartridge_model_id),
    )
    if any(_relation_exists(db, model, field, cartridge_model_id) for model, field in relation_checks):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Нельзя удалить модель картриджа: она используется в истории или остатках. Модель используется. Ее нельзя удалить, но можно деактивировать.",
        )


def _get_compatibility_or_404(
    db: Session,
    cartridge_model_id: int,
    printer_model_id: int,
) -> PrinterModelCompatibleCartridge:
    compatibility = db.scalar(
        select(PrinterModelCompatibleCartridge).where(
            PrinterModelCompatibleCartridge.cartridge_model_id == cartridge_model_id,
            PrinterModelCompatibleCartridge.printer_model_id == printer_model_id,
        )
    )
    if compatibility is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Связь совместимости не найдена.",
        )
    return compatibility


def _ensure_organization_can_be_deleted(db: Session, organization_id: int) -> None:
    if _relation_exists(db, Branch, Branch.organization_id, organization_id) or _relation_exists(
        db, Location, Location.organization_id, organization_id
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Нельзя удалить организацию: она используется. Запись используется. Ее нельзя удалить, но можно деактивировать.",
        )


def _ensure_branch_can_be_deleted(db: Session, branch_id: int) -> None:
    if _relation_exists(db, Location, Location.branch_id, branch_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Нельзя удалить филиал: он используется. Запись используется. Ее нельзя удалить, но можно деактивировать.",
        )


def _ensure_location_can_be_deleted(db: Session, location_id: int) -> None:
    is_used = any(
        (
            _relation_exists(db, Printer, Printer.current_location_id, location_id),
            _relation_exists(db, PrinterLocationHistory, PrinterLocationHistory.from_location_id, location_id),
            _relation_exists(db, PrinterLocationHistory, PrinterLocationHistory.to_location_id, location_id),
            _relation_exists(db, CartridgeInventoryTransaction, CartridgeInventoryTransaction.location_id, location_id),
        )
    )
    if is_used:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Нельзя удалить локацию: она используется. Запись используется. Ее нельзя удалить, но можно деактивировать.",
        )


def _validate_organization_unique(
    db: Session,
    name: str,
    short_name: str | None,
    exclude_id: int | None = None,
) -> None:
    normalized_name = normalize_text(name)
    normalized_short_name = normalize_text(short_name)
    _ensure_unique(
        db,
        Organization,
        lambda item: normalize_text(item.name) == normalized_name,
        "Организация уже существует.",
        exclude_id,
    )
    if normalized_short_name:
        _ensure_unique(
            db,
            Organization,
            lambda item: normalize_text(item.short_name) == normalized_short_name,
            "Организация с таким коротким именем уже существует.",
            exclude_id,
        )


def _validate_branch_unique(
    db: Session,
    organization_id: int,
    name: str,
    exclude_id: int | None = None,
) -> None:
    normalized_name = normalize_text(name)
    _ensure_unique(
        db,
        Branch,
        lambda item: item.organization_id == organization_id
        and normalize_text(item.name) == normalized_name,
        "Филиал с таким названием уже существует в выбранной организации.",
        exclude_id,
    )


def _validate_location_unique(
    db: Session,
    organization_id: int,
    branch_id: int | None,
    display_name: str,
    department: str | None,
    room: str | None,
    exclude_id: int | None = None,
) -> None:
    normalized_display_name = normalize_text(display_name)
    normalized_department = normalize_text(department)
    normalized_room = normalize_text(room)
    if normalized_display_name:
        _ensure_unique(
            db,
            Location,
            lambda item: item.organization_id == organization_id
            and item.branch_id == branch_id
            and normalize_text(item.display_name) == normalized_display_name,
            "Такая локация уже существует.",
            exclude_id,
        )
    _ensure_unique(
        db,
        Location,
        lambda item: item.organization_id == organization_id
        and item.branch_id == branch_id
        and normalize_text(item.department) == normalized_department
        and normalize_text(item.room) == normalized_room,
        "Такая локация уже существует.",
        exclude_id,
    )


def _format_location_display_name(department: str | None, room: str) -> str:
    room_label = f"каб. {room}"
    return f"{department}, {room_label}" if department else room_label


def _prepare_location_payload(data: dict[str, Any]) -> dict[str, Any]:
    department = clean_text(data.get("department")) or None
    room = clean_text(data.get("room"))
    if not room:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Кабинет обязателен.")

    display_name = clean_text(data.get("display_name"))
    if not display_name:
        display_name = _format_location_display_name(department, room)

    return {
        **data,
        "department": department,
        "room": room,
        "display_name": display_name,
    }


def _validate_printer_model_unique(
    db: Session,
    _vendor: str | None,
    name: str,
    exclude_id: int | None = None,
) -> None:
    normalized_name = normalize_text(name)
    _ensure_unique(
        db,
        PrinterModel,
        lambda item: normalize_text(item.name) == normalized_name,
        "Модель принтера уже существует.",
        exclude_id,
    )


def _validate_cartridge_model_unique(
    db: Session,
    _vendor: str | None,
    model_name: str,
    purchase_sku: str | None,
    exclude_id: int | None = None,
) -> None:
    normalized_model_name = normalize_text(model_name)
    normalized_purchase_sku = normalize_text(purchase_sku)
    _ensure_unique(
        db,
        CartridgeModel,
        lambda item: normalize_text(item.model_name) == normalized_model_name,
        "Модель картриджа уже существует.",
        exclude_id,
    )
    if normalized_purchase_sku:
        _ensure_unique(
            db,
            CartridgeModel,
            lambda item: normalize_text(item.purchase_sku) == normalized_purchase_sku,
            "Картридж с таким артикулом уже существует.",
            exclude_id,
        )


def _validate_printer_unique(
    db: Session,
    inventory_number: str | None,
    serial_number: str | None,
    mac_address: str | None,
    ip_address: str | None,
    exclude_id: int | None = None,
) -> None:
    normalized_inventory_number = normalize_text(inventory_number)
    normalized_serial_number = normalize_text(serial_number)
    normalized_mac_address = normalize_text(mac_address)
    normalized_ip_address = normalize_text(ip_address)

    if normalized_inventory_number:
        _ensure_unique(
            db,
            Printer,
            lambda item: normalize_text(item.inventory_number) == normalized_inventory_number,
            "Принтер с таким инвентарным номером уже существует.",
            exclude_id,
        )
    if normalized_serial_number:
        _ensure_unique(
            db,
            Printer,
            lambda item: not item.is_archived
            and normalize_text(item.serial_number) == normalized_serial_number,
            "Принтер с таким серийным номером уже существует.",
            exclude_id,
        )
    if normalized_mac_address:
        _ensure_unique(
            db,
            Printer,
            lambda item: not item.is_archived
            and normalize_text(item.mac_address) == normalized_mac_address,
            "Принтер с таким MAC-адресом уже существует.",
            exclude_id,
        )
    if normalized_ip_address:
        _ensure_unique(
            db,
            Printer,
            lambda item: not item.is_archived
            and normalize_text(item.ip_address) == normalized_ip_address,
            "Принтер с таким IP-адресом уже существует.",
            exclude_id,
        )


def list_items(
    db: Session,
    model: type[ModelT],
    offset: int = 0,
    limit: int = 100,
    after_id: int | None = None,
) -> list[ModelT]:
    query = select(model).order_by(model.id).limit(min(limit, 500))
    if after_id is not None:
        if offset:
            raise HTTPException(status_code=422, detail="Use either after_id or offset")
        query = query.where(model.id > after_id)
    else:
        query = query.offset(offset)
    return list(db.scalars(query).all())


def create_item(db: Session, model: type[ModelT], payload: CreateSchemaT) -> ModelT:
    item = model(**payload.model_dump())
    db.add(item)
    return _commit_or_409(db, item)


def update_item(db: Session, item: ModelT, payload: UpdateSchemaT) -> ModelT:
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(item, field, value)
    return _commit_or_409(db, item)


@router.get("/organizations", response_model=list[OrganizationRead], tags=["organizations"])
def get_organizations(
    offset: int = 0, limit: int = 100, db: Session = Depends(get_db), after_id: int | None = None
) -> list[Organization]:
    return list_items(db, Organization, offset, limit, after_id)


@router.get("/organizations/{item_id}", response_model=OrganizationRead, tags=["organizations"])
def get_organization(item_id: int, db: Session = Depends(get_db)) -> Organization:
    return _get_or_404(db, Organization, item_id)


@router.post(
    "/organizations",
    response_model=OrganizationRead,
    status_code=status.HTTP_201_CREATED,
    tags=["organizations"],
)
def post_organization(payload: OrganizationCreate, db: Session = Depends(get_db)) -> Organization:
    _validate_organization_unique(db, payload.name, payload.short_name)
    return create_item(db, Organization, payload)


@router.patch("/organizations/{item_id}", response_model=OrganizationRead, tags=["organizations"])
def patch_organization(
    item_id: int, payload: OrganizationUpdate, db: Session = Depends(get_db)
) -> Organization:
    item = _get_or_404(db, Organization, item_id)
    updates = payload.model_dump(exclude_unset=True)
    _validate_organization_unique(
        db,
        _merged_value(item, updates, "name"),
        _merged_value(item, updates, "short_name"),
        item.id,
    )
    return update_item(db, item, payload)


@router.delete("/organizations/{item_id}", response_model=OrganizationRead, tags=["organizations"])
def delete_organization(item_id: int, db: Session = Depends(get_db)) -> dict[str, Any]:
    item = _get_or_404(db, Organization, item_id)
    _ensure_organization_can_be_deleted(db, item.id)
    return _delete_or_409(db, item)


@router.get("/branches", response_model=list[BranchRead], tags=["branches"])
def get_branches(
    offset: int = 0, limit: int = 100, db: Session = Depends(get_db), after_id: int | None = None
) -> list[Branch]:
    return list_items(db, Branch, offset, limit, after_id)


@router.get("/branches/{item_id}", response_model=BranchRead, tags=["branches"])
def get_branch(item_id: int, db: Session = Depends(get_db)) -> Branch:
    return _get_or_404(db, Branch, item_id)


@router.post(
    "/branches",
    response_model=BranchRead,
    status_code=status.HTTP_201_CREATED,
    tags=["branches"],
)
def post_branch(payload: BranchCreate, db: Session = Depends(get_db)) -> Branch:
    _validate_branch_unique(db, payload.organization_id, payload.name)
    return create_item(db, Branch, payload)


@router.patch("/branches/{item_id}", response_model=BranchRead, tags=["branches"])
def patch_branch(item_id: int, payload: BranchUpdate, db: Session = Depends(get_db)) -> Branch:
    item = _get_or_404(db, Branch, item_id)
    updates = payload.model_dump(exclude_unset=True)
    _validate_branch_unique(
        db,
        _merged_value(item, updates, "organization_id"),
        _merged_value(item, updates, "name"),
        item.id,
    )
    return update_item(db, item, payload)


@router.delete("/branches/{item_id}", response_model=BranchRead, tags=["branches"])
def delete_branch(item_id: int, db: Session = Depends(get_db)) -> dict[str, Any]:
    item = _get_or_404(db, Branch, item_id)
    _ensure_branch_can_be_deleted(db, item.id)
    return _delete_or_409(db, item)


@router.get("/locations", response_model=list[LocationRead], tags=["locations"])
def get_locations(
    offset: int = 0, limit: int = 100, db: Session = Depends(get_db), after_id: int | None = None
) -> list[Location]:
    return list_items(db, Location, offset, limit, after_id)


@router.get("/locations/{item_id}", response_model=LocationRead, tags=["locations"])
def get_location(item_id: int, db: Session = Depends(get_db)) -> Location:
    return _get_or_404(db, Location, item_id)


@router.post(
    "/locations",
    response_model=LocationRead,
    status_code=status.HTTP_201_CREATED,
    tags=["locations"],
)
def post_location(payload: LocationCreate, db: Session = Depends(get_db)) -> Location:
    location_data = _prepare_location_payload(payload.model_dump())
    _validate_location_unique(
        db,
        location_data["organization_id"],
        location_data["branch_id"],
        location_data["display_name"],
        location_data["department"],
        location_data["room"],
    )
    item = Location(**location_data)
    db.add(item)
    return _commit_or_409(db, item)


@router.patch("/locations/{item_id}", response_model=LocationRead, tags=["locations"])
def patch_location(
    item_id: int, payload: LocationUpdate, db: Session = Depends(get_db)
) -> Location:
    item = _get_or_404(db, Location, item_id)
    updates = payload.model_dump(exclude_unset=True)
    if "room" in updates and not clean_text(updates["room"]):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Кабинет обязателен.")
    should_prepare_location = any(
        field in updates
        for field in ("organization_id", "branch_id", "department", "room", "display_name")
    )
    location_data = {
        "organization_id": _merged_value(item, updates, "organization_id"),
        "branch_id": _merged_value(item, updates, "branch_id"),
        "department": _merged_value(item, updates, "department"),
        "room": _merged_value(item, updates, "room"),
        "display_name": _merged_value(item, updates, "display_name"),
    }
    if should_prepare_location:
        location_data = _prepare_location_payload(location_data)
        updates.update(location_data)
    if should_prepare_location:
        _validate_location_unique(
            db,
            location_data["organization_id"],
            location_data["branch_id"],
            location_data["display_name"],
            location_data["department"],
            location_data["room"],
            item.id,
        )
    for field, value in updates.items():
        setattr(item, field, value)
    return _commit_or_409(db, item)


@router.delete("/locations/{item_id}", response_model=LocationRead, tags=["locations"])
def delete_location(item_id: int, db: Session = Depends(get_db)) -> dict[str, Any]:
    item = _get_or_404(db, Location, item_id)
    _ensure_location_can_be_deleted(db, item.id)
    return _delete_or_409(db, item)


@router.get("/printer-models", response_model=list[PrinterModelRead], tags=["printer-models"])
def get_printer_models(
    offset: int = 0, limit: int = 100, db: Session = Depends(get_db), after_id: int | None = None
) -> list[PrinterModel]:
    return list_items(db, PrinterModel, offset, limit, after_id)


@router.get("/printer-models/{item_id}", response_model=PrinterModelRead, tags=["printer-models"])
def get_printer_model(item_id: int, db: Session = Depends(get_db)) -> PrinterModel:
    return _get_or_404(db, PrinterModel, item_id)


@router.get(
    "/printer-models/{item_id}/compatible-cartridge-models",
    response_model=list[CartridgeModelRead],
    tags=["printer-models"],
)
def get_printer_model_compatible_cartridge_models(
    item_id: int,
    db: Session = Depends(get_db),
) -> list[CartridgeModel]:
    _get_or_404(db, PrinterModel, item_id)
    return list(
        db.scalars(
            select(CartridgeModel)
            .join(
                PrinterModelCompatibleCartridge,
                PrinterModelCompatibleCartridge.cartridge_model_id == CartridgeModel.id,
            )
            .where(
                PrinterModelCompatibleCartridge.printer_model_id == item_id,
                CartridgeModel.is_active.is_(True),
            )
            .order_by(CartridgeModel.model_name)
        )
    )


@router.post(
    "/printer-models",
    response_model=PrinterModelRead,
    status_code=status.HTTP_201_CREATED,
    tags=["printer-models"],
)
def post_printer_model(
    payload: PrinterModelCreate, db: Session = Depends(get_db)
) -> PrinterModel:
    _validate_printer_model_unique(db, payload.vendor, payload.name)
    return create_item(db, PrinterModel, payload)


@router.patch("/printer-models/{item_id}", response_model=PrinterModelRead, tags=["printer-models"])
def patch_printer_model(
    item_id: int, payload: PrinterModelUpdate, db: Session = Depends(get_db)
) -> PrinterModel:
    item = _get_or_404(db, PrinterModel, item_id)
    updates = payload.model_dump(exclude_unset=True)
    _validate_printer_model_unique(
        db,
        _merged_value(item, updates, "vendor"),
        _merged_value(item, updates, "name"),
        item.id,
    )
    return update_item(db, item, payload)


@router.delete("/printer-models/{item_id}", response_model=PrinterModelRead, tags=["printer-models"])
def delete_printer_model(item_id: int, db: Session = Depends(get_db)) -> dict[str, Any]:
    item = _get_or_404(db, PrinterModel, item_id)
    _ensure_printer_model_can_be_deleted(db, item.id)
    return _delete_or_409(db, item)


@router.get("/cartridge-models", response_model=list[CartridgeModelRead], tags=["cartridge-models"])
def get_cartridge_models(
    offset: int = 0, limit: int = 100, db: Session = Depends(get_db), after_id: int | None = None
) -> list[CartridgeModel]:
    return list_items(db, CartridgeModel, offset, limit, after_id)


@router.get(
    "/cartridge-models/{item_id}",
    response_model=CartridgeModelRead,
    tags=["cartridge-models"],
)
def get_cartridge_model(item_id: int, db: Session = Depends(get_db)) -> CartridgeModel:
    return _get_or_404(db, CartridgeModel, item_id)


@router.get(
    "/cartridge-models/{item_id}/compatible-printer-models",
    response_model=list[PrinterModelRead],
    tags=["cartridge-models"],
)
def get_cartridge_model_compatible_printer_models(
    item_id: int,
    db: Session = Depends(get_db),
) -> list[PrinterModel]:
    _get_or_404(db, CartridgeModel, item_id)
    return list(
        db.scalars(
            select(PrinterModel)
            .join(
                PrinterModelCompatibleCartridge,
                PrinterModelCompatibleCartridge.printer_model_id == PrinterModel.id,
            )
            .where(
                PrinterModelCompatibleCartridge.cartridge_model_id == item_id,
                PrinterModel.is_active.is_(True),
            )
            .order_by(PrinterModel.name)
        )
    )


@router.post(
    "/cartridge-models/{item_id}/compatible-printer-models",
    response_model=PrinterModelRead,
    status_code=status.HTTP_201_CREATED,
    tags=["cartridge-models"],
)
def post_cartridge_model_compatible_printer_model(
    item_id: int,
    payload: CompatiblePrinterModelCreate,
    db: Session = Depends(get_db),
    _: Any = Depends(require_admin),
) -> PrinterModel:
    _get_or_404(db, CartridgeModel, item_id)
    printer_model = _get_or_404(db, PrinterModel, payload.printer_model_id)
    existing = db.scalar(
        select(PrinterModelCompatibleCartridge).where(
            PrinterModelCompatibleCartridge.cartridge_model_id == item_id,
            PrinterModelCompatibleCartridge.printer_model_id == payload.printer_model_id,
        )
    )
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Совместимость уже существует.",
        )
    compatibility = PrinterModelCompatibleCartridge(
        cartridge_model_id=item_id,
        printer_model_id=payload.printer_model_id,
    )
    db.add(compatibility)
    _commit_or_409(db, compatibility)
    return printer_model


@router.delete(
    "/cartridge-models/{item_id}/compatible-printer-models/{printer_model_id}",
    tags=["cartridge-models"],
)
def delete_cartridge_model_compatible_printer_model(
    item_id: int,
    printer_model_id: int,
    db: Session = Depends(get_db),
    _: Any = Depends(require_admin),
) -> dict[str, str]:
    _get_or_404(db, CartridgeModel, item_id)
    _get_or_404(db, PrinterModel, printer_model_id)
    compatibility = _get_compatibility_or_404(db, item_id, printer_model_id)
    db.delete(compatibility)
    db.commit()
    return {"status": "deleted"}


@router.post(
    "/cartridge-models",
    response_model=CartridgeModelRead,
    status_code=status.HTTP_201_CREATED,
    tags=["cartridge-models"],
)
def post_cartridge_model(
    payload: CartridgeModelCreate, db: Session = Depends(get_db)
) -> CartridgeModel:
    acquire_cartridge_catalog_mutation_lock(db)
    _validate_cartridge_model_unique(db, payload.vendor, payload.model_name, payload.purchase_sku)
    return create_item(db, CartridgeModel, payload)


@router.patch(
    "/cartridge-models/{item_id}",
    response_model=CartridgeModelRead,
    tags=["cartridge-models"],
)
def patch_cartridge_model(
    item_id: int, payload: CartridgeModelUpdate, db: Session = Depends(get_db)
) -> CartridgeModel:
    updates = payload.model_dump(exclude_unset=True)
    catalog_lock_fields = {
        "vendor",
        "model_name",
        "purchase_sku",
        "cartridge_type",
    }
    identity_fields = {"vendor", "model_name", "purchase_sku"}
    if catalog_lock_fields.intersection(updates):
        acquire_cartridge_catalog_mutation_lock(db)
    item = _get_or_404(db, CartridgeModel, item_id)
    if identity_fields.intersection(updates):
        _validate_cartridge_model_unique(
            db,
            _merged_value(item, updates, "vendor"),
            _merged_value(item, updates, "model_name"),
            _merged_value(item, updates, "purchase_sku"),
            item.id,
        )
    return update_item(db, item, payload)


@router.delete(
    "/cartridge-models/{item_id}",
    response_model=CartridgeModelRead,
    tags=["cartridge-models"],
)
def delete_cartridge_model(item_id: int, db: Session = Depends(get_db)) -> dict[str, Any]:
    acquire_cartridge_catalog_mutation_lock(db)
    item = _get_or_404(db, CartridgeModel, item_id)
    _ensure_cartridge_model_can_be_deleted(db, item.id)
    return _delete_or_409(db, item)


@router.get("/printers", response_model=list[PrinterRead], tags=["printers"])
def get_printers(
    offset: int = 0, limit: int = 100, db: Session = Depends(get_db), after_id: int | None = None
) -> list[Printer]:
    return list_items(db, Printer, offset, limit, after_id)


@router.get("/printers/{item_id}", response_model=PrinterRead, tags=["printers"])
def get_printer(item_id: int, db: Session = Depends(get_db)) -> Printer:
    return _get_or_404(db, Printer, item_id)


@router.post(
    "/printers",
    response_model=PrinterRead,
    status_code=status.HTTP_201_CREATED,
    tags=["printers"],
)
def post_printer(payload: PrinterCreate, db: Session = Depends(get_db)) -> Printer:
    _validate_printer_unique(
        db,
        payload.inventory_number,
        payload.serial_number,
        payload.mac_address,
        payload.ip_address,
    )
    return create_item(db, Printer, payload)


@router.patch("/printers/{item_id}", response_model=PrinterRead, tags=["printers"])
def patch_printer(item_id: int, payload: PrinterUpdate, db: Session = Depends(get_db)) -> Printer:
    item = _get_or_404(db, Printer, item_id)
    updates = payload.model_dump(exclude_unset=True)
    _validate_printer_unique(
        db,
        _merged_value(item, updates, "inventory_number"),
        _merged_value(item, updates, "serial_number"),
        _merged_value(item, updates, "mac_address"),
        _merged_value(item, updates, "ip_address"),
        item.id,
    )
    return update_item(db, item, payload)


@router.delete("/printers/{item_id}", response_model=PrinterRead, tags=["printers"])
def delete_printer(item_id: int, db: Session = Depends(get_db)) -> Printer:
    item = _get_or_404(db, Printer, item_id)
    item.is_archived = True
    item.status = PrinterStatus.archived
    return _commit_or_409(db, item)
