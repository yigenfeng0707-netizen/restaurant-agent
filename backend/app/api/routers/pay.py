"""支付回调（公开接口，按签名验真，不走登录态）。

- /pay/wechat/notify：微信支付 V3 回调（平台公钥验签 + APIv3 密钥解密资源）；
- /pay/alipay/notify：支付宝异步通知（RSA2 验签，返回纯文本 success）；
- /pay/mock/notify：演示环境手动确认支付（生产 404）。
三者最终都落到 pay_svc.mark_paid（幂等：重复回调只生效一次）。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from app.config import get_settings
from app.core.logging import get_logger

logger = get_logger("app.api.pay")
router = APIRouter(prefix="/pay", tags=["pay"])


@router.post("/wechat/notify", summary="微信支付结果回调")
async def wechat_notify(request: Request) -> JSONResponse:
    from app.service.pay_svc import mark_paid, verify_wechat_notify

    body = await request.body()
    headers = {k.lower(): v for k, v in request.headers.items()}
    try:
        tx = verify_wechat_notify(headers, body)
    except ValueError as exc:
        logger.warning("微信支付回调校验失败", error=str(exc))
        return JSONResponse(status_code=400, content={"code": "FAIL", "message": str(exc)})

    if tx.get("trade_state") != "SUCCESS":
        return JSONResponse(content={"code": "SUCCESS", "message": "非成功状态已忽略"})

    total = None
    if tx.get("amount") and tx["amount"].get("total") is not None:
        total = float(tx["amount"]["total"]) / 100
    try:
        await mark_paid(
            str(tx.get("out_trade_no")),
            transaction_id=tx.get("transaction_id"),
            amount=total,
            channel="wechat",
        )
    except ValueError as exc:
        logger.warning("微信支付回调落库失败", error=str(exc))
        return JSONResponse(status_code=400, content={"code": "FAIL", "message": str(exc)})
    except Exception as exc:
        logger.error("微信支付回调处理异常", error=str(exc))
        return JSONResponse(status_code=500, content={"code": "FAIL", "message": "处理异常"})
    return JSONResponse(content={"code": "SUCCESS", "message": "OK"})


@router.post("/alipay/notify", summary="支付宝异步通知")
async def alipay_notify(request: Request) -> PlainTextResponse:
    from app.service.pay_svc import mark_paid, verify_alipay_notify

    form = {k: str(v) for k, v in (await request.form()).items()}
    try:
        verify_alipay_notify(form)
    except ValueError as exc:
        logger.warning("支付宝回调校验失败", error=str(exc))
        return PlainTextResponse("failure", status_code=400)

    if form.get("trade_status") not in {"TRADE_SUCCESS", "TRADE_FINISHED"}:
        return PlainTextResponse("success")
    try:
        await mark_paid(
            form.get("out_trade_no", ""),
            transaction_id=form.get("trade_no"),
            amount=float(form.get("total_amount") or 0) or None,
            channel="alipay",
        )
    except ValueError as exc:
        logger.warning("支付宝回调落库失败", error=str(exc))
        return PlainTextResponse("failure", status_code=400)
    except Exception as exc:
        logger.error("支付宝回调处理异常", error=str(exc))
        return PlainTextResponse("failure", status_code=500)
    return PlainTextResponse("success")


@router.post("/mock/notify", summary="演示支付确认（非生产）")
async def mock_notify(body: dict) -> dict:
    from app.service.pay_svc import mark_paid

    if get_settings().is_prod:
        raise HTTPException(404, "Not Found")
    out_trade_no = str(body.get("out_trade_no") or "")
    if not out_trade_no:
        raise HTTPException(400, "缺少 out_trade_no")
    try:
        return await mark_paid(out_trade_no, transaction_id="MOCK-NOTIFY", channel="mock")
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
