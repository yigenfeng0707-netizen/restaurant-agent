/**
 * 门店助手（原生小程序）
 *
 * 环境配置：后端地址统一在 utils/env.js 维护（ENV: dev | staging | prod），改环境不改业务代码。
 * 演示空间为 https://gsym236998-restaurant-agent.ms.show：
 *  - 该域名不属于你账号下的备案域名，微信开发者工具需勾选「不校验合法域名、web-view（业务域名）、TLS 版本以及 HTTPS 证书」
 *  - 正式发布须换成自有已备案域名，并在小程序后台配置 request 合法域名
 * 认证：后端网关会占用 Authorization 头，因此令牌统一走 X-Access-Token
 */
App({
  globalData: {
    storeId: 1,
    storeName: "示例门店",
  },

  onLaunch() {
    const token = wx.getStorageSync("ra_token");
    if (!token) {
      wx.reLaunch({ url: "/pages/login/index" });
    }
  },
});
