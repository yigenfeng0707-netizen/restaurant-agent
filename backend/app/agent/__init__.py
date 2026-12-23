"""Agent 编排层（spec 03）：意图识别 + 技能路由 + 六条护栏。

对外入口：
- app.agent.orchestrator.handle(msg, retriever=None)  消费会话队列消息
- app.agent.intent.classify(text, tenant_id, store_id)  混合意图识别
- app.agent.guardrail.engine  护栏引擎（check_in / check_out）
- app.agent.router.pick(intent)  技能路由
- app.agent.fallback.script_bank_reply  话术库直答兜底
"""

from __future__ import annotations

__all__: list[str] = []
