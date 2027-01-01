import { useState } from "react";
import { client, unwrap } from "../api/client";
import type { LoginBehavior } from "../api/types";
import { BarList, Kpi } from "../components/Charts";
import { Table } from "../components/Table";
import { useAsync } from "../hooks/useAsync";

export function LoginAnalytics() {
  const [days, setDays] = useState("7");
  const data = useAsync(
    () =>
      unwrap<LoginBehavior>(
        client.GET("/api/v1/admin/analytics/login-behavior", {
          params: { query: { days: Number(days) || 7 } },
        }),
      ),
    [days],
  );

  const d = data.data;
  const s = d?.summary;

  return (
    <>
      <h2>登录行为分析</h2>
      <div className="card">
        <div className="row">
          <div className="shrink">
            <label htmlFor="l-days">统计窗口</label>
            <select id="l-days" value={days} onChange={(e) => setDays(e.target.value)}>
              <option value="7">近 7 天</option>
              <option value="30">近 30 天</option>
              <option value="90">近 90 天</option>
            </select>
          </div>
          <div className="shrink">
            <button onClick={() => data.reload()}>刷新</button>
          </div>
        </div>
      </div>

      {data.loading && <div className="card empty">加载中…</div>}
      {!data.loading && data.error && <div className="card empty">{data.error}</div>}
      {!data.loading && d && s && (
        <>
          <div className="card kpi-row">
            <Kpi label="登录成功" value={s.logins} extra={`近 ${d.window_days} 天`} />
            <Kpi label="登录失败" value={s.fails} />
            <Kpi label="账号锁定" value={s.locked} />
            <Kpi label="改密次数" value={s.password_changes} />
            <Kpi label="绑定 2FA" value={s.totp_binds} />
            <Kpi label="主动登出" value={s.logouts} />
          </div>

          <div className="card">
            <h3>每日登录 / 失败</h3>
            <Table
              rows={d.daily}
              rowKey={(r) => r.day}
              empty="暂无数据"
              columns={[
                { key: "day", title: "日期" },
                { key: "logins", title: "成功" },
                {
                  key: "fails",
                  title: "失败",
                  render: (r) =>
                    r.fails ? <span className="bad-text">{r.fails}</span> : (0 as unknown as string),
                },
              ]}
            />
          </div>

          <div className="card">
            <h3>登录时段分布（24 小时）</h3>
            <BarList
              rows={d.hourly.map((r) => ({
                label: `${String(r.hour).padStart(2, "0")} 时`,
                value: r.logins,
              }))}
              unit=" 次"
            />
          </div>

          <div className="card">
            <h3>活跃账号 TOP10</h3>
            <Table
              rows={d.accounts}
              rowKey={(r) => r.phone_mac}
              empty="暂无数据"
              columns={[
                { key: "name", title: "名称" },
                { key: "phone_mac", title: "账号" },
                { key: "logins", title: "成功" },
                { key: "fails", title: "失败" },
                {
                  key: "last_at",
                  title: "最近",
                  render: (r) => (r.last_at || "").replace("T", " ").slice(0, 19),
                },
              ]}
            />
          </div>

          <div className="card">
            <h3>失败来源 IP TOP10</h3>
            <BarList rows={d.ips.map((r) => ({ label: r.ip, value: r.fails }))} unit=" 次" />
          </div>

          <div className="card">
            <h3>最近认证事件</h3>
            <Table
              rows={d.recent}
              empty="暂无数据"
              columns={[
                { key: "at", title: "时间" },
                {
                  key: "action",
                  title: "动作",
                  render: (r) => <span className="tag">{r.action}</span>,
                },
                { key: "actor", title: "操作者" },
                { key: "ip", title: "IP" },
                { key: "reason", title: "原因" },
              ]}
            />
          </div>
        </>
      )}
    </>
  );
}
