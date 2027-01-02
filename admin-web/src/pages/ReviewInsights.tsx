import { useState } from "react";
import { client, unwrap } from "../api/client";
import type { ReviewBadItem, ReviewInsights } from "../api/types";
import { Kpi } from "../components/Charts";
import { StoreSelect } from "../components/StoreSelect";
import { Table } from "../components/Table";
import { useAsync } from "../hooks/useAsync";
import { buildCsv, downloadCsv } from "../utils/csv";

const REPLY_STATUS_LABEL: Record<string, string> = {
  pending: "待回复",
  replied: "已回复",
  ignored: "已忽略",
};

function pct(v: number | null): string {
  return v == null ? "—" : `${Math.round(v * 100)}%`;
}

export function ReviewInsightsPage() {
  const [storeId, setStoreId] = useState("");
  const [days, setDays] = useState("30");

  const data = useAsync(
    () =>
      unwrap<ReviewInsights>(
        client.GET("/api/v1/admin/reviews/insights", {
          params: {
            query: {
              days: Number(days) || 30,
              ...(storeId ? { store_id: Number(storeId) } : {}),
            },
          },
        }),
      ),
    [storeId, days],
  );

  function exportCsv() {
    const rows = data.data?.recent_bad ?? [];
    if (rows.length === 0) return;
    const csv = buildCsv(rows, [
      { title: "ID", value: (r) => r.id },
      { title: "门店", value: (r) => r.store_id },
      { title: "平台", value: (r) => r.platform },
      { title: "评分", value: (r) => r.rating },
      { title: "评价内容", value: (r) => r.content },
      { title: "回复状态", value: (r) => REPLY_STATUS_LABEL[r.reply_status] ?? r.reply_status },
      { title: "回复内容", value: (r) => r.reply_content ?? "" },
      { title: "同步时间", value: (r) => r.synced_at ?? "" },
    ]);
    downloadCsv(`review-bad-cases-${new Date().toISOString().slice(0, 10)}.csv`, csv);
  }

  const d = data.data;
  const maxDaily = Math.max(1, ...(d?.daily ?? []).map((x) => Math.max(x.bad, x.bad_replied)));

  return (
    <>
      <h2>评价回复效果</h2>
      <div className="card">
        <div className="row">
          <StoreSelect id="ri-store" value={storeId} onChange={setStoreId} allowAll />
          <div>
            <label htmlFor="ri-days">统计窗口</label>
            <select id="ri-days" value={days} onChange={(e) => setDays(e.target.value)}>
              <option value="7">近 7 天</option>
              <option value="30">近 30 天</option>
              <option value="90">近 90 天</option>
            </select>
          </div>
          <div className="shrink">
            <button onClick={() => data.reload()}>刷新</button>
          </div>
          <div className="shrink">
            <button className="ghost" onClick={exportCsv}>
              导出差评 CSV
            </button>
          </div>
          <div className="note">
            统计近 N 天评价回复率、差评回复率、平台拆分与平均回复时长；回复动作来自评价工作台（已审计留痕）
          </div>
        </div>
      </div>

      {data.loading && <div className="card empty">加载中…</div>}
      {!data.loading && data.error && <div className="card empty">{data.error}</div>}
      {!data.loading && d && (
        <>
          <div className="card kpi-row">
            <Kpi label="评价总数" value={d.overview.total} extra={`近 ${d.days} 天`} />
            <Kpi label="差评数" value={d.overview.bad} extra={`占比 ${pct(d.overview.bad ? d.overview.bad / Math.max(1, d.overview.total) : null)}`} />
            <Kpi
              label="差评回复率"
              value={pct(d.overview.bad_reply_rate)}
              extra={`${d.overview.bad_replied}/${d.overview.bad}`}
            />
            <Kpi label="平均评分" value={d.overview.avg_rating ?? "—"} />
            <Kpi
              label="平均回复时长"
              value={d.overview.avg_reply_hours == null ? "—" : `${d.overview.avg_reply_hours} 小时`}
            />
          </div>

          <div className="card">
            <h3>按平台拆分</h3>
            <Table
              rows={d.by_platform}
              rowKey={(r) => r.platform}
              empty="暂无评价数据"
              columns={[
                { key: "platform", title: "平台", render: (r) => <span className="tag">{r.platform}</span> },
                { key: "total", title: "评价数" },
                { key: "bad", title: "差评数" },
                { key: "replied", title: "已回复" },
                { key: "bad_replied", title: "差评已回复" },
                {
                  key: "bad_reply_rate",
                  title: "差评回复率",
                  render: (r) => pct(r.bad_reply_rate),
                },
              ]}
            />
          </div>

          <div className="card">
            <h3>近 {d.days} 天差评回复趋势</h3>
            <div style={{ display: "flex", gap: 4, alignItems: "flex-end", height: 80 }}>
              {d.daily.map((x) => (
                <div
                  key={x.date}
                  title={`${x.date}：差评 ${x.bad} / 已回复 ${x.bad_replied}`}
                  style={{ flex: 1, textAlign: "center", fontSize: 10, color: "#7a8194" }}
                >
                  <div
                    style={{
                      height: Math.round((x.bad / maxDaily) * 52),
                      background: "#d64545",
                      borderRadius: 2,
                      marginBottom: 2,
                    }}
                  />
                  <div
                    style={{
                      height: Math.round((x.bad_replied / maxDaily) * 18),
                      background: "#2e9e6b",
                      borderRadius: 2,
                    }}
                  />
                  <div>{x.day}</div>
                </div>
              ))}
            </div>
          </div>

          <div className="card">
            <h3>最近差评</h3>
            <Table<ReviewBadItem>
              rows={d.recent_bad}
              rowKey={(r) => r.id}
              empty="暂无差评"
              columns={[
                { key: "platform", title: "平台", render: (r) => <span className="tag">{r.platform}</span> },
                { key: "rating", title: "评分" },
                { key: "content", title: "评价内容", render: (r) => r.content || "—" },
                {
                  key: "reply_status",
                  title: "回复状态",
                  render: (r) => REPLY_STATUS_LABEL[r.reply_status] ?? r.reply_status,
                },
                { key: "reply_content", title: "回复内容", render: (r) => r.reply_content || "—" },
                { key: "synced_at", title: "同步时间", render: (r) => r.synced_at || "—" },
              ]}
            />
          </div>
        </>
      )}
    </>
  );
}
