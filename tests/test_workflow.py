from fastapi.testclient import TestClient

import app as app_module
from workflow import RefundWorkflow, create_sqlite_checkpointer


def create_pending_ticket(client, key: str) -> str:
    response = client.post(
        "/api/tickets",
        json={
            "user_id": "u1",
            "order_no": "ORD-1002",
            "message": "我想申请退款",
            "idempotency_key": key,
        },
    )
    assert response.status_code == 200
    assert response.json()["status"] == "PENDING_APPROVAL"
    return response.json()["id"]


def test_langgraph_interrupts_at_await_approval_and_resumes(
    client, database
):
    ticket_id = create_pending_ticket(client, "graph-interrupt-1")
    workflow = database["workflow"]

    interrupted = workflow.get_state(ticket_id)
    assert interrupted.next == ("await_approval",)
    assert interrupted.values["decision"]["action"] == "approve"

    response = client.post(
        f"/api/tickets/{ticket_id}/approve",
        json={"approver": "manager-1", "comment": "状态图恢复审批"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "COMPLETED"
    assert body["refund_id"] is not None
    assert "人工审批：系统管理员 批准" in "\n".join(body["audit"])

    finished = workflow.get_state(ticket_id)
    assert finished.next == ()
    assert finished.values["approval"]["decision"] == "approve"
    assert finished.values["result_status"] == "COMPLETED"


def test_pending_approval_can_resume_after_workflow_restart(
    client, database
):
    ticket_id = create_pending_ticket(client, "graph-restart-1")
    assert database["workflow"].get_state(ticket_id).next == (
        "await_approval",
    )

    # 模拟服务重启：重新连接同一个检查点文件并构建一个全新的工作流实例。
    restarted_checkpointer, restarted_connection = (
        create_sqlite_checkpointer(database["checkpoints_path"])
    )
    restarted_workflow = RefundWorkflow(
        session_factory=database["Session"],
        model_getter=lambda: app_module.model,
        checkpointer=restarted_checkpointer,
    )
    app_module.app.dependency_overrides[app_module.get_workflow] = (
        lambda: restarted_workflow
    )
    try:
        response = client.post(
            f"/api/tickets/{ticket_id}/approve",
            json={"approver": "manager-2", "comment": "重启后恢复审批"},
        )
    finally:
        restarted_connection.close()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "COMPLETED"
    assert body["refund_id"] is not None
    assert "重启后恢复审批" in "\n".join(body["audit"])


def test_resume_failure_restores_pending_and_can_retry(
    client, database, monkeypatch
):
    ticket_id = create_pending_ticket(client, "graph-retry-1")
    workflow = database["workflow"]

    def fail_resume(*args, **kwargs):
        raise RuntimeError("检查点暂时不可用")

    with monkeypatch.context() as patch:
        patch.setattr(workflow, "resume", fail_resume)
        failed = client.post(
            f"/api/tickets/{ticket_id}/approve",
            json={"approver": "manager-3", "comment": "第一次恢复失败"},
        )
    assert failed.status_code == 503
    assert failed.json()["detail"] == "审批恢复失败，工单已退回待审批"

    pending = client.get(f"/api/tickets/{ticket_id}").json()
    assert pending["status"] == "PENDING_APPROVAL"
    assert any("审批流程恢复失败" in line for line in pending["audit"])

    retried = client.post(
        f"/api/tickets/{ticket_id}/approve",
        json={"approver": "manager-3", "comment": "第二次恢复成功"},
    )
    assert retried.status_code == 200
    assert retried.json()["status"] == "COMPLETED"
