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

const orderOptions = document.getElementById("order-options");
const messageInput = document.getElementById("message");
const messageCount = document.getElementById("message-count");
const submitButton = document.getElementById("submit-btn");
const submitError = document.getElementById("submit-error");
const resultEmpty = document.getElementById("result-empty");
const resultContent = document.getElementById("result-content");
const recentList = document.getElementById("recent-list");
const refreshRecent = document.getElementById("refresh-recent");
const toast = document.getElementById("toast");
const policyQuestion = document.getElementById("policy-question");
const policyConsultButton = document.getElementById("policy-consult-btn");
const policyError = document.getElementById("policy-error");
const policyAnswerBox = document.getElementById("policy-answer-box");

let selectedOrder = null;
let idempotencyKey = makeKey();
let toastTimer = null;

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
    if (user.role === "staff") {
      window.location.replace("/admin");
      return null;
    }
    const userName = document.getElementById("user-name");
    userName.textContent = user.display_name || user.username;
    const adminLink = document.getElementById("admin-link");
    adminLink.hidden = user.role === "user";
    document.getElementById("logout-btn").addEventListener("click", redirectToLogin);
    return user;
  } catch {
    return null;
  }
}

function makeKey() {
  if (window.crypto && typeof window.crypto.randomUUID === "function") {
    return `web-${window.crypto.randomUUID()}`;
  }
  return `web-${Date.now()}-${Math.random().toString(16).slice(2)}`;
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

function orderStatusMeta(order) {
  if (order.refunded) {
    return { label: "已退款", className: "unavailable" };
  }
  if (!order.can_submit) {
    return { label: "暂不可申请", className: "unavailable" };
  }
  if (order.used) {
    return { label: "已使用 · 需复核", className: "review" };
  }
  if (order.expired) {
    return { label: "已过期 · 需复核", className: "review" };
  }
  return { label: "可申请退款", className: "available" };
}

function renderOrders(orders) {
  if (!orders.length) {
    selectedOrder = null;
    orderOptions.innerHTML = `
      <div class="order-loading">当前账号暂无可展示的订单。</div>
    `;
    return;
  }

  if (!orders.some((order) => order.order_no === selectedOrder && order.can_submit)) {
    const firstAvailable = orders.find((order) => order.can_submit);
    selectedOrder = firstAvailable ? firstAvailable.order_no : null;
  }

  orderOptions.innerHTML = orders
    .map((order) => {
      const badge = orderStatusMeta(order);
      const selected = order.order_no === selectedOrder && order.can_submit;
      return `
        <button
          type="button"
          class="order-option ${selected ? "selected" : ""}"
          data-order="${escapeHtml(order.order_no)}"
          ${order.can_submit ? "" : "disabled"}
        >
          <span class="order-main">
            <span class="order-title-row">
              <strong>${escapeHtml(order.title || order.order_no)}</strong>
              <span class="order-status ${badge.className}">${escapeHtml(badge.label)}</span>
            </span>
            <small class="order-sub">${escapeHtml(order.shop_name || "本地生活商家")} · ${escapeHtml(order.order_no)}</small>
          </span>
          <span class="order-price">${formatMoney(order.amount)}</span>
        </button>
      `;
    })
    .join("");

  orderOptions.querySelectorAll(".order-option:not(:disabled)").forEach((button) => {
    button.addEventListener("click", () => {
      selectedOrder = button.dataset.order;
      orderOptions
        .querySelectorAll(".order-option")
        .forEach((item) => item.classList.remove("selected"));
      button.classList.add("selected");
    });
  });
}

async function loadOrders() {
  try {
    const orders = await apiRequest("/api/orders");
    renderOrders(orders);
  } catch (error) {
    orderOptions.innerHTML = `
      <div class="order-loading">订单加载失败：${escapeHtml(error.message)}</div>
    `;
  }
}

function auditClass(text) {
  if (text.includes("工具调用")) return "tool";
  if (text.includes("模型建议") || text.includes("模型调用失败")) return "model";
  if (text.includes("人工审批")) return "approval";
  if (text.includes("模拟退款成功") || text.includes("COMPLETED")) return "success";
  return "";
}

function renderAudit(audit) {
  const visibleAudit = (audit || []).filter(
    (item) =>
      !item.includes("工具调用") &&
      !item.includes("路由校准") &&
      !item.includes("工作流执行异常"),
  );
  if (visibleAudit.length === 0) {
    return `<p class="result-reason">暂无处理记录。</p>`;
  }
  return `
    <ul class="timeline">
      ${visibleAudit
        .map(
          (item) =>
            `<li class="${auditClass(item)}">${escapeHtml(item)}</li>`,
        )
        .join("")}
    </ul>
  `;
}

function renderResult(ticket) {
  resultEmpty.hidden = true;
  resultContent.hidden = false;
  const pendingNotice =
    ticket.status === "PENDING_APPROVAL"
      ? `<div class="notice">这笔退款金额较大，已进入人工审批。客服处理后会更新当前进度。</div>`
      : "";
  const manualNotice =
    ticket.status === "MANUAL_REVIEW"
      ? `<div class="notice">系统需要客服进一步核对材料和退款资格，请稍后在最近记录中查看。</div>`
      : "";

  resultContent.innerHTML = `
    <div class="result-summary">
      <div class="result-top">
        <div>
          <h3 class="result-title">订单 ${escapeHtml(ticket.order_no)}</h3>
          <p class="result-reason">${escapeHtml(ticket.reason || "工单已受理，正在处理。")}</p>
        </div>
        ${statusBadge(ticket.status)}
      </div>
      <div class="meta-grid">
        <div class="meta-item">
          <span>工单编号</span>
          <strong>${escapeHtml(ticket.id)}</strong>
        </div>
        <div class="meta-item">
          <span>订单金额</span>
          <strong>${formatMoney(ticket.order_amount)}</strong>
        </div>
        <div class="meta-item">
          <span>政策依据</span>
          <strong>${escapeHtml(ticket.policy_id || "暂未引用")}</strong>
        </div>
        <div class="meta-item">
          <span>退款编号</span>
          <strong>${escapeHtml(ticket.refund_id || "尚未生成")}</strong>
        </div>
      </div>
      ${pendingNotice}
      ${manualNotice}
      <div class="timeline-wrap">
        <div class="field-label" style="margin-top: 18px; margin-bottom: 8px;">
          <span>处理进度</span>
          <button type="button" class="chip" id="refresh-result">刷新进度</button>
        </div>
        ${renderAudit(ticket.audit)}
      </div>
    </div>
  `;

  const refreshButton = document.getElementById("refresh-result");
  refreshButton.addEventListener("click", () => loadTicketDetail(ticket.id));
}

function showError(message) {
  submitError.textContent = message;
  submitError.classList.toggle("visible", Boolean(message));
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

async function submitTicket() {
  const message = messageInput.value.trim();
  if (!selectedOrder) {
    showError("请先选择一笔可以申请退款的订单。");
    return;
  }
  if (!message) {
    showError("请填写退款说明。");
    messageInput.focus();
    return;
  }

  showError("");
  submitButton.disabled = true;
  submitButton.textContent = "正在处理，请稍候…";

  try {
    const ticket = await apiRequest("/api/tickets", {
      method: "POST",
      body: JSON.stringify({
        order_no: selectedOrder,
        message,
        idempotency_key: idempotencyKey,
      }),
    });
    renderResult(ticket);
    showToast("退款申请已提交");
    idempotencyKey = makeKey();
    await Promise.all([loadOrders(), loadRecent()]);
    document.getElementById("result-card").scrollIntoView({
      behavior: "smooth",
      block: "start",
    });
  } catch (error) {
    showError(error.message);
  } finally {
    submitButton.disabled = false;
    submitButton.textContent = "提交退款申请";
  }
}

async function loadTicketDetail(ticketId) {
  try {
    const ticket = await apiRequest(`/api/tickets/${encodeURIComponent(ticketId)}`);
    renderResult(ticket);
    document.getElementById("result-card").scrollIntoView({
      behavior: "smooth",
      block: "start",
    });
  } catch (error) {
    showError(error.message);
  }
}

function renderRecent(tickets) {
  if (!tickets.length) {
    recentList.innerHTML = `
      <div class="empty-state">
        <div><strong>暂无退款申请</strong>提交第一笔申请后会显示在这里。</div>
      </div>
    `;
    return;
  }
  recentList.innerHTML = tickets
    .map(
      (ticket) => `
        <button type="button" class="recent-item" data-ticket-id="${escapeHtml(ticket.id)}">
          <div class="item-top">
            <strong>订单 ${escapeHtml(ticket.order_no)}</strong>
            ${statusBadge(ticket.status)}
          </div>
          <span class="ticket-meta">${escapeHtml(ticket.id)} · ${escapeHtml(formatTime(ticket.created_at))}</span>
          <p>${escapeHtml(ticket.message)}</p>
        </button>
      `,
    )
    .join("");
  recentList.querySelectorAll("[data-ticket-id]").forEach((button) => {
    button.addEventListener("click", () =>
      loadTicketDetail(button.dataset.ticketId),
    );
  });
}

async function loadRecent() {
  try {
    const tickets = await apiRequest("/api/tickets?limit=6");
    renderRecent(tickets);
  } catch (error) {
    recentList.innerHTML = `
      <div class="empty-state">
        <div><strong>加载失败</strong>${escapeHtml(error.message)}</div>
      </div>
    `;
  }
}

function renderPolicyConsultation(result) {
  const references = result.references || [];
  const referenceHtml = references.length
    ? `
      <div class="policy-reference-list">
        ${references
          .map(
            (item) => `
              <div class="policy-reference">
                <strong>${escapeHtml(item.policy_id)} · ${escapeHtml(item.title)}</strong>
                <p>${escapeHtml(item.content)}</p>
              </div>
            `,
          )
          .join("")}
      </div>
    `
    : "";
  policyAnswerBox.innerHTML = `
    <p class="policy-answer-text">${escapeHtml(result.answer)}</p>
    ${referenceHtml}
  `;
}

async function submitPolicyConsultation() {
  const question = policyQuestion.value.trim();
  policyError.textContent = "";
  policyError.classList.remove("visible");
  if (!question) {
    policyError.textContent = "请输入你想咨询的退款政策问题。";
    policyError.classList.add("visible");
    policyQuestion.focus();
    return;
  }

  policyConsultButton.disabled = true;
  policyConsultButton.textContent = "正在检索政策…";
  try {
    const result = await apiRequest("/api/skills/policy-consultation", {
      method: "POST",
      body: JSON.stringify({ question }),
    });
    renderPolicyConsultation(result);
  } catch (error) {
    policyError.textContent = error.message;
    policyError.classList.add("visible");
  } finally {
    policyConsultButton.disabled = false;
    policyConsultButton.textContent = "咨询退款政策";
  }
}

messageInput.addEventListener("input", () => {
  messageCount.textContent = `${messageInput.value.length} / 300`;
  showError("");
});

document.querySelectorAll(".quick-prompts:not(.policy-prompts) .chip").forEach((button) => {
  button.addEventListener("click", () => {
    if (button.dataset.order) {
      const target = orderOptions.querySelector(
        `.order-option[data-order="${button.dataset.order}"]:not(:disabled)`,
      );
      if (target) target.click();
    }
    messageInput.value = button.dataset.text;
    messageCount.textContent = `${messageInput.value.length} / 300`;
    showError("");
    messageInput.focus();
  });
});

document.querySelectorAll(".policy-prompts .chip").forEach((button) => {
  button.addEventListener("click", () => {
    policyQuestion.value = button.dataset.policyQuestion;
    policyError.textContent = "";
    policyError.classList.remove("visible");
    policyQuestion.focus();
  });
});

submitButton.addEventListener("click", submitTicket);
refreshRecent.addEventListener("click", loadRecent);
policyConsultButton.addEventListener("click", submitPolicyConsultation);

(async () => {
  const user = await initAuth();
  if (!user) return;
  await Promise.all([loadOrders(), loadRecent()]);
})();
