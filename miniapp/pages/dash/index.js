const { api } = require("../../utils/api");

Page({
  data: {
    storeName: "示例门店",
    date: "",
    data: {},
    note: "",
    loading: true,
    error: "",
  },

  onShow() {
    const app = getApp();
    this.setData({ storeName: app.globalData.storeName });
    this.reload();
  },

  reload() {
    const storeId = getApp().globalData.storeId;
    this.setData({ loading: true, error: "" });

    api
      .dashboard(storeId)
      .then((res) => {
        this.setData({
          date: res.date || "",
          note: res.note || "",
          data: res.note ? {} : res,
        });
        wx.setNavigationBarTitle({ title: res.date ? "看板 · " + res.date : "看板" });
      })
      .catch((err) => this.setData({ error: err.message }))
      .then(() => this.setData({ loading: false }));
  },
});
