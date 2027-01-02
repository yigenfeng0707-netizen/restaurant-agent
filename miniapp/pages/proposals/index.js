const { api } = require("../../utils/api");

const TYPE_LABEL = {
  reservation: "预订申请",
  refund: "退款申请",
  purchase_order: "采购单申请",
  discount: "优惠申请",
};
const STATUS_LABEL = {
  pending: "待确认",
  approved: "已确认",
  rejected: "已拒绝",
  expired: "已过期",
  failed: "执行失败",
};
const STATUS_CLASS = { pending: "", approved: "ok", rejected: "bad", expired: "", failed: "bad" };

function fmt(ts) {
  return ts ? String(ts).replace("T", " ").slice(5, 16) : "";
}

function money(v) {
  return "￥" + Number(v || 0).toFixed(2);
}

function describe(p) {
  const payload = p.payload || {};
  if (p.action_type === "reservation") {
    const lines = [
      "时间：" + (payload.time || "-") + " · " + (payload.party_size || "-") + " 位",
    ];
    if (payload.mobile_tail) lines.push("手机尾号：" + payload.mobile_tail);
    if (payload.note) lines.push("备注：" + payload.note);
    return lines;
  }
  if (p.action_type === "refund") {
    const lines = [
      "退款金额：" + money(payload.refund_amount) + "（订单实付 " + money(payload.pay_amount) + "）",
    ];
    if (payload.order_no) lines.push("订单号：" + payload.order_no);
    if (payload.reason) lines.push("原因：" + payload.reason);
    lines.push(
      "通道：" + (payload.channel === "mock" ? "演示通道（不发起真实退款）" : payload.channel || "-")
    );
    return lines;
  }
  if (p.action_type === "purchase_order") {
    const items = payload.items || [];
    const totalQty = items.reduce((s, it) => s + Number(it.qty || 0), 0);
    const lines = [
      "备货日期：" + (payload.suggest_date || "-") + " · " + items.length + " 个品项，合计 " + totalQty + " 份",
    ];
    items.slice(0, 6).forEach((it) => lines.push(it.item_name + " × " + it.qty));
    if (items.length > 6) lines.push("… 等共 " + items.length + " 项");
    return lines;
  }
  if (p.action_type === "discount") {
    const lines = [
      "优惠金额：" + money(payload.discount_amount) + "（订单实付 " + money(payload.pay_amount) + "）",
    ];
    if (payload.order_no) lines.push("订单号：" + payload.order_no);
    if (payload.reason) lines.push("原因：" + payload.reason);
    if (payload.note) lines.push("备注：" + payload.note);
    return lines;
  }
  return [JSON.stringify(payload)];
}

function resultText(p) {
  const result = p.result || {};
  if (p.status === "approved") {
    if (p.action_type === "refund") {
      return "已执行退款" + (result.trade_no ? "（交易号 " + result.trade_no + "）" : "");
    }
    if (p.action_type === "discount") {
      return "已生成优惠券" + (result.coupon_code ? "：" + result.coupon_code : "");
    }
    return result.summary || "已确认";
  }
  if (p.status === "failed") return "执行失败：" + (result.reason || "未知原因");
  if (p.status === "rejected") return "店长已拒绝";
  if (p.status === "expired") return "已过期未处理";
  return "";
}

Page({
  data: {
    storeName: "示例门店",
    items: [],
    filter: "pending",
    filters: [
      { value: "pending", label: "待确认" },
      { value: "all", label: "全部" },
    ],
    loading: true,
    error: "",
  },

  onShow() {
    this.setData({ storeName: getApp().globalData.storeName });
    this.load();
  },

  pick(e) {
    this.setData({ filter: e.currentTarget.dataset.v }, () => this.load());
  },

  load() {
    const storeId = getApp().globalData.storeId;
    this.setData({ loading: true, error: "" });
    api
      .proposals(storeId, this.data.filter)
      .then((res) => {
        const items = (res.items || []).map((p) => {
          const isPending = p.status === "pending";
          return Object.assign({}, p, {
            typeLabel: TYPE_LABEL[p.action_type] || p.action_type,
            statusLabel: STATUS_LABEL[p.status] || p.status,
            statusClass: STATUS_CLASS[p.status] || "",
            lines: describe(p),
            resultText: resultText(p),
            time: fmt(p.created_at),
            expireText: isPending && p.expires_at ? " · 有效期至 " + fmt(p.expires_at) : "",
            isPending: isPending,
          });
        });
        this.setData({ items: items });
      })
      .catch((err) => this.setData({ error: err.message }))
      .then(() => this.setData({ loading: false }));
  },

  approve(e) {
    this.decide(e.currentTarget.dataset.id, true);
  },

  reject(e) {
    this.decide(e.currentTarget.dataset.id, false);
  },

  decide(id, approve) {
    const item = this.data.items.find((x) => x.id === id);
    const summary = item ? item.typeLabel + " #" + id + "\n" + item.lines.join("\n") : "#" + id;
    const content =
      summary +
      (approve
        ? "\n\n确认后将立即执行，是否继续？"
        : "\n\n拒绝后不会执行，是否继续？");
    wx.showModal({
      title: approve ? "确认执行" : "确认拒绝",
      content: content,
      confirmText: approve ? "确认执行" : "确认拒绝",
      confirmColor: approve ? "#d64545" : "#4f6ef2",
      success: (res) => {
        if (!res.confirm) return;
        api
          .decideProposal(id, approve, getApp().globalData.storeId)
          .then((r) => {
            const status = r.proposal && r.proposal.status;
            const title =
              status === "approved"
                ? "已确认执行"
                : status === "rejected"
                  ? "已拒绝"
                  : status === "failed"
                    ? "执行失败"
                    : "已处理";
            wx.showToast({ title: title, icon: "none" });
            this.load();
          })
          .catch((err) => wx.showToast({ title: err.message, icon: "none" }));
      },
    });
  },
});
