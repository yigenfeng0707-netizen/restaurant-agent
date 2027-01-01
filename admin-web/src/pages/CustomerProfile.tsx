import { useState } from "react";
import { client, unwrap } from "../api/client";
import type { CustomerProfile as CustomerProfileResp } from "../api/types";
import { BarList, Kpi } from "../components/Charts";
import { Table } from "../components/Table";
import { useAsync } from "../hooks/useAsync";

export function CustomerProfile() {
  const [days, setDays] = useState("30");
  const data = useAsync(
    () =>
      unwrap<CustomerProfileResp>(
        client.GET("/api/v1/admin/analytics/customer-profile", {
          params: { query: { days: Number(days) || 30 } },
        }),
      ),
    [days],
  );

  const d = data.data;
  const o = d?.overview;

  return (
    <>
      <h2>顾客画像分析</h2>
      <div className="card">
        <div className="row">
          <div className="shrink">
            <label htmlFor="p-days">统计窗口</label>
            <select id="p-days" value={days} onChange={(e) => setDays(e.target.value)}>
              <option value="30">近 30 天</option>
              <option value="90">近 90 天</option>
              <option value="365">近 365 天</option>
            </select>
          </div>
          <div className="shrink">
            <button onClick={() => data.reload()}>刷新</button>
          </div>
          <div className="note">
            口径：顾客按门店去重；金额为订单实付；手机号为 L4 加密、不展示明细
          </div>
        </div>
      </div>

      {data.loading && <div className="card empty">加载中…</div>}
      {!data.loading && data.error && <div className="card empty">{data.error}</div>}
      {!data.loading && d && o && (
        <>
          <div className="card kpi-row">
            <Kpi label="顾客总数" value={o.total} />
            <Kpi label="窗口内新增" value={o.new_customers} extra={`近 ${d.window_days} 天`} />
            <Kpi
              label="隐私同意率"
              value={`${o.total ? Math.round((o.consented / o.total) * 100) : 0}%`}
              extra={`${o.consented}/${o.total}`}
            />
            <Kpi label="手机号授权" value={o.phone_consented} extra="独立勾选同意" />
          </div>

          <div className="card">
            <h3>标签分布</h3>
            <BarList rows={d.tags.map((r) => ({ label: r.tag, value: r.cnt }))} unit=" 人" />
          </div>

          <div className="card">
            <h3>消费频次分桶</h3>
            <Table
              rows={d.frequency}
              rowKey={(r) => r.bucket}
              empty="暂无数据"
              columns={[
                { key: "bucket", title: "频次" },
                { key: "customers", title: "人数" },
                { key: "avg_amount", title: "人均实付", render: (r) => `￥${r.avg_amount}` },
              ]}
            />
          </div>

          <div className="card">
            <h3>渠道 / 平台构成</h3>
            <Table
              rows={d.channels}
              rowKey={(r) => r.platform}
              empty="暂无数据"
              columns={[
                { key: "platform", title: "平台", render: (r) => <span className="tag">{r.platform}</span> },
                { key: "orders", title: "订单数" },
                { key: "amount", title: "实付合计", render: (r) => `￥${r.amount}` },
              ]}
            />
          </div>

          <div className="card">
            <h3>高价值顾客 TOP10</h3>
            <Table
              rows={d.top_customers}
              empty="暂无数据"
              columns={[
                { key: "nickname", title: "顾客" },
                { key: "tags", title: "标签" },
                { key: "orders", title: "订单" },
                { key: "amount", title: "实付合计", render: (r) => `￥${r.amount}` },
                { key: "last_order", title: "最近下单" },
              ]}
            />
          </div>
        </>
      )}
    </>
  );
}
