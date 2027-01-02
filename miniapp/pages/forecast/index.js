const { api } = require("../../utils/api");

Page({
  data: {
    storeName: "示例门店",
    items: [],
    hitRate: null,
    suggestDate: "",
    creating: false,
    loading: true,
    error: "",
  },

  onShow() {
    this.setData({ storeName: getApp().globalData.storeName });
    this.reload();
  },

  reload() {
    const storeId = getApp().globalData.storeId;
    this.setData({ loading: true, error: "" });

    api
      .forecast(storeId)
      .then((res) => {
        const items = (res.items || []).map((it) => Object.assign({ done: false }, it));
        this.setData({ items: items, hitRate: res.history_hit_rate, suggestDate: res.date || "" });
      })
      .catch((err) => this.setData({ error: err.message }))
      .then(() => this.setData({ loading: false }));
  },

  toPurchaseOrder() {
    const storeId = getApp().globalData.storeId;
    const count = this.data.items.length;
    wx.showModal({
      title: "转采购单提案",
      content: "将把 " + this.data.suggestDate + " 的 " + count + " 项备货建议生成采购单提案，需在「提案」页确认后生效。是否继续？",
      confirmText: "生成提案",
      success: (res) => {
        if (!res.confirm) return;
        this.setData({ creating: true });
        api
          .createPurchaseOrder(storeId, this.data.suggestDate)
          .then((r) => {
            wx.showToast({ title: "已生成提案 #" + r.proposal.id, icon: "none" });
            setTimeout(() => wx.navigateTo({ url: "/pages/proposals/index" }), 600);
          })
          .catch((err) => wx.showToast({ title: err.message, icon: "none" }))
          .then(() => this.setData({ creating: false }));
      },
    });
  },

  feedback(e, adopted) {
    const id = Number(e.currentTarget.dataset.id);
    api
      .forecastFeedback(id, adopted)
      .then(() => {
        const items = this.data.items.map((it) =>
          it.id === id ? Object.assign({}, it, { done: true }) : it
        );
        this.setData({ items: items });
        wx.showToast({ title: adopted ? "已采纳" : "已标记不采纳", icon: "none" });
      })
      .catch((err) => wx.showToast({ title: err.message, icon: "none" }));
  },

  adopt(e) {
    this.feedback(e, true);
  },

  reject(e) {
    this.feedback(e, false);
  },
});
