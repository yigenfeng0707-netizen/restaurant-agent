import { useEffect, useState } from "react";
import { client, unwrap } from "../api/client";
import type {
  AlertChannels,
  AlertEvaluateResp,
  AlertItem,
  AlertListResp,
  AlertSettings,
  AlertStats,
  AlertThresholds,
} from "../api/types";
import { Kpi } from "../components/Charts";
import { Msg } from "../components/Msg";
import { Pagination } from "../components/Pagination";
import { Table } from "../components/Table";
import { useAsync } from "../hooks/useAsync";
import { buildCsv, downloadCsv } from "../utils/csv";

const PAGE_SIZE = 50;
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
  const [page, setPage] = useState(1);
  const [msg, setMsg] = useState({ text: "", ok: false });
  const [busy, setBusy] = useState("");
  const [thForm, setThForm] = useState<AlertThresholds | null>(null);
  const [chForm, setChForm] = useState<AlertChannels | null>(null);
  const [muteMinutes, setMuteMinutes] = useState("60");
  const [muteReason, setMuteReason] = useState("");

  const offset = (page - 1) * PAGE_SIZE;
  const data = useAsync(
    async () => {
      const [list, settings, stats] = await Promise.all([
        unwrap<AlertListResp>(
          client.GET("/api/v1/admin/alerts", {
            params: {
              query: {
                ...(status !== "all"
                  ? { status: status as "open" | "ack" | "resolved" }
                  : {}),
                ...(offset > 0 ? { offset } : {}),
                limit: PAGE_SIZE,
              },
            },
          }),
        ),
        unwrap<AlertSettings>(client.GET("/api/v1/admin/alerts/settings")),
        unwrap<AlertStats>(
          client.GET("/api/v1/admin/alerts/stats", { params: { query: { days: 14 } } }),
        ),
      ]);
      return { list, settings, stats };
    },
    [status, offset],
  );

  const loadedSettings = data.data?.settings;
  useEffect(() => {
    if (loadedSettings) {
      setThForm({ ...loadedSettings.thresholds });
      setChForm({ ...loadedSettings.channels });
    }
  }, [loadedSettings]);

  function changeStatus(value: string) {
    setStatus(value);
    setPage(1);
  }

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

  async function saveSettings() {
    if (!thForm || !chForm) return;
    setBusy("settings");
    try {
      await unwrap<AlertSettings>(
        client.PUT("/api/v1/admin/alerts/settings", {
          body: { thresholds: thForm, channels: chForm },
        }),
      );
      setMsg({ text: "告警配置已保存，并写入审计日志", ok: true });
      data.reload();
    } catch (e) {
      setMsg({ text: errText(e), ok: false });
    } finally {
      setBusy("");
    }
  }

  async function mute() {
    setBusy("mute");
    try {
      await unwrap<AlertSettings>(
        client.POST("/api/v1/admin/alerts/mute", {
          body: { minutes: Number(muteMinutes) || 60, reason: muteReason.trim() },
        }),
      );
      setMsg({ text: "已进入静默窗口，期间告警仍落库但不推送", ok: true });
      setMuteReason("");
      data.reload();
    } catch (e) {
      setMsg({ text: errText(e), ok: false });
    } finally {
      setBusy("");
    }
  }

  async function unmute() {
    setBusy("unmute");
    try {
      await unwrap<AlertSettings>(client.DELETE("/api/v1/admin/alerts/mute"));
      setMsg({ text: "已解除静默窗口", ok: true });
      data.reload();
    } catch (e) {
      setMsg({ text: errText(e), ok: false });
    } finally {
      setBusy("");
    }
  }

  function exportCsv() {
    const items = data.data?.list.items ?? [];
    if (items.length === 0) {
      setMsg({ text: "当前列表为空，无可导出告警", ok: false });
      return;
    }
    const csv = buildCsv(items, [
      { title: "ID", value: (a) => a.id },
      { title: "级别", value: (a) => LEVEL_LABEL[a.level] ?? a.level },
      { title: "类型", value: (a) => a.alert_type },
      { title: "标题", value: (a) => a.title },
      { title: "详情", value: (a) => a.detail },
      { title: "来源", value: (a) => SOURCE_LABEL[a.source] ?? a.source },
      { title: "状态", value: (a) => STATUS_LABEL[a.status] ?? a.status },
      { title: "触发次数", value: (a) => a.count },
      { title: "最近触发", value: (a) => a.last_fired_at ?? "" },
      { title: "恢复时间", value: (a) => a.resolved_at ?? "" },
    ]);
    downloadCsv(`alerts-${status}-${new Date().toISOString().slice(0, 10)}.csv`, csv);
    setMsg({ text: `已导出 ${items.length} 条告警为 CSV`, ok: true });
  }

  const d = data.data?.list;
  const cfg = data.data?.settings;
  const stats = data.data?.stats;
  const maxDaily = Math.max(1, ...(stats?.daily ?? []).map((x) => Math.max(x.fired, x.resolved)));

  return (
    <>
      <h2>监控告警</h2>
      <div className="card">
        <div className="row">
          <div>
            <label htmlFor="al-status">状态</label>
            <select id="al-status" value={status} onChange={(e) => changeStatus(e.target.value)}>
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
          <div className="shrink">
            <button className="ghost" onClick={exportCsv}>
              导出 CSV
            </button>
          </div>
          <div className="note">
            平台级运维/质量告警 + 本租户业务告警；指标恢复后自动置「已恢复」并推送恢复通知；立即评估会写审计日志
          </div>
        </div>
        <Msg text={msg.text} ok={msg.ok} />
      </div>

      {cfg?.muted && (
        <div className="card">
          <span className="tag warn">静默中</span> 截止 {cfg.mute_until || "—"}
          {cfg.mute_reason ? `（原因：${cfg.mute_reason}）` : ""}
          ：静默期内告警仍落库计数，但不推送企业微信/Webhook 通知。
          <button
            className="ghost"
            style={{ marginLeft: 10 }}
            disabled={busy === "unmute"}
            onClick={() => void unmute()}
          >
            {busy === "unmute" ? "解除中…" : "解除静默"}
          </button>
        </div>
      )}

      {d && (
        <div className="card kpi-row">
          <Kpi label="未处理" value={d.counts.open} />
          <Kpi label="已确认" value={d.counts.ack} />
          <Kpi label="已恢复" value={d.counts.resolved} />
          <Kpi label="告警总数" value={d.total} />
        </div>
      )}

      <div className="card">
        <h3>告警配置（阈值 / 通知渠道 / 静默窗口）</h3>
        {thForm && chForm ? (
          <>
            <div className="row">
              <div>
                <label htmlFor="al-sat-samples">满意度最小样本数</label>
                <input
                  id="al-sat-samples"
                  type="number"
                  value={thForm.satisfaction_min_samples}
                  onChange={(e) =>
                    setThForm({ ...thForm, satisfaction_min_samples: Number(e.target.value) })
                  }
                />
              </div>
              <div>
                <label htmlFor="al-sat-rate">满意度阈值（0-1）</label>
                <input
                  id="al-sat-rate"
                  type="number"
                  step="0.05"
                  value={thForm.satisfaction_min_rate}
                  onChange={(e) =>
                    setThForm({ ...thForm, satisfaction_min_rate: Number(e.target.value) })
                  }
                />
              </div>
              <div>
                <label htmlFor="al-gr-samples">护栏拦截最小样本数</label>
                <input
                  id="al-gr-samples"
                  type="number"
                  value={thForm.guardrail_block_min_samples}
                  onChange={(e) =>
                    setThForm({
                      ...thForm,
                      guardrail_block_min_samples: Number(e.target.value),
                    })
                  }
                />
              </div>
              <div>
                <label htmlFor="al-gr-rate">护栏拦截率阈值（0-1）</label>
                <input
                  id="al-gr-rate"
                  type="number"
                  step="0.05"
                  value={thForm.guardrail_block_rate}
                  onChange={(e) =>
                    setThForm({ ...thForm, guardrail_block_rate: Number(e.target.value) })
                  }
                />
              </div>
              <div>
                <label htmlFor="al-backlog">队列积压阈值（条）</label>
                <input
                  id="al-backlog"
                  type="number"
                  value={thForm.queue_backlog_threshold}
                  onChange={(e) =>
                    setThForm({ ...thForm, queue_backlog_threshold: Number(e.target.value) })
                  }
                />
              </div>
            </div>
            <div className="row" style={{ marginTop: 10 }}>
              <div className="shrink">
                <label htmlFor="al-wecom">
                  <input
                    id="al-wecom"
                    type="checkbox"
                    checked={chForm.wecom_enabled}
                    onChange={(e) => setChForm({ ...chForm, wecom_enabled: e.target.checked })}
                  />{" "}
                  启用企业微信推送
                </label>
              </div>
              <div className="shrink">
                <label htmlFor="al-feishu">
                  <input
                    id="al-feishu"
                    type="checkbox"
                    checked={chForm.feishu_enabled}
                    onChange={(e) => setChForm({ ...chForm, feishu_enabled: e.target.checked })}
                  />{" "}
                  启用飞书机器人
                </label>
              </div>
              <div className="shrink">
                <label htmlFor="al-webhook">
                  <input
                    id="al-webhook"
                    type="checkbox"
                    checked={chForm.webhook_enabled}
                    onChange={(e) => setChForm({ ...chForm, webhook_enabled: e.target.checked })}
                  />{" "}
                  启用通用 Webhook
                </label>
              </div>
              <div className="shrink">
                <button disabled={busy === "settings"} onClick={() => void saveSettings()}>
                  {busy === "settings" ? "保存中…" : "保存配置"}
                </button>
              </div>
              <div className="note">
                阈值覆盖环境变量默认值；通知地址由服务端环境变量（RA_WECOM_WEBHOOK_URL /
                RA_FEISHU_WEBHOOK_URL / RA_FEISHU_WEBHOOK_SECRET / RA_ALERT_WEBHOOK_URL /
                RA_WECOM_MENTION_MOBILES）注入，不入库
              </div>
            </div>
            <div className="row" style={{ marginTop: 10 }}>
              <div>
                <label htmlFor="al-mute-minutes">静默时长（分钟）</label>
                <input
                  id="al-mute-minutes"
                  type="number"
                  min={1}
                  value={muteMinutes}
                  onChange={(e) => setMuteMinutes(e.target.value)}
                />
              </div>
              <div>
                <label htmlFor="al-mute-reason">静默原因</label>
                <input
                  id="al-mute-reason"
                  placeholder="如：计划维护 / 演练"
                  value={muteReason}
                  onChange={(e) => setMuteReason(e.target.value)}
                />
              </div>
              <div className="shrink">
                <button
                  className="ghost"
                  disabled={busy === "mute"}
                  onClick={() => void mute()}
                >
                  {busy === "mute" ? "设置中…" : "静默告警"}
                </button>
              </div>
            </div>
          </>
        ) : (
          <div className="empty">加载配置中…</div>
        )}
      </div>

      {stats && (
        <div className="card">
          <h3>近 {stats.days} 天告警趋势</h3>
          <div className="kpi-row" style={{ marginBottom: 8 }}>
            <Kpi label="新增告警" value={stats.totals.fired} extra={`近 ${stats.days} 天`} />
            <Kpi label="恢复告警" value={stats.totals.resolved} extra={`近 ${stats.days} 天`} />
          </div>
          <div style={{ display: "flex", gap: 6, alignItems: "flex-end", height: 90 }}>
            {stats.daily.map((x) => (
              <div
                key={x.date}
                title={`${x.date}：新增 ${x.fired} / 恢复 ${x.resolved}`}
                style={{ flex: 1, textAlign: "center", fontSize: 10, color: "#7a8194" }}
              >
                <div
                  style={{
                    height: Math.round((x.fired / maxDaily) * 60),
                    background: "#d64545",
                    borderRadius: 2,
                    marginBottom: 2,
                  }}
                />
                <div
                  style={{
                    height: Math.round((x.resolved / maxDaily) * 20),
                    background: "#2e9e6b",
                    borderRadius: 2,
                  }}
                />
                <div>{x.day}</div>
              </div>
            ))}
          </div>
          <div className="note">红柱=新增告警，绿柱=恢复告警；按类型汇总：</div>
          <Table
            rows={stats.by_type}
            rowKey={(r) => r.alert_type}
            empty="近 N 天暂无告警"
            columns={[
              {
                key: "alert_type",
                title: "告警类型",
                render: (r) => <span className="tag">{r.alert_type}</span>,
              },
              { key: "count", title: "总数" },
              { key: "open", title: "未恢复" },
              { key: "resolved", title: "已恢复" },
            ]}
          />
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
        {d && (
          <Pagination
            page={page}
            pageSize={PAGE_SIZE}
            total={d.total}
            onChange={setPage}
          />
        )}
      </div>
    </>
  );
}
