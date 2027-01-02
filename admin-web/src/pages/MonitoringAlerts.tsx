import { useState } from "react";
import { client, unwrap } from "../api/client";
import type { AlertEvaluateResp, AlertItem, AlertListResp } from "../api/types";
import { Kpi } from "../components/Charts";
import { Msg } from "../components/Msg";
import { Table } from "../components/Table";
import { useAsync } from "../hooks/useAsync";

const LEVEL_LABEL: Record<string, string> = { critical: "严重", warn: "警告", info: "提示" };
const STATUS_LABEL: Record<string, string> = { open: "未处理", ack: "已确认", resolved: "已恢复" };
const SOURCE_LABEL: Record<string, string> = {
  metrics: "指标",
  scheduler: "调度",
  sync: "同步",
  feedback: "反馈",
  guardrail: "护栏",
  queue: "队列",
  quota: "配额",
  monitor: "监控",
};

function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export function MonitoringAlerts() {
  const [status, setStatus] = useState("all");
  const [msg, setMsg] = useState({ text: "", ok: false });
  const [busy, setBusy] = useState("");

  const data = useAsync(
    () =>
      unwrap<AlertListResp>(
        client.GET("/api/v1/admin/alerts", {
          params: {
            query: {
              ...(status !== "all"
                ? { status: status as "open" | "ack" | "resolved" }
                : {}),
              limit: 50,
            },
          },
        }),
      ),
    [status],
  );

  async function ack(a: AlertItem) {
    setBusy(`ack-${a.id}`);
    try {
      await unwrap<unknown>(
        client.POST("/api/v1/admin/alerts/{alert_id}/ack", {
          params: { path: { alert_id: a.id } },
        }),
      );
      setMsg({ text: `已确认告警 #${a.id}，并写入审计日志`, ok: true });
      data.reload();
    } catch (e) {
      setMsg({ text: errText(e), ok: false });
    } finally {
      setBusy("");
    }
  }

  async function evaluate() {
    setBusy("evaluate");
    try {
      const res = await unwrap<AlertEvaluateResp>(
        client.POST("/api/v1/admin/alerts/evaluate"),
      );
      setMsg({
        text: `评估完成：触发 ${res.fired.length} 项，恢复 ${res.resolved.length} 项`,
        ok: true,
      });
      data.reload();
    } catch (e) {
      setMsg({ text: errText(e), ok: false });
    } finally {
      setBusy("");
    }
  }

  const d = data.data;

  return (
    <>
      <h2>监控告警</h2>
      <div className="card">
        <div className="row">
          <div>
            <label htmlFor="al-status">状态</label>
            <select id="al-status" value={status} onChange={(e) => setStatus(e.target.value)}>
              <option value="all">全部</option>
              <option value="open">未处理</option>
              <option value="ack">已确认</option>
              <option value="resolved">已恢复</option>
            </select>
          </div>
          <div className="shrink">
            <button className="ghost" onClick={() => data.reload()}>
              刷新
            </button>
          </div>
          <div className="shrink">
            <button disabled={busy === "evaluate"} onClick={() => void evaluate()}>
              {busy === "evaluate" ? "评估中…" : "立即评估"}
            </button>
          </div>
          <div className="note">
            平台级运维/质量告警 + 本租户业务告警；指标恢复后自动置「已恢复」并推送恢复通知；立即评估会写审计日志
          </div>
        </div>
        <Msg text={msg.text} ok={msg.ok} />
      </div>

      {d && (
        <div className="card kpi-row">
          <Kpi label="未处理" value={d.counts.open} />
          <Kpi label="已确认" value={d.counts.ack} />
          <Kpi label="已恢复" value={d.counts.resolved} />
          <Kpi label="告警总数" value={d.total} />
        </div>
      )}

      <div className="card">
        <Table<AlertItem>
          loading={data.loading}
          rows={d?.items ?? []}
          rowKey={(a) => a.id}
          empty={data.error || "暂无告警"}
          columns={[
            {
              key: "level",
              title: "级别",
              render: (a) => <span className="tag">{LEVEL_LABEL[a.level] ?? a.level}</span>,
            },
            { key: "title", title: "标题" },
            { key: "detail", title: "详情", render: (a) => a.detail || "—" },
            {
              key: "source",
              title: "来源",
              render: (a) => SOURCE_LABEL[a.source] ?? (a.source || "—"),
            },
            { key: "count", title: "触发次数" },
            { key: "last_fired_at", title: "最近触发", render: (a) => a.last_fired_at || "—" },
            {
              key: "status",
              title: "状态",
              render: (a) => STATUS_LABEL[a.status] ?? a.status,
            },
            {
              key: "op",
              title: "操作",
              render: (a) =>
                a.status === "open" ? (
                  <button
                    className="ghost"
                    disabled={busy === `ack-${a.id}`}
                    onClick={() => void ack(a)}
                  >
                    {busy === `ack-${a.id}` ? "确认中…" : "确认"}
                  </button>
                ) : (
                  "—"
                ),
            },
          ]}
        />
      </div>
    </>
  );
}
