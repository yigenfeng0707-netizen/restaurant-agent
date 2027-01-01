import { useState } from "react";
import { client, unwrap } from "../api/client";
import type { KbDoc, ListResp } from "../api/types";
import { Modal } from "../components/Modal";
import { Msg } from "../components/Msg";
import { Table } from "../components/Table";
import { useAsync } from "../hooks/useAsync";

function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export function KnowledgeBase() {
  const [storeId, setStoreId] = useState("1");
  const [docType, setDocType] = useState("menu");
  const [title, setTitle] = useState("");
  const [content, setContent] = useState("");
  const [msg1, setMsg1] = useState<{ text: string; ok: boolean }>({ text: "", ok: false });
  const [msg2, setMsg2] = useState<{ text: string; ok: boolean }>({ text: "", ok: false });
  const [rollbackDoc, setRollbackDoc] = useState<KbDoc | null>(null);
  const [versionId, setVersionId] = useState("");

  const docs = useAsync(
    () => unwrap<ListResp<KbDoc>>(client.GET("/api/v1/admin/kb/docs")),
    [],
  );

  async function createDraft() {
    try {
      const d = await unwrap<{ doc_id: number }>(
        client.POST("/api/v1/admin/kb/docs", {
          body: { store_id: Number(storeId), doc_type: docType, title: title.trim() },
        }),
      );
      setMsg1({ text: `草稿已创建 ID ${d.doc_id}`, ok: true });
      docs.reload();
    } catch (e) {
      setMsg1({ text: errText(e), ok: false });
    }
  }

  async function doImport() {
    try {
      const d = await unwrap<Record<string, unknown>>(
        client.POST("/api/v1/admin/kb/import", {
          body: { store_id: Number(storeId), doc_type: docType, content },
        }),
      );
      setMsg2({ text: `导入完成：${JSON.stringify(d)}`, ok: true });
      docs.reload();
    } catch (e) {
      setMsg2({ text: errText(e), ok: false });
    }
  }

  async function submitRollback() {
    if (!rollbackDoc) return;
    try {
      await unwrap<unknown>(
        client.POST("/api/v1/admin/kb/docs/{doc_id}/rollback", {
          params: { path: { doc_id: rollbackDoc.id } },
          body: { version_id: Number(versionId) },
        }),
      );
      setRollbackDoc(null);
      setVersionId("");
      docs.reload();
    } catch (e) {
      setMsg1({ text: errText(e), ok: false });
    }
  }

  return (
    <>
      <h2>知识库</h2>
      <div className="card">
        <div className="row">
          <div>
            <label htmlFor="k-store">门店 ID</label>
            <input
              id="k-store"
              type="number"
              value={storeId}
              onChange={(e) => setStoreId(e.target.value)}
            />
          </div>
          <div>
            <label htmlFor="k-type">文档类型</label>
            <select id="k-type" value={docType} onChange={(e) => setDocType(e.target.value)}>
              <option value="menu">menu 菜单</option>
              <option value="faq">faq 问答</option>
              <option value="policy">policy 政策</option>
            </select>
          </div>
          <div>
            <label htmlFor="k-title">标题</label>
            <input
              id="k-title"
              placeholder="文档标题"
              value={title}
              onChange={(e) => setTitle(e.target.value)}
            />
          </div>
          <div className="shrink">
            <button onClick={() => void createDraft()}>新增草稿</button>
          </div>
        </div>
        <Msg text={msg1.text} ok={msg1.ok} />
      </div>

      <div className="card">
        <h3>模板化导入（单店适配）</h3>
        <label htmlFor="k-content">内容（粘贴菜单/FAQ 文本）</label>
        <textarea
          id="k-content"
          rows={5}
          placeholder={"招牌菜：xxx\n营业时间：…"}
          value={content}
          onChange={(e) => setContent(e.target.value)}
        />
        <div className="mt8">
          <button className="ghost" onClick={() => void doImport()}>
            导入并构建索引
          </button>
        </div>
        <Msg text={msg2.text} ok={msg2.ok} />
      </div>

      <div className="card">
        <h3>文档列表</h3>
        <Table<KbDoc>
          loading={docs.loading}
          rows={docs.data?.items ?? []}
          rowKey={(d) => d.id}
          empty={docs.error || "暂无文档"}
          columns={[
            { key: "id", title: "ID" },
            { key: "store_id", title: "门店" },
            { key: "title", title: "标题" },
            { key: "doc_type", title: "类型", render: (d) => <span className="tag">{d.doc_type}</span> },
            {
              key: "status",
              title: "状态",
              render: (d) => (
                <span className={`tag ${d.status === "published" ? "ok" : ""}`}>{d.status}</span>
              ),
            },
            { key: "current_version_id", title: "版本", render: (d) => d.current_version_id ?? "-" },
            { key: "updated_at", title: "更新时间", render: (d) => d.updated_at ?? "" },
            {
              key: "actions",
              title: "",
              render: (d) =>
                d.current_version_id ? (
                  <button
                    className="ghost small"
                    onClick={() => {
                      setRollbackDoc(d);
                      setVersionId("");
                    }}
                  >
                    回滚
                  </button>
                ) : null,
            },
          ]}
        />
      </div>

      <Modal open={!!rollbackDoc} title="回滚到指定版本" onClose={() => setRollbackDoc(null)}>
        <label htmlFor="k-ver">版本 ID</label>
        <input
          id="k-ver"
          type="number"
          value={versionId}
          onChange={(e) => setVersionId(e.target.value)}
        />
        <div className="modal-actions">
          <button className="ghost" onClick={() => setRollbackDoc(null)}>
            取消
          </button>
          <button onClick={() => void submitRollback()}>确认回滚</button>
        </div>
      </Modal>
    </>
  );
}
