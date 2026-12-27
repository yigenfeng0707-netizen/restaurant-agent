const { api } = require("../../utils/api");

Page({
  data: {
    storeName: "示例门店",
    items: [],
    hitRate: null,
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
        this.setData({ items: items, hitRate: res.history_hit_rate });
      })
      .catch((err) => this.setData({ error: err.message }))
      .then(() => this.setData({ loading: false }));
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
