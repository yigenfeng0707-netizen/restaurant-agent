/**
 * 环境配置（spec 07 P14-W1）：切换后端环境只改这里的 ENV，不改业务代码。
 *
 * - dev     ：本地 uvicorn（微信开发者工具勾选「不校验合法域名」）
 * - staging ：ModelScope 演示空间
 * - prod    ：自有已备案域名（需在小程序后台配置 request 合法域名）
 */
const ENVS = {
  dev: "http://127.0.0.1:8000",
  staging: "https://gsym236998-restaurant-agent.ms.show",
  prod: "https://restaurant.opcopcos.cn",
};

// 当前环境：dev | staging | prod（发布前改成 prod）
const ENV = "staging";

module.exports = {
  ENVS: ENVS,
  ENV: ENV,
  API_BASE: ENVS[ENV],
};
