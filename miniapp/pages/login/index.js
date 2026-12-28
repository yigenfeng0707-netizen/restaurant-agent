const { api } = require("../../utils/api");

Page({
  data: {
    code: "demo",
    wxCode: "",
    loading: false,
    error: "",
  },

  onLoad() {
    if (wx.getStorageSync("ra_token")) {
      wx.switchTab({ url: "/pages/orders/index" });
      return;
    }
    // 正式环境用 wx.login 拿 code；游客 appid 下会失败，回退演示 code
    wx.login({
      success: (res) => {
        if (res.code) this.setData({ wxCode: res.code });
      },
    });
  },

  onInput(e) {
    this.setData({ code: e.detail.value });
  },

  submit() {
    const code = (this.data.wxCode || this.data.code || "").trim();
    if (!code) {
      this.setData({ error: "请填写登录码" });
      return;
    }
    this.setData({ loading: true, error: "" });

    api
      .login(code)
      .then((res) => {
        wx.setStorageSync("ra_token", res.access_token);
        const store = (res.stores && res.stores[0]) || { store_id: 1, name: "示例门店" };
        const app = getApp();
        app.globalData.storeId = store.store_id;
        app.globalData.storeName = store.name;
        wx.switchTab({ url: "/pages/orders/index" });
      })
      .catch((err) => {
        this.setData({ error: err.message });
      })
      .then(() => {
        this.setData({ loading: false });
      });
  },
});
