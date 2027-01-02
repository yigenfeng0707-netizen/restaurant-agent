const { api } = require("../../utils/api");

const PRIORITY_LABEL = { high: "优先", medium: "建议", low: "参考" };
const PRIORITY_CLASS = { high: "bad", medium: "", low: "ok" };

Page({
  data: {
    storeName: "示例门店",
    date: "",
    text: "",
    note: "",
    cards: [],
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
      .brief(storeId)
      .then((res) => {
        const text = res.content_text || (res.content ? JSON.stringify(res.content, null, 2) : "");
        const cards = (res.action_cards || []).map((c) =>
          Object.assign({}, c, {
            priorityLabel: PRIORITY_LABEL[c.priority] || "建议",
            priorityClass: PRIORITY_CLASS[c.priority] || "",
          })
        );
        this.setData({ date: res.date || "", note: res.note || "", text: text, cards: cards });
      })
      .catch((err) => this.setData({ error: err.message }))
      .then(() => this.setData({ loading: false }));
  },

  goAssistant() {
    wx.navigateTo({ url: "/pages/assistant/index" });
  },

  onCard(e) {
    const card = this.data.cards[Number(e.currentTarget.dataset.i)];
    if (!card) return;
    if (card.type === "restock_purchase") {
      const storeId = getApp().globalData.storeId;
      api
        .createPurchaseOrder(storeId, (card.payload || {}).date || "")
        .then((r) => {
          wx.showToast({ title: "已生成提案 #" + r.proposal.id, icon: "none" });
          setTimeout(() => wx.navigateTo({ url: "/pages/proposals/index" }), 600);
        })
        .catch((err) => wx.showToast({ title: err.message, icon: "none" }));
      return;
    }
    if (card.target === "reviews") {
      wx.navigateTo({ url: "/pages/reviews/index" });
      return;
    }
    if (card.target === "forecast") {
      wx.switchTab({ url: "/pages/forecast/index" });
      return;
    }
    wx.switchTab({ url: "/pages/dash/index" });
  },
});
