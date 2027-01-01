import { useState } from "react";
import { client, unwrap } from "../api/client";
import type { ListResp, ScriptItem } from "../api/types";
import { Msg } from "../components/Msg";
import { Table } from "../components/Table";
import { useAsync } from "../hooks/useAsync";

function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export function Scripts() {
  const [storeId, setStoreId] = useState("1");
  const [scene, setScene] = useState("price");
  const [keys, setKeys] = useState("");
  const [content, setContent] = useState("");
  const [msg, setMsg] = useState<{ text: string; ok: boolean }>({ text: "", ok: false });

  const list = useAsync(
    () =>
      unwrap<ListResp<ScriptItem>>(
        client.GET("/api/v1/admin/scripts", {
          params: { query: { store_id: Number(storeId) || 1 } },
        }),
      ),
    [storeId],
  );

  async function create() {
    try {
      await unwrap<unknown>(
        client.POST("/api/v1/admin/scripts", {
          body: {
            store_id: Number(storeId) || 1,
            scene,
            trigger_keys: keys
              .split(/[,，]/)
              .map((s) => s.trim())
              .filter(Boolean),
            content: content.trim(),
          },
        }),
      );
      setMsg({ text: "已新增", ok: true });
      list.reload();
    } catch (e) {
      setMsg({ text: errText(e), ok: false });
    }
  }

  return (
    <>
      <h2>话术库</h2>
      <div className="card">
        <div className="row">
          <div>
            <label htmlFor="sc-store">门店 ID</label>
            <input
              id="sc-store"
              type="number"
              value={storeId}
              onChange={(e) => setStoreId(e.target.value)}
            />
          </div>
          <div>
            <label htmlFor="sc-scene">场景</label>
            <select id="sc-scene" value={scene} onChange={(e) => setScene(e.target.value)}>
              <option>price</option>
              <option>compensation</option>
              <option>hours</option>
              <option>address</option>
              <option>refund</option>
            </select>
          </div>
          <div>
            <label htmlFor="sc-keys">触发词（逗号分隔）</label>
            <input
              id="sc-keys"
              placeholder="多少钱,价格"
              value={keys}
              onChange={(e) => setKeys(e.target.value)}
            />
          </div>
          <div>
            <label htmlFor="sc-content">内容</label>
            <input
              id="sc-content"
              placeholder="标准答复"
              value={content}
              onChange={(e) => setContent(e.target.value)}
            />
          </div>
          <div className="shrink">
            <button onClick={() => void create()}>新增</button>
          </div>
        </div>
        <Msg text={msg.text} ok={msg.ok} />
      </div>

      <div className="card">
        <Table<ScriptItem>
          loading={list.loading}
          rows={list.data?.items ?? []}
          rowKey={(s) => s.id}
          empty={list.error || "该门店暂无话术"}
          columns={[
            { key: "id", title: "ID" },
            { key: "scene", title: "场景", render: (s) => <span className="tag">{s.scene}</span> },
            { key: "content", title: "内容" },
            { key: "version_no", title: "版本", render: (s) => `v${s.version_no}` },
          ]}
        />
      </div>
    </>
  );
}
