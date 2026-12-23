import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import app as app_module
from database import create_db_engine, get_db, init_db
from model_client import FakeModelClient
from workflow import RefundWorkflow, create_sqlite_checkpointer


@pytest.fixture(autouse=True)
def use_fake_model(monkeypatch):
    """业务测试始终使用确定性的假模型，不访问真实 DeepSeek。"""
    monkeypatch.setattr(app_module, "model", FakeModelClient())


@pytest.fixture()
def database(tmp_path):
    database_url = f"sqlite:///{(tmp_path / 'test.db').as_posix()}"
    test_engine = create_db_engine(database_url)
    init_db(bind=test_engine)
    test_session = sessionmaker(
        bind=test_engine,
        autoflush=False,
        expire_on_commit=False,
    )

    def override_get_db():
        db = test_session()
        try:
            yield db
        finally:
            db.close()

    checkpoints_path = tmp_path / "checkpoints.db"
    checkpointer, checkpointer_connection = create_sqlite_checkpointer(
        checkpoints_path
    )
    workflow = RefundWorkflow(
        session_factory=test_session,
        model_getter=lambda: app_module.model,
        checkpointer=checkpointer,
    )

    app_module.app.dependency_overrides[get_db] = override_get_db
    app_module.app.dependency_overrides[app_module.get_workflow] = (
        lambda: workflow
    )
    yield {
        "url": database_url,
        "engine": test_engine,
        "Session": test_session,
        "workflow": workflow,
        "checkpoints_path": checkpoints_path,
        "checkpointer_connection": checkpointer_connection,
    }
    app_module.app.dependency_overrides.clear()
    checkpointer_connection.close()
    test_engine.dispose()


@pytest.fixture()
def client(database):
    client = TestClient(app_module.app)
    login = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "admin123"},
    )
    assert login.status_code == 200
    token = login.json()["access_token"]
    client.headers.update({"Authorization": f"Bearer {token}"})
    return client
