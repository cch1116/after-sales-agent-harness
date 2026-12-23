from __future__ import annotations

import os
from collections.abc import Generator

from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker


DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./after_sales.db")

DEFAULT_ORDERS = (
    {
        "order_no": "ORD-1001",
        "user_id": "u1",
        "title": "双人火锅套餐",
        "shop_name": "沸腾里火锅",
        "amount": 32.0,
        "status": "PAID",
        "refunded": False,
        "used": False,
        "expired": False,
    },
    {
        "order_no": "ORD-1002",
        "user_id": "u1",
        "title": "周末电影双人通票",
        "shop_name": "星光影城",
        "amount": 88.0,
        "status": "PAID",
        "refunded": False,
        "used": False,
        "expired": False,
    },
    {
        "order_no": "ORD-1003",
        "user_id": "u1",
        "title": "精品咖啡单人套餐",
        "shop_name": "拾光咖啡",
        "amount": 19.9,
        "status": "PAID",
        "refunded": False,
        "used": True,
        "expired": False,
    },
    {
        "order_no": "ORD-1004",
        "user_id": "u1",
        "title": "城市景区成人门票",
        "shop_name": "城市文旅",
        "amount": 66.0,
        "status": "PAID",
        "refunded": False,
        "used": False,
        "expired": True,
    },
    {
        "order_no": "ORD-1005",
        "user_id": "u1",
        "title": "家庭聚餐四人套餐",
        "shop_name": "灶台记忆",
        "amount": 128.0,
        "status": "PAID",
        "refunded": False,
        "used": False,
        "expired": False,
    },
    {
        "order_no": "ORD-1006",
        "user_id": "u1",
        "title": "手工甜品兑换券",
        "shop_name": "甜屿手作",
        "amount": 45.0,
        "status": "PAID",
        "refunded": True,
        "used": False,
        "expired": False,
    },
    {
        "order_no": "ORD-1007",
        "user_id": "u1",
        "title": "周末瑜伽体验课",
        "shop_name": "栖心瑜伽",
        "amount": 59.0,
        "status": "PAID",
        "refunded": False,
        "used": False,
        "expired": False,
    },
    {
        "order_no": "ORD-1008",
        "user_id": "u1",
        "title": "双人自助晚餐",
        "shop_name": "江畔餐厅",
        "amount": 168.0,
        "status": "PAID",
        "refunded": False,
        "used": False,
        "expired": False,
    },
)

DEFAULT_USERS = (
    {
        "username": "user1",
        "password": "user123",
        "display_name": "演示用户",
        "role": "user",
        "user_id": "u1",
    },
    {
        "username": "manager",
        "password": "manager123",
        "display_name": "客服小周",
        "role": "staff",
        "user_id": None,
    },
    {
        "username": "admin",
        "password": "admin123",
        "display_name": "系统管理员",
        "role": "admin",
        "user_id": "u1",
    },
)


def _configure_sqlite_connection(dbapi_connection, _connection_record) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
    finally:
        cursor.close()


def create_db_engine(database_url: str = DATABASE_URL) -> Engine:
    connect_args: dict = {}
    if database_url.startswith("sqlite"):
        connect_args = {"check_same_thread": False, "timeout": 10}

    db_engine = create_engine(database_url, connect_args=connect_args)
    if database_url.startswith("sqlite"):
        event.listen(db_engine, "connect", _configure_sqlite_connection)
    return db_engine


engine = create_db_engine()
SessionLocal = sessionmaker(
    bind=engine,
    autoflush=False,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db(bind: Engine | None = None) -> None:
    """创建数据表、兼容旧订单表结构并写入演示订单。"""
    # 延迟导入，确保所有 ORM 模型已经注册到 Base.metadata。
    from auth import hash_password
    from db_models import OrderRecord, UserRecord
    from ticket_service import (
        reconcile_duplicate_open_tickets,
        recover_stale_processing_tickets,
    )

    target_engine = bind or engine
    Base.metadata.create_all(bind=target_engine)

    if target_engine.dialect.name == "sqlite":
        # 兼容已经存在的旧 after_sales.db：只补充缺失列，不删除已有数据。
        with target_engine.begin() as connection:
            existing_columns = {
                row[1]
                for row in connection.exec_driver_sql(
                    "PRAGMA table_info(orders)"
                ).fetchall()
            }
            column_migrations = {
                "title": "VARCHAR(128) DEFAULT '' NOT NULL",
                "shop_name": "VARCHAR(128) DEFAULT '' NOT NULL",
                "used": "BOOLEAN DEFAULT 0 NOT NULL",
                "expired": "BOOLEAN DEFAULT 0 NOT NULL",
            }
            for column_name, definition in column_migrations.items():
                if column_name not in existing_columns:
                    connection.exec_driver_sql(
                        f"ALTER TABLE orders ADD COLUMN {column_name} {definition}"
                    )

            ticket_columns = {
                row[1]
                for row in connection.exec_driver_sql(
                    "PRAGMA table_info(tickets)"
                ).fetchall()
            }
            ticket_migrations = {
                "skill_id": (
                    "VARCHAR(64) DEFAULT 'refund_application' NOT NULL"
                ),
                "skill_version": "VARCHAR(20) DEFAULT '1.0' NOT NULL",
            }
            for column_name, definition in ticket_migrations.items():
                if column_name not in ticket_columns:
                    connection.exec_driver_sql(
                        f"ALTER TABLE tickets ADD COLUMN {column_name} {definition}"
                    )

    session_factory = sessionmaker(
        bind=target_engine,
        autoflush=False,
        expire_on_commit=False,
    )
    with session_factory() as db:
        for order_data in DEFAULT_ORDERS:
            existing = db.scalar(
                select(OrderRecord).where(
                    OrderRecord.order_no == order_data["order_no"]
                )
            )
            if existing is None:
                db.add(OrderRecord(**order_data))
            elif not existing.title:
                existing.title = order_data["title"]
                existing.shop_name = order_data["shop_name"]
                existing.used = order_data["used"]
                existing.expired = order_data["expired"]

        for user_data in DEFAULT_USERS:
            existing_user = db.scalar(
                select(UserRecord).where(
                    UserRecord.username == user_data["username"]
                )
            )
            if existing_user is None:
                salt, password_hash = hash_password(user_data["password"])
                db.add(
                    UserRecord(
                        username=user_data["username"],
                        password_hash=password_hash,
                        password_salt=salt,
                        display_name=user_data["display_name"],
                        role=user_data["role"],
                        user_id=user_data["user_id"],
                    )
                )
        recover_stale_processing_tickets(db)
        reconcile_duplicate_open_tickets(db)
        db.commit()
