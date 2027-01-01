/**
 * 环境配置（spec 07 P14-W1）：后端地址集中在这里维护。
 *
 * 注意：当前「工具壳 v1.0」（今日速览 / 便签 / 文本统计）不发起任何网络请求；
 * 本站配置供后续恢复点餐版（升级个体工商户主体后）直接复用，切换环境只改 ENV。
 */
const ENVS = {
  dev: "http://127.0.0.1:8000",
  staging: "https://gsym236998-restaurant-agent.ms.show",
  prod: "https://restaurant.opcopcos.cn",
};

const ENV = "staging";

module.exports = {
  ENVS: ENVS,
  ENV: ENV,
  API_BASE: ENVS[ENV],
};
