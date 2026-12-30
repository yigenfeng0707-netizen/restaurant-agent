const api = require("../../utils/api.js");

const STEP_INDEX = { placed: 0, paid: 1, cooking: 2, delivered: 3, completed: 3 };

Page({
  data: {
    orderNo: "—",
    loading: true,
    order: null,
    items: [],
    stepDone: [true, false, false, false],
    notice: "",
    noticeClass: "ok",
    paying: false,
  },

  onLoad(query) {
    const app = getApp();
    this.storeId = app.globalData.storeId || 1;
    this.orderId = Number((query && query.id) || 0);
    if (!this.orderId) {
      this.setData({ loading: false, notice: "缺少订单号", noticeClass: "err" });
      return;
    }
    this.refresh();
    this.timer = setInterval(() => {
      const order = this.data.order;
      if (!order || order.status === "placed") {
        this.refresh(true);
      }
    }, 5000);
  },

  onUnload() {
    if (this.timer) clearInterval(this.timer);
  },

  async refresh(silent) {
    try {
      const order = await api.getOrder(this.storeId, this.orderId);
      const idx = STEP_INDEX[order.status];
      const stepDone = [false, false, false, false].map((_, i) => i <= (idx || 0));
      this.setData({
        loading: false,
        order: order,
        orderNo: order.order_no || String(order.id),
        items: order.items || [],
        stepDone: stepDone,
      });
      if (!silent) {
        if (order.status === "placed") {
          this.setData({ notice: "订单已提交，请完成支付后开始备餐", noticeClass: "ok" });
        } else {
          this.setData({ notice: "已支付，商家备餐中", noticeClass: "ok" });
        }
      }
    } catch (e) {
      this.setData({
        loading: false,
        notice: (e && e.message) || "订单加载失败",
        noticeClass: "err",
      });
    }
  },

  async onPay() {
    if (this.data.paying) return;
    this.setData({ paying: true, notice: "" });
    try {
      const p = await api.pay(this.storeId, this.orderId, "alipay");
      if (p.status === "paid") {
        this.setData({ paying: false, notice: "订单已支付", noticeClass: "ok" });
        await this.refresh();
        return;
      }
      if (p.mock) {
        // 未配置支付宝商户凭据时的演示支付（服务端同样落支付单 + 自动打小票）
        await api.mockPay(this.storeId, this.orderId);
        this.setData({ paying: false, notice: "支付成功（演示环境为模拟支付）", noticeClass: "ok" });
        await this.refresh();
        return;
      }
      if (p.trade_no) {
        my.tradePay({
          tradeNO: p.trade_no,
          success: (res) => {
            const code = res && res.resultCode;
            if (code === "9000") {
              this.setData({ notice: "支付成功，正在确认订单状态…", noticeClass: "ok" });
              this.confirmAndRefresh();
            } else if (code === "8000") {
              this.setData({ paying: false, notice: "支付处理中，请稍候查看订单状态", noticeClass: "ok" });
            } else {
              this.setData({
                paying: false,
                notice: "支付未完成（" + (code || "未知") + "）",
                noticeClass: "err",
              });
            }
          },
          fail: (err) => {
            this.setData({
              paying: false,
              notice: "拉起支付宝支付失败：" + ((err && err.errorMessage) || "未知错误"),
              noticeClass: "err",
            });
          },
        });
        return;
      }
      if (p.qr_code || p.qr_data_uri) {
        this.setData({
          paying: false,
          notice: "当前商户未开启小程序支付（RA_ALIPAY_PAY_MODE=mini），请改用 H5 页面扫码支付",
          noticeClass: "err",
        });
        return;
      }
      this.setData({ paying: false, notice: "支付参数异常，请稍后重试", noticeClass: "err" });
    } catch (e) {
      this.setData({
        paying: false,
        notice: (e && e.message) || "发起支付失败",
        noticeClass: "err",
      });
    }
  },

  async onConfirmTap() {
    await this.confirmAndRefresh();
  },

  async confirmAndRefresh() {
    try {
      const r = await api.confirmPayment(this.storeId, this.orderId);
      if (r.status === "paid") {
        this.setData({ notice: "支付成功，商家备餐中", noticeClass: "ok" });
      } else {
        this.setData({ notice: "尚未收到支付结果，请稍候再试", noticeClass: "ok" });
      }
    } catch (e) {
      this.setData({ notice: (e && e.message) || "查单失败", noticeClass: "err" });
    }
    this.setData({ paying: false });
    await this.refresh(true);
  },
});
