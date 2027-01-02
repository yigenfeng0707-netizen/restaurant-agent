import { useState } from "react";
import { client, unwrap } from "../api/client";
import type { FeedbackSummary, HardCaseExport } from "../api/types";
import { Kpi } from "../components/Charts";
import { Modal } from "../components/Modal";
import { StoreSelect } from "../components/StoreSelect";
import { Table } from "../components/Table";
import { useAsync } from "../hooks/useAsync";
import { buildCsv, downloadCsv } from "../utils/csv";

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

function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export function AssistantFeedback() {
  const [storeId, setStoreId] = useState("1");
  const [days, setDays] = useState("7");
  const [exportOpen, setExportOpen] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [exportErr, setExportErr] = useState("");
  const [exportYaml, setExportYaml] = useState("");

  const data = useAsync(
    () =>
      unwrap<FeedbackSummary>(
        client.GET("/api/v1/admin/assistant/feedback/summary", {
          params: { query: { store_id: Number(storeId) || 1, days: Number(days) || 7 } },
        }),
      ),
    [storeId, days],
  );

  async function openExport() {
    setExportOpen(true);
    setExporting(true);
    setExportErr("");
    setExportYaml("");
    try {
      const res = await unwrap<HardCaseExport>(
        client.GET("/api/v1/admin/assistant/feedback/hard-cases/export", {
          params: { query: { store_id: Number(storeId) || 1, days: Number(days) || 7 } },
        }),
      );
      setExportYaml(res.yaml);
    } catch (e) {
      setExportErr(errText(e));
    } finally {
      setExporting(false);
    }
  }

  function exportCsv() {
    const rows = data.data?.hard_cases ?? [];
    if (rows.length === 0) return;
    const csv = buildCsv(rows, [
      { title: "ID", value: (r) => r.id },
      { title: "用户问题", value: (r) => r.text },
      { title: "助手回复", value: (r) => r.reply },
      { title: "意图", value: (r) => r.intent },
      { title: "技能", value: (r) => r.skill },
      { title: "原因", value: (r) => REASON_LABEL[r.reason] ?? r.reason },
      { title: "时间", value: (r) => r.created_at ?? "" },
    ]);
    downloadCsv(
      `feedback-hard-cases-store${storeId}-${new Date().toISOString().slice(0, 10)}.csv`,
      csv,
    );
  }

  const d = data.data;

  return (
    <>
      <h2>助手反馈汇总</h2>
      <div className="card">
        <div className="row">
          <StoreSelect id="af-store" value={storeId} onChange={setStoreId} />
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
          <div className="shrink">
            <button className="ghost" onClick={() => void openExport()}>
              导出难例 YAML
            </button>
          </div>
          <div className="shrink">
            <button className="ghost" onClick={exportCsv}>
              导出难例 CSV
            </button>
          </div>
          <div className="note">
            来源：小程序「助手」回复的 👍/👎；点踩难例可导出为 YAML 草稿，人工归因后并入
            backend/evals/cases.yaml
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

      <Modal open={exportOpen} title="点踩难例 YAML 草稿" onClose={() => setExportOpen(false)}>
        <div className="note">
          人工补齐 expected_intent / expected_skill 后，合并到 backend/evals/cases.yaml 并运行
          python -m scripts.run_eval 验证。
        </div>
        {exporting && <div className="empty">生成中…</div>}
        {exportErr && <div className="msg err">{exportErr}</div>}
        {!exporting && !exportErr && (
          <pre
            style={{
              whiteSpace: "pre-wrap",
              fontSize: 12,
              maxHeight: 360,
              overflow: "auto",
              background: "#f7f7f9",
              padding: 10,
              borderRadius: 6,
            }}
          >
            {exportYaml}
          </pre>
        )}
        <div className="modal-actions">
          <button className="ghost" onClick={() => setExportOpen(false)}>
            关闭
          </button>
        </div>
      </Modal>
    </>
  );
}
