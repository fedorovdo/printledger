import os
import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import delete, insert
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from app.api import catalog
from app.api.cartridge_inventory import get_cartridge_transactions
from app.db.session import engine
from app.models import (
    Base,
    Branch,
    CartridgeInventoryTransaction,
    CartridgeModel,
    Location,
    Organization,
    Printer,
    PrinterModel,
)
from app.models.enums import CartridgeTransactionType


@unittest.skipUnless(
    os.getenv("RUN_POSTGRES_CONCURRENCY_TESTS") == "1",
    "PostgreSQL concurrency tests are opt-in",
)
class PaginationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if engine.dialect.name != "postgresql":
            raise RuntimeError("The concurrency tests require PostgreSQL")
        # Use a private schema so both connections see the same committed fixtures.
        cls.schema = f"pagination_test_{uuid4().hex}"
        cls.db = engine.execution_options(schema_translate_map={None: cls.schema})
        with cls.db.begin() as conn:
            conn.execute(CreateSchema(cls.schema))
            Base.metadata.create_all(conn)

    @classmethod
    def tearDownClass(cls):
        with cls.db.begin() as conn:
            Base.metadata.drop_all(conn)
            conn.execute(DropSchema(cls.schema))

    def test_catalogs_survive_changes_between_pages(self):
        catalogs = [
            (Organization, catalog.get_organizations, {"name": "Org"}),
            (Branch, catalog.get_branches, {"name": "Branch", "organization_id": 1}),
            (Location, catalog.get_locations, {"display_name": "Office", "organization_id": 1}),
            (PrinterModel, catalog.get_printer_models, {
                "name": "Printer", "print_technology": "laser", "color_mode": "mono",
            }),
            (Printer, catalog.get_printers, {"printer_model_id": 1}),
            (CartridgeModel, catalog.get_cartridge_models, {
                "model_name": "Cartridge", "cartridge_type": "toner",
            }),
        ]
        with Session(self.db) as reader, Session(self.db) as writer:
            for model, fetch, fields in catalogs:
                with self.subTest(model=model.__name__):
                    def row(key):
                        return {**fields, "id": key, **({"name": f"Org{key}"} if model is Organization else {})}

                    writer.execute(insert(model), [row(key) for key in range(1, 1002)])
                    writer.commit()
                    self.assertEqual(len(fetch(db=reader)), 100)
                    self.assertEqual(len(fetch(db=reader, limit=999)), 500)
                    self.assertEqual(fetch(db=reader, offset=500)[0].id, 501)
                    first = fetch(db=reader, limit=500)
                    writer.execute(insert(model), [row(0), row(1002)])
                    writer.commit()
                    second = fetch(db=reader, limit=500, after_id=first[-1].id)
                    # Remove a previously read row and the cursor row itself.
                    writer.execute(delete(model).where(model.id.in_([2, 1000])))
                    writer.commit()
                    last = fetch(db=reader, limit=500, after_id=second[-1].id)
                    self.assertEqual([item.id for item in first + second + last], list(range(1, 1003)))

    def test_history_survives_changes_and_preserves_filters(self):
        stamp = datetime(2026, 1, 1, 12, 0, 0, 123456, tzinfo=timezone.utc)
        filters = {
            "cartridge_model_id": 2000, "printer_id": 2000,
            "transaction_type": CartridgeTransactionType.stock_in_new,
            "date_from": stamp - timedelta(days=1), "date_to": stamp + timedelta(days=1),
        }

        def row(key, created_at=stamp, **extra):
            return {
                "id": key, "cartridge_model_id": 2000, "printer_id": 2000,
                "transaction_type": "stock_in_new", "quantity": 1, "created_at": created_at,
                **extra,
            }

        with Session(self.db) as reader, Session(self.db) as writer:
            writer.add_all([
                CartridgeModel(id=2000, model_name="Test", cartridge_type="toner"),
                PrinterModel(id=2000, name="Test", print_technology="laser", color_mode="mono"),
            ])
            writer.flush()
            writer.add(Printer(id=2000, printer_model_id=2000))
            writer.flush()
            writer.execute(insert(CartridgeInventoryTransaction), [
                *[row(key) for key in range(1, 1002)],
                row(1002, transaction_type="stock_in_refilled"),
                row(1003, stamp - timedelta(days=2)),
                row(1004, printer_id=None),
            ])
            writer.commit()
            first = get_cartridge_transactions(db=reader, limit=500, **filters)
            writer.execute(insert(CartridgeInventoryTransaction), [
                row(1005, stamp + timedelta(microseconds=1)),
                row(1006, stamp - timedelta(microseconds=1)),
            ])
            writer.commit()
            second = get_cartridge_transactions(
                db=reader, limit=500, before_created_at=first[-1].created_at,
                before_id=first[-1].id, **filters,
            )
            writer.execute(delete(CartridgeInventoryTransaction).where(
                CartridgeInventoryTransaction.id.in_([1001, second[-1].id])
            ))
            writer.commit()
            last = get_cartridge_transactions(
                db=reader, limit=500, before_created_at=second[-1].created_at,
                before_id=second[-1].id, **filters,
            )
            self.assertEqual([item.id for item in first + second + last], [*range(1001, 0, -1), 1006])
            self.assertEqual(get_cartridge_transactions(db=reader, offset=1, **filters)[0].id, 1000)

    def test_incomplete_or_mixed_cursors_are_rejected(self):
        with Session(self.db) as db:
            with self.assertRaises(HTTPException) as incomplete:
                get_cartridge_transactions(db=db, before_id=1)
            self.assertEqual(incomplete.exception.status_code, 422)
            with self.assertRaises(HTTPException) as mixed:
                catalog.get_organizations(db=db, after_id=1, offset=1)
            self.assertEqual(mixed.exception.status_code, 422)
