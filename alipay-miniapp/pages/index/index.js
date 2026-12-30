const api = require("../../utils/api.js");

Page({
  data: {
    storeName: "加载中…",
    subTitle: "扫码点餐 · 现点现做",
    notice: "",
    noticeClass: "err",
    categories: [],
    total: "0.00",
    count: 0,
    countText: "未选购菜品",
    showConfirm: false,
    pickup: "dine_in",
    note: "",
    msg: "",
    submitting: false,
  },

  cart: {},

  onLoad() {
    const app = getApp();
    this.storeId = app.globalData.storeId || 1;
    this.tableNo = app.globalData.tableNo || "";
    this.setData({
      subTitle: this.tableNo ? "桌号 " + this.tableNo + " · 扫码点餐" : "扫码点餐 · 现点现做",
    });
    this.loadMenu();
  },

  onShow() {
    // 支付返回后刷新菜品可售状态（如被售罄）
    if (this.loaded) {
      this.loadMenu();
    }
  },

  async loadMenu() {
    try {
      await api.ensureSession(this.storeId, this.tableNo);
      const menu = await api.menu(this.storeId);
      const categories = (menu.categories || []).map((c) => ({
        name: c.name,
        items: c.items.map((it) => {
          const cur = this.cart[it.id];
          return Object.assign({}, it, { qty: cur ? cur.qty : 0 });
        }),
      }));
      this.loaded = true;
      this.setData({
        storeName: menu.store_name || "门店",
        categories: categories,
        notice: menu.is_open ? "" : "门店当前休息中，暂不接单；可先浏览菜单",
        noticeClass: "err",
      });
      this.refreshCart();
    } catch (e) {
      this.setData({
        storeName: "加载失败",
        notice: (e && e.message) || "加载失败",
        noticeClass: "err",
      });
    }
  },

  refreshCart() {
    let total = 0;
    let count = 0;
    const keys = Object.keys(this.cart);
    for (let i = 0; i < keys.length; i++) {
      const cur = this.cart[keys[i]];
      total += Number(cur.item.price) * cur.qty;
      count += cur.qty;
    }
    this.setData({
      total: total.toFixed(2),
      count: count,
      countText: count > 0 ? "已选 " + count + " 件" : "未选购菜品",
    });
  },

  changeQty(id, delta) {
    let item = null;
    for (let i = 0; i < this.data.categories.length; i++) {
      const found = this.data.categories[i].items.find((it) => it.id === id);
      if (found) {
        item = found;
        break;
      }
    }
    if (!item) return;
    const cur = this.cart[id] || { item: item, qty: 0 };
    cur.qty += delta;
    if (cur.qty <= 0) {
      delete this.cart[id];
    } else {
      this.cart[id] = cur;
    }
    const qty = cur.qty > 0 ? cur.qty : 0;
    const updated = this.data.categories.map((cat) => ({
      name: cat.name,
      items: cat.items.map((it) => (it.id === id ? Object.assign({}, it, { qty: qty }) : it)),
    }));
    this.setData({ categories: updated });
    this.refreshCart();
  },

  onPlus(e) {
    this.changeQty(Number(e.currentTarget.dataset.id), 1);
  },

  onMinus(e) {
    this.changeQty(Number(e.currentTarget.dataset.id), -1);
  },

  openConfirm() {
    if (this.data.count <= 0) {
      this.setData({ notice: "请先选择菜品", noticeClass: "err" });
      return;
    }
    if (this.data.notice && this.data.notice.indexOf("休息") >= 0) {
      return;
    }
    this.setData({ showConfirm: true, msg: "" });
  },

  closeConfirm() {
    this.setData({ showConfirm: false });
  },

  noop() {},

  onPickup(e) {
    this.setData({ pickup: e.currentTarget.dataset.v });
  },

  onNote(e) {
    this.setData({ note: (e.detail && e.detail.value) || "" });
  },

  async submitOrder() {
    if (this.data.submitting) return;
    const items = Object.keys(this.cart).map((id) => ({
      id: Number(id),
      quantity: this.cart[id].qty,
    }));
    if (!items.length) return;
    this.setData({ submitting: true, msg: "" });
    try {
      const order = await api.createOrder(this.storeId, {
        items: items,
        note: this.data.note,
        pickup_type: this.data.pickup,
      });
      this.cart = {};
      this.setData({ showConfirm: false, submitting: false });
      my.redirectTo({ url: "/pages/order/order?id=" + order.id });
    } catch (e) {
      this.setData({
        submitting: false,
        msg: (e && e.message) || "下单失败，请重试",
      });
    }
  },
});
