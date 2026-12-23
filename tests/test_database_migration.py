from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from database import create_db_engine, init_db
from db_models import AuditLogRecord, OrderRecord, TicketRecord
from ticket_service import (
    reconcile_duplicate_open_tickets,
    recover_stale_processing_tickets,
)


def test_init_db_migrates_old_orders_table_without_losing_refund_state(
    tmp_path,
):
    database_url = f"sqlite:///{(tmp_path / 'old.db').as_posix()}"
    old_engine = create_db_engine(database_url)
    with old_engine.begin() as connection:
        connection.exec_driver_sql(
            """
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_no VARCHAR(64) NOT NULL UNIQUE,
                user_id VARCHAR(64) NOT NULL,
                amount FLOAT NOT NULL,
                status VARCHAR(20),
                refunded BOOLEAN NOT NULL DEFAULT 0,
                version INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        connection.exec_driver_sql(
            """
            INSERT INTO orders
                (order_no, user_id, amount, status, refunded, version)
            VALUES
                ('ORD-1001', 'u1', 32.0, 'PAID', 1, 3)
            """
        )

    init_db(bind=old_engine)
    Session = sessionmaker(bind=old_engine, expire_on_commit=False)
    with Session() as db:
        assert db.scalar(select(func.count()).select_from(OrderRecord)) == 8
        order = db.scalar(
            select(OrderRecord).where(OrderRecord.order_no == "ORD-1001")
        )
        assert order is not None
        assert order.title == "双人火锅套餐"
        assert order.shop_name == "沸腾里火锅"
        assert order.used is False
        assert order.expired is False
        # 已存在订单的业务状态不能被初始化迁移覆盖。
        assert order.refunded is True
        assert order.version == 3
    old_engine.dispose()


def test_recover_stale_processing_ticket_from_manual_review(tmp_path):
    database_url = f"sqlite:///{(tmp_path / 'stale.db').as_posix()}"
    engine = create_db_engine(database_url)
    init_db(bind=engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    with Session() as db:
        db.add(
            TicketRecord(
                id="T-STUCK-1",
                user_id="u1",
                order_no="ORD-1003",
                message="已使用订单申请退款",
                idempotency_key="stuck-processing-1",
                request_hash="hash-1",
                status="PROCESSING",
                reason="订单已使用，需要人工复核",
            )
        )
        db.add(
            AuditLogRecord(
                ticket_id="T-STUCK-1",
                event="STATUS_CHANGED",
                message="状态变更为 MANUAL_REVIEW：订单已使用，需要人工复核",
            )
        )
        db.commit()

    with Session() as db:
        recovered = recover_stale_processing_tickets(db)
        db.commit()
        assert recovered == 1
        ticket = db.get(TicketRecord, "T-STUCK-1")
        assert ticket is not None
        assert ticket.status == "MANUAL_REVIEW"
        recovery_audits = db.scalars(
            select(AuditLogRecord).where(
                AuditLogRecord.ticket_id == "T-STUCK-1",
                AuditLogRecord.event == "STALE_PROCESSING_RECOVERED",
            )
        ).all()
        assert len(recovery_audits) == 1
        assert "已恢复到 MANUAL_REVIEW" in recovery_audits[0].message
    engine.dispose()


def test_startup_reconciliation_auto_closes_historical_duplicates(tmp_path):
    database_url = f"sqlite:///{(tmp_path / 'duplicates.db').as_posix()}"
    engine = create_db_engine(database_url)
    init_db(bind=engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    with Session() as db:
        for index, (order_no, status) in enumerate(
            [
                ("ORD-1001", "COMPLETED"),
                ("ORD-1001", "MANUAL_REVIEW"),
                ("ORD-1001", "PENDING_APPROVAL"),
                ("ORD-1002", "MANUAL_REVIEW"),
            ],
            start=1,
        ):
            db.add(
                TicketRecord(
                    id=f"T-RECONCILE-{index}",
                    user_id="u1",
                    order_no=order_no,
                    message="历史重复申请",
                    idempotency_key=f"reconcile-{index}",
                    request_hash=f"hash-{index}",
                    status=status,
                    reason="",
                )
            )
        db.commit()

        closed = reconcile_duplicate_open_tickets(db)
        db.commit()
        assert closed == 2
        assert db.get(TicketRecord, "T-RECONCILE-1").status == "COMPLETED"
        assert db.get(TicketRecord, "T-RECONCILE-2").status == "AUTO_CLOSED"
        assert db.get(TicketRecord, "T-RECONCILE-3").status == "AUTO_CLOSED"
        # 没有已处理工单的订单，不自动关闭。
        assert db.get(TicketRecord, "T-RECONCILE-4").status == "MANUAL_REVIEW"
    engine.dispose()
