DOCS_ZH_STYLE = r"""
<style>
  /* 隐藏响应示例；请求体未进入在线调试前也隐藏占位示例。 */
  .responses-wrapper .model-example,
  .responses-wrapper .examples-wrapper,
  .opblock-section-request-body .model-example:not(:has(.body-param__text)) {
    display: none !important;
  }
  /* 只保留在线调试后的真实服务器响应，隐藏 200/404/409 等静态状态码说明表。 */
  .responses-wrapper table.responses-table:not(.live-responses-table) {
    display: none !important;
  }
  /* 执行后的真实响应也只保留响应内容/响应头，隐藏状态码列和英文状态说明。 */
  .responses-wrapper table.live-responses-table thead,
  .responses-wrapper table.live-responses-table .response-col_status,
  .responses-wrapper table.live-responses-table .response-col_description > .renderedMarkdown {
    display: none !important;
  }
  .opblock-summary-method {
    min-width: 58px;
  }
</style>
"""


DOCS_ZH_SCRIPT = r"""
<script>
(function () {
  const dict = {
    "Try it out": "在线调试",
    "Edit Value": "编辑内容",
    "Execute": "执行",
    "Cancel": "取消",
    "Clear": "清空",
    "Parameters": "参数",
    "No parameters": "无参数",
    "Request body": "请求体",
    "Request body required": "请求体（必填）",
    "required": "必填",
    "Responses": "响应",
    "Response body": "响应内容",
    "Response headers": "响应头",
    "Server response": "服务器响应",
    "Code": "状态码",
    "Description": "说明",
    "Details": "详情",
    "Schema": "数据结构",
    "Schemas": "数据结构模型",
    "Example Value": "示例值",
    "Examples": "示例",
    "Media type": "媒体类型",
    "Media Type": "响应数据类型",
    "Request content type": "请求数据类型",
    "Controls Accept header.": "控制请求头中的 Accept 字段。",
    "Expand all": "全部展开",
    "Collapse all": "全部收起",
    "Download": "下载",
    "Request URL": "请求地址",
    "Send": "发送",
    "Loading...": "加载中...",
    "Validation Error": "参数校验错误",
    "Validation errors": "参数校验错误",
    "Successful Response": "请求成功",
    "Unprocessable Entity": "参数校验失败",
    "Not Found": "资源不存在",
    "Conflict": "状态冲突",
    "Default Response": "默认响应",
    "Undocumented": "未声明",
    "Links": "相关链接",
    "No links": "无",
    "Authorize": "授权",
    "Close": "关闭",
    "POST": "提交",
    "GET": "查询",
    "PUT": "更新",
    "PATCH": "修改",
    "DELETE": "删除",
    "application/json": "JSON 数据",
    "Ticket": "工单处理结果",
    "TicketRequest": "退款工单请求",
    "ApprovalRequest": "人工审批请求",
    "TicketStatus": "工单状态",
    "Order": "订单信息",
    "RefundDecision": "退款决策",
    "HTTPValidationError": "请求参数校验错误",
    "ValidationError": "字段校验错误",
    "RECEIVED": "已受理",
    "PENDING_APPROVAL": "待人工审批",
    "PROCESSING": "处理中",
    "COMPLETED": "已完成",
    "REJECTED": "已拒绝",
    "MANUAL_REVIEW": "人工复核",
    "AUTO_CLOSED": "自动关闭",
    "FAILED": "处理失败"
  };

  function translateCore(text) {
    if (Object.prototype.hasOwnProperty.call(dict, text)) {
      return dict[text];
    }
    let match = text.match(/^Parameters \((\d+)\)$/);
    if (match) return "参数（" + match[1] + "）";
    match = text.match(/^Responses \((\d+)\)$/);
    if (match) return "响应（" + match[1] + "）";
    return text;
  }

  function translate(root) {
    if (!root) return;

    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode(node) {
        const tag = node.parentElement && node.parentElement.tagName;
        return ["SCRIPT", "STYLE", "NOSCRIPT"].includes(tag)
          ? NodeFilter.FILTER_REJECT
          : NodeFilter.FILTER_ACCEPT;
      }
    });

    let node;
    while ((node = walker.nextNode())) {
      const original = node.nodeValue;
      const trimmed = original.trim();
      if (!trimmed) continue;

      const translated = translateCore(trimmed);
      if (translated !== trimmed) {
        node.nodeValue = original.replace(trimmed, translated);
      }
    }

    root.querySelectorAll("[placeholder], [title], [aria-label]").forEach((el) => {
      ["placeholder", "title", "aria-label"].forEach((name) => {
        const value = el.getAttribute(name);
        if (!value) return;

        const trimmed = value.trim();
        const translated = translateCore(trimmed);
        if (translated !== trimmed) {
          el.setAttribute(name, translated);
        }
      });
    });
  }

  let timer = null;
  function schedule() {
    clearTimeout(timer);
    timer = setTimeout(() => translate(document.body), 50);
  }

  new MutationObserver(schedule).observe(document.body, {
    childList: true,
    subtree: true,
    characterData: true,
    attributes: true,
    attributeFilter: ["placeholder", "title", "aria-label"]
  });

  window.addEventListener("load", () => translate(document.body));
  translate(document.body);
})();
</script>
"""
