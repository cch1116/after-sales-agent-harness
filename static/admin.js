const STATUS_META = {
  RECEIVED: "已受理",
  PENDING_APPROVAL: "待人工审批",
  PROCESSING: "处理中",
  COMPLETED: "已完成",
  REJECTED: "已拒绝",
  MANUAL_REVIEW: "人工复核",
  AUTO_CLOSED: "自动关闭",
  FAILED: "处理失败",
};

const ticketList = document.getElementById("ticket-list");
const ticketCount = document.getElementById("ticket-count");
const detailCard = document.getElementById("detail-card");
const filterBar = document.getElementById("filter-bar");
const refreshButton = document.getElementById("refresh-tickets");
const toast = document.getElementById("toast");

let activeStatus = "";
let selectedTicketId = null;
let toastTimer = null;
let currentUser = null;

function getToken() {
  return localStorage.getItem("after_sales_token");
}

function clearAuth() {
  localStorage.removeItem("after_sales_token");
  localStorage.removeItem("after_sales_user");
}

function redirectToLogin() {
  clearAuth();
  window.location.replace("/login");
}

async function initAuth() {
  if (!getToken()) {
    redirectToLogin();
    return null;
  }
  try {
    const user = await apiRequest("/api/auth/me");
    if (user.role === "user") {
      window.location.replace("/");
      return null;
    }
    currentUser = user;
    document.getElementById("user-name").textContent =
      user.display_name || user.username;
    document.getElementById("user-link").hidden = user.role !== "admin";
    document.getElementById("logout-btn").addEventListener("click", redirectToLogin);
    return user;
  } catch {
    return null;
  }
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function statusBadge(status) {
  const label = STATUS_META[status] || status || "未知状态";
  return `<span class="status-badge status-${escapeHtml(status)}">${escapeHtml(label)}</span>`;
}

function formatMoney(value) {
  if (value === null || value === undefined) return "—";
  return `¥${Number(value).toFixed(2)}`;
}

function formatTime(value) {
  if (!value) return "";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleString("zh-CN", { hour12: false });
}

function auditClass(text) {
  if (text.includes("工具调用")) return "tool";
  if (text.includes("模型建议") || text.includes("模型调用失败")) return "model";
  if (text.includes("人工审批")) return "approval";
  if (text.includes("模拟退款成功") || text.includes("COMPLETED")) return "success";
  return "";
}

function renderAudit(audit) {
  if (!audit || audit.length === 0) {
    return `<p class="result-reason">暂无处理记录。</p>`;
  }
  return `
    <ul class="timeline">
      ${audit
        .map(
          (item) =>
            `<li class="${auditClass(item)}">${escapeHtml(item)}</li>`,
        )
        .join("")}
    </ul>
  `;
}

function showToast(message) {
  toast.textContent = message;
  toast.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove("show"), 2600);
}

async function apiRequest(url, options = {}) {
  const token = getToken();
  const response = await fetch(url, {
    headers: {
      "Content-Type": "application/json",
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...(options.headers || {}),
    },
    ...options,
  });
  if (response.status === 401) {
    redirectToLogin();
    throw new Error("登录已失效，请重新登录。");
  }
  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }
  if (!response.ok) {
    const message =
      typeof data?.detail === "string"
        ? data.detail
        : "请求处理失败，请稍后重试。";
    throw new Error(message);
  }
  return data;
}

function renderTicketList(tickets) {
  ticketCount.textContent = `共 ${tickets.length} 张工单`;
  if (!tickets.length) {
    ticketList.innerHTML = `
      <div class="empty-state">
        <div><strong>暂无工单</strong>当前筛选条件下没有退款申请。</div>
      </div>
    `;
    return;
  }

  ticketList.innerHTML = tickets
    .map(
      (ticket) => `
        <button
          type="button"
          class="ticket-item ${ticket.id === selectedTicketId ? "selected" : ""}"
          data-ticket-id="${escapeHtml(ticket.id)}"
        >
          <div class="item-top">
            <strong>${escapeHtml(ticket.order_no)} · ${formatMoney(ticket.order_amount)}</strong>
            ${statusBadge(ticket.status)}
          </div>
          <p>${escapeHtml(ticket.message)}</p>
          <div class="ticket-meta">
            ${escapeHtml(ticket.id)} · ${escapeHtml(formatTime(ticket.created_at) || "刚刚")}
          </div>
        </button>
      `,
    )
    .join("");

  ticketList.querySelectorAll("[data-ticket-id]").forEach((button) => {
    button.addEventListener("click", () =>
      selectTicket(button.dataset.ticketId),
    );
  });
}

function renderDetail(ticket) {
  const refundAlreadyDone = ticket.order_refunded === true;
  const approvalPanel =
    ticket.status === "PENDING_APPROVAL"
      ? `
        <div class="approval-panel">
          <h3>人工审批</h3>
          <p>请核对订单信息、退款政策和处理轨迹后，再决定批准或驳回。</p>
          ${
            refundAlreadyDone
              ? `<div class="notice">该订单已经退款，不能再次批准退款，只能驳回申请。</div>`
              : ""
          }
          <div class="approval-fields">
            <div class="approval-person">
              <span>审批人</span>
              <strong>${escapeHtml(currentUser?.display_name || currentUser?.username || "")}</strong>
            </div>
            <label>
              <span>审批意见</span>
              <input type="text" id="comment-input" placeholder="填写同意或驳回原因" />
            </label>
          </div>
          <div class="approval-actions">
            <button
              type="button"
              class="btn btn-success"
              id="approve-btn"
              ${refundAlreadyDone ? "disabled" : ""}
            >
              批准退款
            </button>
            <button type="button" class="btn btn-danger" id="reject-btn">
              驳回申请
            </button>
          </div>
          <div class="form-error" id="decision-error"></div>
        </div>
      `
      : "";
  const manualReviewPanel =
    ticket.status === "MANUAL_REVIEW"
      ? `
        <div class="approval-panel manual-review-panel">
          <h3>人工复核</h3>
          <p>该工单涉及已使用、已过期、信息不足或模型异常，请核对后给出复核结论。</p>
          ${
            refundAlreadyDone
              ? `<div class="notice">该订单已经退款，不能再次复核通过退款，只能复核拒绝关闭工单。</div>`
              : ""
          }
          <div class="approval-fields">
            <div class="approval-person">
              <span>复核人</span>
              <strong>${escapeHtml(currentUser?.display_name || currentUser?.username || "")}</strong>
            </div>
            <label>
              <span>复核意见（必填）</span>
              <input type="text" id="review-comment-input" placeholder="填写复核通过或拒绝的原因" />
            </label>
          </div>
          <div class="approval-actions">
            <button
              type="button"
              class="btn btn-success"
              id="manual-approve-btn"
              ${refundAlreadyDone ? "disabled" : ""}
            >
              复核通过并退款
            </button>
            <button type="button" class="btn btn-danger" id="manual-reject-btn">
              复核拒绝
            </button>
          </div>
          <div class="form-error" id="review-error"></div>
        </div>
      `
      : "";

  detailCard.innerHTML = `
    <div class="detail-title-row">
      <div>
        <h2>工单 ${escapeHtml(ticket.id)}</h2>
        <p>
          订单 ${escapeHtml(ticket.order_no)}
          · Skill ${escapeHtml(ticket.skill_id || "refund_application")} v${escapeHtml(ticket.skill_version || "1.0")}
          · ${escapeHtml(formatTime(ticket.created_at))}
        </p>
      </div>
      ${statusBadge(ticket.status)}
    </div>
    <div class="detail-grid">
      <div class="detail-box">
        <span>订单金额</span>
        <strong>${formatMoney(ticket.order_amount)}</strong>
      </div>
      <div class="detail-box">
        <span>当前处理结果</span>
        <strong>${escapeHtml(ticket.reason || "处理中")}</strong>
      </div>
      <div class="detail-box">
        <span>政策依据</span>
        <strong>${escapeHtml(ticket.policy_id || "暂未引用")}</strong>
      </div>
      <div class="detail-box">
        <span>退款编号</span>
        <strong>${escapeHtml(ticket.refund_id || "尚未生成")}</strong>
      </div>
    </div>
    <div class="detail-message">
      <strong>用户退款说明：</strong>${escapeHtml(ticket.message)}
    </div>
    ${approvalPanel}
    ${manualReviewPanel}
    <div class="field-label" style="margin-top: 20px; margin-bottom: 8px;">
      <span>处理轨迹</span>
    </div>
    ${renderAudit(ticket.audit)}
  `;

  const approveButton = document.getElementById("approve-btn");
  const rejectButton = document.getElementById("reject-btn");
  if (approveButton) {
    approveButton.addEventListener("click", () => submitDecision(ticket.id, "approve"));
  }
  if (rejectButton) {
    rejectButton.addEventListener("click", () => submitDecision(ticket.id, "reject"));
  }
  const manualApproveButton = document.getElementById("manual-approve-btn");
  const manualRejectButton = document.getElementById("manual-reject-btn");
  if (manualApproveButton) {
    manualApproveButton.addEventListener("click", () =>
      submitManualReview(ticket.id, "approve"),
    );
  }
  if (manualRejectButton) {
    manualRejectButton.addEventListener("click", () =>
      submitManualReview(ticket.id, "reject"),
    );
  }
}

function renderDetailEmpty(message = "请选择一张工单") {
  detailCard.innerHTML = `
    <div class="empty-state">
      <div>
        <strong>${escapeHtml(message)}</strong>
        从左侧工单列表中选择需要查看或审批的申请。
      </div>
    </div>
  `;
}

async function selectTicket(ticketId) {
  selectedTicketId = ticketId;
  ticketList.querySelectorAll("[data-ticket-id]").forEach((item) => {
    item.classList.toggle("selected", item.dataset.ticketId === ticketId);
  });
  try {
    const ticket = await apiRequest(`/api/tickets/${encodeURIComponent(ticketId)}`);
    renderDetail(ticket);
  } catch (error) {
    renderDetailEmpty("加载工单失败");
    showToast(error.message);
  }
}

async function submitDecision(ticketId, decision) {
  const commentInput = document.getElementById("comment-input");
  const decisionError = document.getElementById("decision-error");
  const comment = commentInput.value.trim();

  decisionError.textContent = "";
  decisionError.classList.remove("visible");
  const buttons = [
    document.getElementById("approve-btn"),
    document.getElementById("reject-btn"),
  ];
  buttons.forEach((button) => (button.disabled = true));
  const actionLabel = decision === "approve" ? "批准" : "驳回";
  try {
    const ticket = await apiRequest(
      `/api/tickets/${encodeURIComponent(ticketId)}/${decision}`,
      {
        method: "POST",
        body: JSON.stringify({ comment }),
      },
    );
    renderDetail(ticket);
    showToast(`已${actionLabel}该退款申请`);
    await loadTickets(false);
  } catch (error) {
    decisionError.textContent = error.message;
    decisionError.classList.add("visible");
    buttons.forEach((button) => (button.disabled = false));
  }
}

async function submitManualReview(ticketId, decision) {
  const commentInput = document.getElementById("review-comment-input");
  const reviewError = document.getElementById("review-error");
  const comment = commentInput.value.trim();
  if (!comment) {
    reviewError.textContent = "请填写复核意见。";
    reviewError.classList.add("visible");
    commentInput.focus();
    return;
  }

  reviewError.textContent = "";
  reviewError.classList.remove("visible");
  const buttons = [
    document.getElementById("manual-approve-btn"),
    document.getElementById("manual-reject-btn"),
  ];
  buttons.forEach((button) => (button.disabled = true));
  const actionLabel = decision === "approve" ? "复核通过" : "复核拒绝";
  try {
    const ticket = await apiRequest(
      `/api/tickets/${encodeURIComponent(ticketId)}/manual-resolve`,
      {
        method: "POST",
        body: JSON.stringify({ decision, comment }),
      },
    );
    renderDetail(ticket);
    showToast(`已${actionLabel}该工单`);
    await loadTickets(false);
  } catch (error) {
    reviewError.textContent = error.message;
    reviewError.classList.add("visible");
    buttons.forEach((button) => (button.disabled = false));
  }
}

async function loadTickets(autoSelect = true) {
  try {
    const query = new URLSearchParams({ limit: "100" });
    if (activeStatus) query.set("status", activeStatus);
    const tickets = await apiRequest(`/api/tickets?${query.toString()}`);
    renderTicketList(tickets);

    if (selectedTicketId && tickets.some((ticket) => ticket.id === selectedTicketId)) {
      if (!autoSelect) {
        const ticket = await apiRequest(
          `/api/tickets/${encodeURIComponent(selectedTicketId)}`,
        );
        renderDetail(ticket);
      }
      return;
    }

    if (tickets.length) {
      await selectTicket(tickets[0].id);
    } else {
      selectedTicketId = null;
      renderDetailEmpty("暂无工单");
    }
  } catch (error) {
    ticketList.innerHTML = `
      <div class="empty-state">
        <div><strong>加载失败</strong>${escapeHtml(error.message)}</div>
      </div>
    `;
    ticketCount.textContent = "加载失败";
  }
}

filterBar.querySelectorAll(".filter-btn").forEach((button) => {
  button.addEventListener("click", () => {
    activeStatus = button.dataset.status;
    filterBar
      .querySelectorAll(".filter-btn")
      .forEach((item) => item.classList.remove("active"));
    button.classList.add("active");
    selectedTicketId = null;
    loadTickets();
  });
});

refreshButton.addEventListener("click", () => loadTickets(false));

(async () => {
  const user = await initAuth();
  if (!user) return;
  await loadTickets();
})();
