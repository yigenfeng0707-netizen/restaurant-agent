const { api } = require("../../utils/api");

Page({
  data: {
    storeName: "示例门店",
    date: "",
    text: "",
    note: "",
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
        this.setData({ date: res.date || "", note: res.note || "", text: text });
      })
      .catch((err) => this.setData({ error: err.message }))
      .then(() => this.setData({ loading: false }));
  },
});
