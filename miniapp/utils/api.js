/**
 * 请求封装
 * - BASE：后端地址，统一从 utils/env.js 读取（环境切换只改 env.js 的 ENV）
 * - 令牌走 X-Access-Token：演示空间网关会注入自己的 Authorization 头，用它会 403
 */
const env = require("./env.js");
const BASE = env.API_BASE;

function request(path, options) {
  const opts = options || {};
  const token = wx.getStorageSync("ra_token");
  const header = { "Content-Type": "application/json" };
  if (token) header["X-Access-Token"] = token;

  return new Promise(function (resolve, reject) {
    wx.request({
      url: BASE + path,
      method: opts.method || "GET",
      data: opts.data || {},
      header: header,
      success: function (res) {
        if (res.statusCode === 401) {
          wx.removeStorageSync("ra_token");
          wx.reLaunch({ url: "/pages/login/index" });
          reject(new Error("登录已过期，请重新登录"));
          return;
        }
        if (res.statusCode >= 400) {
          const d = res.data || {};
          reject(new Error(d.detail || d.message || "请求失败（" + res.statusCode + "）"));
          return;
        }
        resolve(res.data);
      },
      fail: function (err) {
        reject(new Error((err && err.errMsg) || "网络异常"));
      },
    });
  });
}

const api = {
  login: function (code) {
    return request("/api/v1/miniapp/auth/login", { method: "POST", data: { code: code } });
  },
  dashboard: function (storeId, date) {
    return request("/api/v1/miniapp/dashboard?store_id=" + storeId + (date ? "&d=" + date : ""));
  },
  brief: function (storeId, date) {
    return request("/api/v1/miniapp/brief?store_id=" + storeId + (date ? "&d=" + date : ""));
  },
  forecast: function (storeId, date) {
    return request("/api/v1/miniapp/forecast?store_id=" + storeId + (date ? "&d=" + date : ""));
  },
  forecastFeedback: function (forecastId, adopted, actualQty) {
    return request("/api/v1/miniapp/forecast/feedback", {
      method: "POST",
      data: { forecast_id: forecastId, adopted: adopted, actual_qty: actualQty },
    });
  },
  createPurchaseOrder: function (storeId, date) {
    return request("/api/v1/miniapp/forecast/purchase-order", {
      method: "POST",
      data: { store_id: storeId, date: date || "" },
    });
  },
  assistantChat: function (storeId, text) {
    return request("/api/v1/miniapp/assistant/chat", {
      method: "POST",
      data: { store_id: storeId, text: text },
    });
  },
  assistantFeedback: function (payload) {
    return request("/api/v1/miniapp/assistant/feedback", {
      method: "POST",
      data: payload,
    });
  },
  messages: function (storeId, page) {
    return request("/api/v1/miniapp/messages?store_id=" + storeId + "&page=" + (page || 1));
  },
  orders: function (storeId, status) {
    return request(
      "/api/v1/miniapp/orders?store_id=" + storeId + (status ? "&status=" + status : "")
    );
  },
  transition: function (orderId, action, confirm) {
    return request("/api/v1/miniapp/orders/" + orderId + "/transition", {
      method: "POST",
      data: confirm ? { action: action, confirm: true } : { action: action },
    });
  },
  menu: function (storeId) {
    return request("/api/v1/miniapp/menu?store_id=" + storeId);
  },
  menuAvailability: function (itemId, available) {
    return request("/api/v1/miniapp/menu/" + itemId + "/availability", {
      method: "POST",
      data: { available: available },
    });
  },
  storeStatus: function (storeId) {
    return request("/api/v1/miniapp/store/status?store_id=" + storeId);
  },
  setStoreStatus: function (storeId, status) {
    return request("/api/v1/miniapp/store/status?store_id=" + storeId, {
      method: "POST",
      data: { status: status },
    });
  },
  insights: function (storeId, days) {
    return request("/api/v1/miniapp/insights?store_id=" + storeId + "&days=" + (days || 7));
  },
  reviews: function (storeId, onlyBad) {
    return request(
      "/api/v1/miniapp/reviews?store_id=" + storeId + (onlyBad ? "&only_bad=true" : "")
    );
  },
  reviewReply: function (reviewId, payload) {
    return request("/api/v1/miniapp/reviews/" + reviewId + "/reply", {
      method: "POST",
      data: payload,
    });
  },
  proposals: function (storeId, status) {
    return request(
      "/api/v1/miniapp/proposals?store_id=" + storeId + (status ? "&status=" + status : "")
    );
  },
  decideProposal: function (proposalId, approve, storeId) {
    return request("/api/v1/miniapp/proposals/" + proposalId + "/decide", {
      method: "POST",
      data: { approve: approve, confirm: approve === true, store_id: storeId },
    });
  },
};

module.exports = { api: api, BASE: BASE, request: request };
