const { api } = require("../../utils/api");

Page({
  data: {
    items: [],
    onlyBad: false,
    pending: 0,
    loading: true,
    error: "",
  },

  onShow() {
    this.load();
  },

  load() {
    const storeId = getApp().globalData.storeId;
    this.setData({ loading: true, error: "" });
    api
      .reviews(storeId, this.data.onlyBad)
      .then((res) => {
        const items = (res.items || []).map((r) =>
          Object.assign({}, r, {
            stars: "★".repeat(r.rating) + "☆".repeat(5 - r.rating),
            time: (r.synced_at || "").replace("T", " ").slice(5, 16),
          })
        );
        this.setData({ items: items, pending: res.pending_bad || 0 });
      })
      .catch((err) => this.setData({ error: err.message }))
      .then(() => this.setData({ loading: false }));
  },

  toggleBad() {
    this.setData({ onlyBad: !this.data.onlyBad }, () => this.load());
  },

  reply(e) {
    const id = e.currentTarget.dataset.id;
    wx.showModal({
      title: "回复顾客",
      editable: true,
      placeholderText: "回复内容，顾客可见",
      success: (res) => {
        if (!res.confirm) return;
        const content = (res.content || "").trim();
        if (content.length < 2) {
          wx.showToast({ title: "回复内容过短", icon: "none" });
          return;
        }
        this.handle(id, { action: "reply", content: content });
      },
    });
  },

  ignore(e) {
    this.handle(e.currentTarget.dataset.id, { action: "ignore" });
  },

  handle(id, payload) {
    api
      .reviewReply(id, payload)
      .then((r) => {
        const title =
          payload.action === "ignore"
            ? "已忽略"
            : r.published === false
              ? "已保存（未发布到平台）"
              : "已回复并发布";
        wx.showToast({ title: title, icon: "none" });
        this.load();
      })
      .catch((err) => wx.showToast({ title: err.message, icon: "none" }));
  },
});
