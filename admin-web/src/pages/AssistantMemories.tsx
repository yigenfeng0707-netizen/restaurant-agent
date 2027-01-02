import { useState } from "react";
import { client, unwrap } from "../api/client";
import type { ListResp, MemoryItem } from "../api/types";
import { Msg } from "../components/Msg";
import { Table } from "../components/Table";
import { useAsync } from "../hooks/useAsync";

const SCOPE_LABEL: Record<string, string> = { owner: "店主", customer: "顾客" };
const TYPE_LABEL: Record<string, string> = { preference: "偏好", fact: "事实", note: "备注" };
const SOURCE_LABEL: Record<string, string> = { auto: "自动抽取", manual: "手动" };

function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export function AssistantMemories() {
  const [storeId, setStoreId] = useState("1");
  const [scope, setScope] = useState("owner");
  const [subjectDraft, setSubjectDraft] = useState("");
  const [filters, setFilters] = useState({ storeId: "1", scope: "owner", subject: "" });
  const [msg, setMsg] = useState({ text: "", ok: false });
  const [deletingId, setDeletingId] = useState<number | null>(null);

  const list = useAsync(
    () =>
      unwrap<ListResp<MemoryItem>>(
        client.GET("/api/v1/admin/assistant/memories", {
          params: {
            query: {
              store_id: Number(filters.storeId) || 1,
              scope: filters.scope,
              ...(filters.subject ? { subject_key: filters.subject } : {}),
            },
          },
        }),
      ),
    [filters.storeId, filters.scope, filters.subject],
  );

  function applyFilters() {
    setMsg({ text: "", ok: false });
    setFilters({ storeId, scope, subject: subjectDraft.trim() });
  }

  async function remove(m: MemoryItem) {
    if (!window.confirm(`确认删除记忆 #${m.id}？删除后助手将不再使用该记忆。`)) return;
    setDeletingId(m.id);
    try {
      await unwrap<unknown>(
        client.DELETE("/api/v1/admin/assistant/memories/{memory_id}", {
          params: {
            path: { memory_id: m.id },
            query: { store_id: Number(filters.storeId) || 1 },
          },
        }),
      );
      setMsg({ text: "已删除，并写入审计日志", ok: true });
      list.reload();
    } catch (e) {
      setMsg({ text: errText(e), ok: false });
    } finally {
      setDeletingId(null);
    }
  }

  return (
    <>
      <h2>长期记忆管理</h2>
      <div className="card">
        <div className="row">
          <div>
            <label htmlFor="am-store">门店 ID</label>
            <input
              id="am-store"
              type="number"
              value={storeId}
              onChange={(e) => setStoreId(e.target.value)}
            />
          </div>
          <div>
            <label htmlFor="am-scope">作用域</label>
            <select id="am-scope" value={scope} onChange={(e) => setScope(e.target.value)}>
              <option value="owner">店主</option>
              <option value="customer">顾客</option>
            </select>
          </div>
          <div>
            <label htmlFor="am-subject">主体标识（可选）</label>
            <input
              id="am-subject"
              placeholder="owner:7 或顾客 customer_hash"
              value={subjectDraft}
              onChange={(e) => setSubjectDraft(e.target.value)}
            />
          </div>
          <div className="shrink">
            <button onClick={applyFilters}>查询</button>
          </div>
          <div className="shrink">
            <button onClick={() => list.reload()}>刷新</button>
          </div>
          <div className="note">
            助手自动抽取（忌口/偏好/「记住：…」备注），上限 20 条/主体、90 天过期；L3 数据仅租户内可见
          </div>
        </div>
        <Msg text={msg.text} ok={msg.ok} />
      </div>

      <div className="card">
        <Table<MemoryItem>
          loading={list.loading}
          rows={list.data?.items ?? []}
          rowKey={(m) => m.id}
          empty={list.error || "暂无记忆"}
          columns={[
            { key: "id", title: "ID" },
            {
              key: "scope",
              title: "作用域",
              render: (m) => <span className="tag">{SCOPE_LABEL[m.scope] ?? m.scope}</span>,
            },
            { key: "subject_key", title: "主体" },
            {
              key: "memory_type",
              title: "类型",
              render: (m) => TYPE_LABEL[m.memory_type] ?? m.memory_type,
            },
            { key: "content", title: "内容" },
            {
              key: "source",
              title: "来源",
              render: (m) => SOURCE_LABEL[m.source] ?? m.source,
            },
            {
              key: "confidence",
              title: "置信度",
              render: (m) => (m.confidence == null ? "—" : m.confidence.toFixed(2)),
            },
            {
              key: "expires_at",
              title: "过期时间",
              render: (m) => m.expires_at || "长期",
            },
            {
              key: "op",
              title: "操作",
              render: (m) => (
                <button
                  className="ghost"
                  disabled={deletingId === m.id}
                  onClick={() => void remove(m)}
                >
                  {deletingId === m.id ? "删除中…" : "删除"}
                </button>
              ),
            },
          ]}
        />
      </div>
    </>
  );
}
