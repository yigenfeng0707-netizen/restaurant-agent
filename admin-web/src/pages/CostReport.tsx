import { useState } from "react";
import { client, unwrap } from "../api/client";
import { useAsync } from "../hooks/useAsync";

export function CostReport() {
  const today = new Date().toISOString().slice(0, 10);
  const [date, setDate] = useState(today);

  const report = useAsync(
    () =>
      unwrap<Record<string, unknown>>(
        client.GET("/api/v1/admin/reports/cost", {
          params: { query: { date_from: date } },
        }),
      ),
    [date],
  );

  return (
    <>
      <h2>成本报表（日粒度）</h2>
      <div className="card">
        <div className="row">
          <div>
            <label htmlFor="c-date">日期</label>
            <input id="c-date" type="date" value={date} onChange={(e) => setDate(e.target.value)} />
          </div>
          <div className="shrink">
            <button onClick={() => report.reload()}>查询</button>
          </div>
        </div>
      </div>
      <div className="card">
        {report.loading && <div className="empty">加载中…</div>}
        {!report.loading && report.error && <div className="empty">{report.error}</div>}
        {!report.loading && !report.error && report.data && (
          <pre className="json">{JSON.stringify(report.data, null, 2)}</pre>
        )}
      </div>
    </>
  );
}
