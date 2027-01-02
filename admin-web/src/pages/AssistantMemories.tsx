import { useState } from "react";
import { client, unwrap } from "../api/client";
import type { ListResp, MemoryItem } from "../api/types";
import { Modal } from "../components/Modal";
import { Msg } from "../components/Msg";
import { Table } from "../components/Table";
import { useAsync } from "../hooks/useAsync";

const SCOPE_LABEL: Record<string, string> = { owner: "店主", customer: "顾客" };
const TYPE_LABEL: Record<string, string> = { preference: "偏好", fact: "事实", note: "备注" };
const SOURCE_LABEL: Record<string, string> = { auto: "自动抽取", manual: "手动" };

type Scope = "owner" | "customer";
type MemoryType = "preference" | "fact" | "note";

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

  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<MemoryItem | null>(null);
  const [form, setForm] = useState({
    scope: "owner" as Scope,
    subject_key: "",
    memory_type: "note" as MemoryType,
    content: "",
  });
  const [formErr, setFormErr] = useState("");
  const [saving, setSaving] = useState(false);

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

  function openCreate() {
    setEditing(null);
    setForm({
      scope: scope === "customer" ? "customer" : "owner",
      subject_key: subjectDraft.trim(),
      memory_type: "note",
      content: "",
    });
    setFormErr("");
    setFormOpen(true);
  }

  function openEdit(m: MemoryItem) {
    setEditing(m);
    setForm({
      scope: m.scope === "customer" ? "customer" : "owner",
      subject_key: m.subject_key,
      memory_type:
        m.memory_type === "preference" || m.memory_type === "fact" ? m.memory_type : "note",
      content: m.content,
    });
    setFormErr("");
    setFormOpen(true);
  }

  async function saveForm() {
    if (!editing && !form.subject_key.trim()) {
      setFormErr("主体标识不能为空");
      return;
    }
    if (!form.content.trim()) {
      setFormErr("内容不能为空");
      return;
    }
    setSaving(true);
    setFormErr("");
    const store = Number(filters.storeId) || 1;
    try {
      if (editing) {
        await unwrap<unknown>(
          client.PATCH("/api/v1/admin/assistant/memories/{memory_id}", {
            params: { path: { memory_id: editing.id } },
            body: {
              store_id: store,
              content: form.content.trim(),
              memory_type: form.memory_type,
            },
          }),
        );
        setMsg({ text: `已更新记忆 #${editing.id}，并写入审计日志`, ok: true });
      } else {
        await unwrap<unknown>(
          client.POST("/api/v1/admin/assistant/memories", {
            body: {
              store_id: store,
              scope: form.scope,
              subject_key: form.subject_key.trim(),
              content: form.content.trim(),
              memory_type: form.memory_type,
            },
          }),
        );
        setMsg({ text: "已新增记忆，并写入审计日志", ok: true });
      }
      setFormOpen(false);
      list.reload();
    } catch (e) {
      setFormErr(errText(e));
    } finally {
      setSaving(false);
    }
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
            <button className="ghost" onClick={() => list.reload()}>
              刷新
            </button>
          </div>
          <div className="shrink">
            <button onClick={openCreate}>新增记忆</button>
          </div>
          <div className="note">
            助手自动抽取（忌口/偏好/「记住：…」备注）+ 手动维护；上限 20 条/主体，自动记忆 90 天过期；L3
            数据仅租户内可见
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
                <>
                  <button className="ghost" onClick={() => openEdit(m)}>
                    编辑
                  </button>{" "}
                  <button
                    className="ghost"
                    disabled={deletingId === m.id}
                    onClick={() => void remove(m)}
                  >
                    {deletingId === m.id ? "删除中…" : "删除"}
                  </button>
                </>
              ),
            },
          ]}
        />
      </div>

      <Modal
        open={formOpen}
        title={editing ? `编辑记忆 #${editing.id}` : "新增记忆"}
        onClose={() => setFormOpen(false)}
      >
        {!editing && (
          <>
            <label htmlFor="amf-scope">作用域</label>
            <select
              id="amf-scope"
              value={form.scope}
              onChange={(e) => setForm({ ...form, scope: e.target.value as Scope })}
            >
              <option value="owner">店主</option>
              <option value="customer">顾客</option>
            </select>
            <label htmlFor="amf-subject">主体标识</label>
            <input
              id="amf-subject"
              placeholder="owner:7 或顾客 customer_hash"
              value={form.subject_key}
              onChange={(e) => setForm({ ...form, subject_key: e.target.value })}
            />
          </>
        )}
        <label htmlFor="amf-type">类型</label>
        <select
          id="amf-type"
          value={form.memory_type}
          onChange={(e) => setForm({ ...form, memory_type: e.target.value as MemoryType })}
        >
          <option value="note">备注</option>
          <option value="preference">偏好</option>
          <option value="fact">事实</option>
        </select>
        <label htmlFor="amf-content">内容（≤60 字，不含手机号/敏感信息）</label>
        <textarea
          id="amf-content"
          rows={3}
          value={form.content}
          onChange={(e) => setForm({ ...form, content: e.target.value })}
        />
        {formErr ? <div className="msg err">{formErr}</div> : null}
        <div className="modal-actions">
          <button className="ghost" onClick={() => setFormOpen(false)}>
            取消
          </button>
          <button disabled={saving} onClick={() => void saveForm()}>
            {saving ? "保存中…" : "保存"}
          </button>
        </div>
      </Modal>
    </>
  );
}
