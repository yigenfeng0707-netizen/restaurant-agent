const { api } = require("../../utils/api");

function fmt(ts) {
  if (!ts) return "";
  return String(ts).replace("T", " ").slice(0, 16);
}

Page({
  data: {
    storeName: "示例门店",
    items: [],
    page: 1,
    hasMore: false,
    loading: true,
    error: "",
  },

  onShow() {
    this.setData({ storeName: getApp().globalData.storeName });
    this.reload();
  },

  reload() {
    this.setData({ loading: true, error: "" });
    const storeId = getApp().globalData.storeId;

    api
      .messages(storeId, 1)
      .then((res) => {
        const items = (res.items || []).map((m) =>
          Object.assign({}, m, { time: fmt(m.created_at) })
        );
        this.setData({ items: items, page: 1, hasMore: items.length >= 20 });
      })
      .catch((err) => this.setData({ error: err.message }))
      .then(() => this.setData({ loading: false }));
  },

  more() {
    const next = this.data.page + 1;
    const storeId = getApp().globalData.storeId;
    this.setData({ loading: true, error: "" });

    api
      .messages(storeId, next)
      .then((res) => {
        const more = (res.items || []).map((m) => Object.assign({}, m, { time: fmt(m.created_at) }));
        const items = this.data.items.concat(more);
        this.setData({ items: items, page: next, hasMore: more.length >= 20 });
      })
      .catch((err) => this.setData({ error: err.message }))
      .then(() => this.setData({ loading: false }));
  },
});
