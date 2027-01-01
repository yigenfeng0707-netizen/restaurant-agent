import { useState } from "react";
import { client, unwrap } from "../api/client";
import type { AuditItem, ListResp } from "../api/types";
import { Pagination } from "../components/Pagination";
import { Table } from "../components/Table";
import { useAsync } from "../hooks/useAsync";

const PAGE_SIZE = 10;

export function AuditLogs() {
  const [actionInput, setActionInput] = useState("");
  const [limitInput, setLimitInput] = useState("50");
  const [query, setQuery] = useState({ action: "", limit: "50" });
  const [page, setPage] = useState(1);

  const logs = useAsync(
    () =>
      unwrap<ListResp<AuditItem>>(
        client.GET("/api/v1/admin/audit/logs", {
          params: {
            query: {
              limit: Number(query.limit) || 50,
              ...(query.action ? { action: query.action } : {}),
            },
          },
        }),
      ),
    [query],
  );

  const items = logs.data?.items ?? [];
  const start = (page - 1) * PAGE_SIZE;
  const pageRows = items.slice(start, start + PAGE_SIZE);

  function search() {
    setPage(1);
    setQuery({ action: actionInput.trim(), limit: limitInput });
  }

  return (
    <>
      <h2>审计日志（保留 180 天）</h2>
      <div className="card">
        <div className="row">
          <div>
            <label htmlFor="a-action">动作过滤</label>
            <input
              id="a-action"
              placeholder="如 auth.login_fail"
              value={actionInput}
              onChange={(e) => setActionInput(e.target.value)}
            />
          </div>
          <div>
            <label htmlFor="a-limit">条数</label>
            <input
              id="a-limit"
              type="number"
              value={limitInput}
              onChange={(e) => setLimitInput(e.target.value)}
            />
          </div>
          <div className="shrink">
            <button onClick={search}>查询</button>
          </div>
        </div>
      </div>
      <div className="card">
        <Table<AuditItem>
          loading={logs.loading}
          rows={pageRows}
          rowKey={(x) => x.id}
          empty={logs.error || "暂无记录"}
          columns={[
            { key: "id", title: "ID" },
            { key: "action", title: "动作", render: (x) => <span className="tag">{x.action}</span> },
            { key: "resource", title: "资源" },
            { key: "actor", title: "操作者", render: (x) => `${x.actor_type}#${x.actor_id}` },
            { key: "created_at", title: "时间" },
          ]}
        />
        <Pagination page={page} pageSize={PAGE_SIZE} total={items.length} onChange={setPage} />
      </div>
    </>
  );
}
