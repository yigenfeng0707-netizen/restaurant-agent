/**
 * 支付宝小程序网络封装（my.request）。
 * - BASE 取 app.globalData.baseUrl（正式上线须为自有已备案 HTTPS 域名，
 *   并在支付宝开放平台「服务器域名白名单」中配置）
 * - 令牌走 X-Access-Token，避免与网关 Authorization 冲突
 */
const TOKEN_PREFIX = "ra_customer_token_";

function baseUrl() {
  return getApp().globalData.baseUrl;
}

function tokenKey(storeId) {
  return TOKEN_PREFIX + storeId;
}

function getToken(storeId) {
  const res = my.getStorageSync({ key: tokenKey(storeId) });
  return (res && res.data) || "";
}

function setToken(storeId, token) {
  my.setStorageSync({ key: tokenKey(storeId), data: token });
}

function clearToken(storeId) {
  my.removeStorageSync({ key: tokenKey(storeId) });
}

function request(path, options) {
  const opts = options || {};
  const token = opts.token || "";
  const headers = Object.assign({ "Content-Type": "application/json" }, opts.headers || {});
  if (token) {
    headers["X-Access-Token"] = token;
  }
  return new Promise((resolve, reject) => {
    my.request({
      url: baseUrl() + "/api/v1/customer" + path,
      method: opts.method || "GET",
      data: opts.data || {},
      headers: headers,
      dataType: "json",
      success(res) {
        const status = res.status || res.statusCode || 0;
        const data = res.data || {};
        if (status === 401) {
          reject(new Error("会话已过期，请重新进入"));
          return;
        }
        if (status >= 400) {
          reject(new Error(data.detail || data.message || "请求失败（" + status + "）"));
          return;
        }
        resolve(data);
      },
      fail(err) {
        reject(new Error((err && err.errorMessage) || "网络异常"));
      },
    });
  });
}

/** 建立顾客会话：优先支付宝小程序授权登录（authCode → user_id），失败回落匿名扫码会话 */
function ensureSession(storeId, tableNo) {
  const cached = getToken(storeId);
  if (cached) {
    return Promise.resolve(cached);
  }
  return new Promise((resolve, reject) => {
    my.getAuthCode({
      scopes: "auth_base",
      success(res) {
        request("/alipay/session", {
          method: "POST",
          data: {
            store_id: storeId,
            table_no: tableNo || "",
            auth_code: res.authCode,
          },
        })
          .then((data) => {
            setToken(storeId, data.access_token);
            resolve(data.access_token);
          })
          .catch(() => {
            anonymousSession(storeId, tableNo).then(resolve).catch(reject);
          });
      },
      fail() {
        anonymousSession(storeId, tableNo).then(resolve).catch(reject);
      },
    });
  });
}

function anonymousSession(storeId, tableNo) {
  return request("/session", {
    method: "POST",
    data: { store_id: storeId, table_no: tableNo || "" },
  }).then((data) => {
    setToken(storeId, data.access_token);
    return data.access_token;
  });
}

function authed(storeId, path, options) {
  const token = getToken(storeId);
  return request(path, Object.assign({}, options || {}, { token: token }));
}

const api = {
  ensureSession,
  clearToken,
  menu(storeId) {
    return request("/menu?store_id=" + storeId, { method: "GET" });
  },
  createOrder(storeId, payload) {
    return authed(storeId, "/orders", { method: "POST", data: payload });
  },
  getOrder(storeId, orderId) {
    return authed(storeId, "/orders/" + orderId, { method: "GET" });
  },
  pay(storeId, orderId, channel) {
    return authed(storeId, "/orders/" + orderId + "/payment", {
      method: "POST",
      data: { channel: channel || "alipay" },
    });
  },
  mockPay(storeId, orderId) {
    return authed(storeId, "/orders/" + orderId + "/pay", { method: "POST", data: {} });
  },
  confirmPayment(storeId, orderId) {
    return authed(storeId, "/orders/" + orderId + "/payment/confirm", {
      method: "POST",
      data: {},
    });
  },
};

module.exports = api;
