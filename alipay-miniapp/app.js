App({
  globalData: {
    // 后端地址：演示空间可直接联调；正式上线必须换成自有已备案的 HTTPS 域名
    // （并在支付宝开放平台「服务器域名白名单」里加入该域名）
    baseUrl: "https://gsym236998-restaurant-agent.ms.show",
    storeId: 1,
    tableNo: "",
  },

  onLaunch(options) {
    const query = (options && options.query) || {};
    if (query.store_id) {
      this.globalData.storeId = Number(query.store_id) || 1;
    }
    if (query.table_no) {
      this.globalData.tableNo = decodeURIComponent(query.table_no);
    }
  },
});
