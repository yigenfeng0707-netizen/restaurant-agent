export interface BarRow {
  label: string;
  value: number;
}

/** 纯 CSS 水平条形（登录时段 / 标签分布 / 失败 IP 等） */
export function BarList({ rows, unit = "" }: { rows: BarRow[]; unit?: string }) {
  if (!rows.length) return <div className="empty">暂无数据</div>;
  const max = Math.max(1, ...rows.map((r) => r.value));
  return (
    <div>
      {rows.map((r) => (
        <div className="bar-row" key={r.label}>
          <span className="bar-label">{r.label}</span>
          <span className="bar-track">
            <span className="bar-fill" style={{ width: `${Math.round((r.value / max) * 100)}%` }} />
          </span>
          <span className="bar-value">
            {r.value}
            {unit}
          </span>
        </div>
      ))}
    </div>
  );
}

/** KPI 指标卡 */
export function Kpi({ label, value, extra = "" }: { label: string; value: string | number; extra?: string }) {
  return (
    <div className="kpi">
      <div className="kpi-label">{label}</div>
      <div className="kpi-value">{value}</div>
      <div className="kpi-extra">{extra}</div>
    </div>
  );
}
