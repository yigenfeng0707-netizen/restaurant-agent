const { api } = require("../../utils/api");

const ACTIONS = {
  placed: [{ key: "accept", label: "接单" }, { key: "cancel", label: "退单" }],
  paid: [{ key: "accept", label: "接单" }, { key: "cancel", label: "退单" }],
  cooking: [
    { key: "ready", label: "出餐" },
    { key: "complete", label: "完成" },
    { key: "cancel", label: "退单" },
  ],
  delivered: [{ key: "complete", label: "完成" }],
};

function fmt(ts) {
  return ts ? String(ts).replace("T", " ").slice(5, 16) : "";
}

Page({
  data: {
    items: [],
    pending: 0,
    filter: "",
    filters: [
      { value: "", label: "全部" },
      { value: "placed", label: "待接单" },
      { value: "cooking", label: "制作中" },
      { value: "delivered", label: "待取餐" },
    ],
    storeOpen: true,
    loading: true,
    error: "",
    hint: "",
  },

  onShow() {
    this.load();
    this.loadStore();
  },

  load() {
    const storeId = getApp().globalData.storeId;
    this.setData({ loading: true, error: "" });
    api
      .orders(storeId, this.data.filter)
      .then((res) => {
        const items = (res.items || []).map((o) =>
          Object.assign({}, o, { time: fmt(o.placed_at), actions: ACTIONS[o.status] || [] })
        );
        this.setData({ items: items, pending: res.pending_total || 0 });
      })
      .catch((err) => this.setData({ error: err.message }))
      .then(() => this.setData({ loading: false }));
  },

  loadStore() {
    api
      .storeStatus(getApp().globalData.storeId)
      .then((s) => this.setData({ storeOpen: !!s.is_open }))
      .catch(() => {});
  },

  pick(e) {
    this.setData({ filter: e.currentTarget.dataset.v }, () => this.load());
  },

  goReviews() {
    wx.navigateTo({ url: "/pages/reviews/index" });
  },

  goProposals() {
    wx.navigateTo({ url: "/pages/proposals/index" });
  },

  doAction(e) {
    const id = e.currentTarget.dataset.id;
    const action = e.currentTarget.dataset.action;
    if (action === "cancel") {
      // 退单为资金敏感操作：二次确认后再提交 confirm=true
      wx.showModal({
        title: "确认退单",
        content: "退单不可撤销，将触发退款流程。",
        confirmText: "退单",
        confirmColor: "#d64545",
        success: (res) => {
          if (res.confirm) this.runAction(id, action);
        },
      });
      return;
    }
    this.runAction(id, action);
  },

  runAction(id, action) {
    api
      .transition(id, action, action === "cancel")
      .then((r) => {
        this.setData({ hint: "订单 #" + id + " 已" + r.status_label });
        this.load();
        setTimeout(() => this.setData({ hint: "" }), 2000);
      })
      .catch((err) => this.setData({ error: err.message }));
  },

  toggleStore() {
    const next = this.data.storeOpen ? "closed" : "open";
    api
      .setStoreStatus(getApp().globalData.storeId, next)
      .then(() => {
        this.setData({ storeOpen: next === "open", hint: next === "open" ? "已恢复营业" : "已打烊" });
        setTimeout(() => this.setData({ hint: "" }), 2000);
      })
      .catch((err) => this.setData({ error: err.message }));
  },
});
