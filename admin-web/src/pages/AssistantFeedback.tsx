import { useState } from "react";
import { client, unwrap } from "../api/client";
import type { FeedbackSummary } from "../api/types";
import { Kpi } from "../components/Charts";
import { Table } from "../components/Table";
import { useAsync } from "../hooks/useAsync";

const REASON_LABEL: Record<string, string> = {
  wrong_data: "数据错误",
  wrong_action: "动作有误",
  not_helpful: "没有帮助",
  too_long: "回复太长",
  other: "其他",
};

function pct(v: number | null): string {
  return v == null ? "—" : `${Math.round(v * 100)}%`;
}

export function AssistantFeedback() {
  const [storeId, setStoreId] = useState("1");
  const [days, setDays] = useState("7");
  const data = useAsync(
    () =>
      unwrap<FeedbackSummary>(
        client.GET("/api/v1/admin/assistant/feedback/summary", {
          params: { query: { store_id: Number(storeId) || 1, days: Number(days) || 7 } },
        }),
      ),
    [storeId, days],
  );

  const d = data.data;

  return (
    <>
      <h2>助手反馈汇总</h2>
      <div className="card">
        <div className="row">
          <div>
            <label htmlFor="af-store">门店 ID</label>
            <input
              id="af-store"
              type="number"
              value={storeId}
              onChange={(e) => setStoreId(e.target.value)}
            />
          </div>
          <div>
            <label htmlFor="af-days">统计窗口</label>
            <select id="af-days" value={days} onChange={(e) => setDays(e.target.value)}>
              <option value="7">近 7 天</option>
              <option value="30">近 30 天</option>
              <option value="90">近 90 天</option>
            </select>
          </div>
          <div className="shrink">
            <button onClick={() => data.reload()}>刷新</button>
          </div>
          <div className="note">
            来源：小程序「助手」回复的 👍/👎；点踩难例可人工归因后补入 backend/evals/cases.yaml
          </div>
        </div>
      </div>

      {data.loading && <div className="card empty">加载中…</div>}
      {!data.loading && data.error && <div className="card empty">{data.error}</div>}
      {!data.loading && d && (
        <>
          <div className="card kpi-row">
            <Kpi label="反馈总数" value={d.total} extra={`近 ${d.days} 天`} />
            <Kpi label="好评" value={d.up} />
            <Kpi label="差评" value={d.down} />
            <Kpi label="满意度" value={pct(d.satisfaction_rate)} extra={`${d.up}/${d.total}`} />
          </div>

          <div className="card">
            <h3>按技能拆分</h3>
            <Table
              rows={d.by_skill}
              rowKey={(r) => r.key}
              empty="暂无反馈"
              columns={[
                { key: "key", title: "技能", render: (r) => <span className="tag">{r.key}</span> },
                { key: "total", title: "反馈数" },
                { key: "up", title: "好评" },
                { key: "down", title: "差评" },
                {
                  key: "satisfaction_rate",
                  title: "满意度",
                  render: (r) => pct(r.satisfaction_rate),
                },
              ]}
            />
          </div>

          <div className="card">
            <h3>按意图拆分</h3>
            <Table
              rows={d.by_intent}
              rowKey={(r) => r.key}
              empty="暂无反馈"
              columns={[
                { key: "key", title: "意图", render: (r) => <span className="tag">{r.key}</span> },
                { key: "total", title: "反馈数" },
                { key: "up", title: "好评" },
                { key: "down", title: "差评" },
                {
                  key: "satisfaction_rate",
                  title: "满意度",
                  render: (r) => pct(r.satisfaction_rate),
                },
              ]}
            />
          </div>

          <div className="card">
            <h3>点踩难例（回流评测集）</h3>
            <Table
              rows={d.hard_cases}
              rowKey={(r) => r.id}
              empty="暂无点踩反馈"
              columns={[
                { key: "text", title: "用户问题", render: (r) => r.text || "—" },
                { key: "reply", title: "助手回复", render: (r) => r.reply || "—" },
                {
                  key: "skill",
                  title: "技能",
                  render: (r) => <span className="tag">{r.skill || "unknown"}</span>,
                },
                {
                  key: "reason",
                  title: "原因",
                  render: (r) => REASON_LABEL[r.reason] ?? (r.reason || "其他"),
                },
                { key: "created_at", title: "时间" },
              ]}
            />
          </div>
        </>
      )}
    </>
  );
}
