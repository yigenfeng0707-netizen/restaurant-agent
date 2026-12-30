# 顾客端支付宝小程序（扫码点餐）

配合 `restaurant-agent` 后端 `/api/v1/customer/*` 使用的支付宝小程序工程，
可在「支付宝开放平台 → 小程序 → 开发者工具」直接导入本目录。

> 已在支付宝开放平台创建小程序：**餐饮门店智能体**，AppID `2021007140619094`。
> 接口加签（密钥模式 RSA2）已完成，应用私钥/支付宝公钥保存在本地 `.alipay-keys/`（已 gitignore），
> 用 `python scripts/apply_alipay_env.py` 写入 `backend/.env`。
> 待办：服务器域名白名单（需同意扫描协议）、小程序信息与类目、备案、隐私政策。

## 功能

1. 扫码/带参进入：`store_id`、`table_no` 可由启动参数带入（默认 `store_id=1`）
2. 登录：`my.getAuthCode({scopes: 'auth_base'})` → `POST /api/v1/customer/alipay/session`
   （服务端用 `alipay.system.oauth.token` 换 `user_id` 并写入顾客会话），失败自动回落匿名扫码会话
3. 菜单与购物车：公开菜单（仅在售）→ 加减菜品 → 堂食/打包 + 备注 → 提交订单
4. 支付：`POST /api/v1/customer/orders/{id}/payment {channel:"alipay"}`
   - `RA_ALIPAY_PAY_MODE=mini`：服务端调 `alipay.trade.create`（buyer_id = 支付宝 user_id）返回 `trade_no`，
     小程序端用 `my.tradePay({tradeNO})` 拉起支付宝收银台
   - 支付完成后调用 `POST /api/v1/customer/orders/{id}/payment/confirm` 主动查单兜底
   - 未配置商户凭据（非生产）：自动降级 mock 模拟支付，便于联调
5. 订单状态 5 秒轮询（已下单/已支付/制作中/已完成）

## 支付宝开放平台配置步骤

1. **创建小程序**：支付宝开放平台（open.alipay.com）→ 控制台 → 我的小程序 → 创建
   （主体需为企业/个体工商户；餐饮点餐类目需按平台要求提交资质）
2. **获取 APPID**：小程序详情页复制 APPID → 后端环境变量 `RA_ALIPAY_APP_ID`
3. **配置密钥**：
   - 生成 RSA2 应用密钥对（支付宝开放平台 → 开发设置 → 接口加签方式 → 公钥模式）
   - 上传应用公钥，下载「支付宝公钥」
   - 后端注入：`RA_ALIPAY_PRIVATE_KEY`（应用私钥 PEM）、`RA_ALIPAY_PUBLIC_KEY`（支付宝公钥 PEM）
4. **签约产品**：小程序详情 → 产品绑定 → 开通「小程序支付」（依赖商户号/企业资质）
5. **服务器域名白名单**：小程序后台 → 开发设置 → 服务器域名 → 添加后端 HTTPS 域名
   （`app.js` 里的 `baseUrl` 需同步改成该域名；演示域名 `*.ms.show` 仅用于内部联调）
6. **支付回调**：`RA_ALIPAY_NOTIFY_URL=https://<你的域名>/api/v1/pay/alipay/notify`（公网可达 HTTPS）
7. **后端模式**：`RA_ALIPAY_PAY_MODE=mini`
8. **导入工程**：支付宝小程序开发者工具 → 导入项目 → 选择本目录 → 填入 APPID
   （本地调试可在开发者工具里关闭域名校验；真机预览请确保域名已备案且在白名单内）

## 联调检查（不依赖真实商户）

- 本地/演示环境不配置支付宝凭据时：`/customer/alipay/session` 返回 mock user_id，
  `/payment` 降级 mock，`/pay` 模拟支付成功并自动打小票
- 单测覆盖：`backend/tests/unit/test_payment_channels.py`
  - `alipay.system.oauth.token` → session → `alipay.trade.create` → `trade_no`
  - `alipay.trade.query` 主动查单 → `TRADE_SUCCESS` → 订单置 paid + 幂等审计
  - `my.tradePay` 需在支付宝环境下真机/模拟器验证

## 与 H5 顾客端的关系

- H5（`/customer/`）继续可用：默认先走微信支付（Native 模式展示二维码 / JSAPI 拉起），
  未配置微信时自动回落支付宝（当面付出码 / 电脑网站支付收银台）
- 支付宝小程序只负责「支付宝环境内的点餐 + 支付宝支付」，两条前端共用同一套后端订单与支付单模型
