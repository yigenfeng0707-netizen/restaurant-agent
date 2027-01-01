import { useState } from "react";
import { client, unwrap } from "../api/client";
import type { ListResp, Store, Tenant } from "../api/types";
import { Msg } from "../components/Msg";
import { Table } from "../components/Table";
import { useAsync } from "../hooks/useAsync";

function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export function Tenants() {
  const [tName, setTName] = useState("");
  const [tPlan, setTPlan] = useState("basic");
  const [tMsg, setTMsg] = useState<{ text: string; ok: boolean }>({ text: "", ok: false });
  const [sTenant, setSTenant] = useState("1");
  const [sName, setSName] = useState("");
  const [sMsg, setSMsg] = useState<{ text: string; ok: boolean }>({ text: "", ok: false });

  const tenants = useAsync(
    () => unwrap<ListResp<Tenant>>(client.GET("/api/v1/admin/tenants")),
    [],
  );
  const stores = useAsync(
    () =>
      unwrap<ListResp<Store>>(
        client.GET("/api/v1/admin/tenants/{tenant_id}/stores", {
          params: { path: { tenant_id: Number(sTenant) || 1 } },
        }),
      ),
    [sTenant],
  );

  async function createTenant() {
    try {
      const d = await unwrap<{ tenant_id: number }>(
        client.POST("/api/v1/admin/tenants", { body: { name: tName.trim(), plan: tPlan } }),
      );
      setTMsg({ text: `已创建租户 ID ${d.tenant_id}`, ok: true });
      tenants.reload();
    } catch (e) {
      setTMsg({ text: errText(e), ok: false });
    }
  }

  async function createStore() {
    try {
      const d = await unwrap<{ store_id: number; adapt_steps?: string[] }>(
        client.POST("/api/v1/admin/tenants/{tenant_id}/stores", {
          params: { path: { tenant_id: Number(sTenant) || 1 } },
          body: { name: sName.trim() },
        }),
      );
      setSMsg({
        text: `已注册门店 ID ${d.store_id}；适配步骤：${(d.adapt_steps ?? []).join(" → ")}`,
        ok: true,
      });
      stores.reload();
    } catch (e) {
      setSMsg({ text: errText(e), ok: false });
    }
  }

  return (
    <>
      <h2>租户与门店</h2>
      <div className="card">
        <div className="row">
          <div>
            <label htmlFor="t-name">租户名称</label>
            <input
              id="t-name"
              placeholder="如：老王餐饮"
              value={tName}
              onChange={(e) => setTName(e.target.value)}
            />
          </div>
          <div>
            <label htmlFor="t-plan">套餐</label>
            <select id="t-plan" value={tPlan} onChange={(e) => setTPlan(e.target.value)}>
              <option value="basic">basic</option>
              <option value="pro">pro</option>
              <option value="custom">custom</option>
            </select>
          </div>
          <div className="shrink">
            <button onClick={() => void createTenant()}>创建租户</button>
          </div>
        </div>
        <Msg text={tMsg.text} ok={tMsg.ok} />
      </div>

      <div className="card">
        <h3>租户列表</h3>
        <Table<Tenant>
          loading={tenants.loading}
          rows={tenants.data?.items ?? []}
          rowKey={(t) => t.id}
          empty={tenants.error || "暂无租户"}
          columns={[
            { key: "id", title: "ID" },
            { key: "name", title: "名称" },
            { key: "plan", title: "套餐", render: (t) => <span className="tag">{t.plan}</span> },
            {
              key: "status",
              title: "状态",
              render: (t) => (
                <span className={`tag ${t.status === "active" ? "ok" : ""}`}>{t.status}</span>
              ),
            },
            { key: "store_count", title: "门店数" },
            { key: "quota_tokens_month", title: "月配额" },
          ]}
        />
      </div>

      <div className="card">
        <h3>门店</h3>
        <div className="row">
          <div>
            <label htmlFor="s-tenant">租户 ID</label>
            <input
              id="s-tenant"
              type="number"
              value={sTenant}
              onChange={(e) => setSTenant(e.target.value)}
            />
          </div>
          <div>
            <label htmlFor="s-name">门店名称</label>
            <input
              id="s-name"
              placeholder="如：中山路店"
              value={sName}
              onChange={(e) => setSName(e.target.value)}
            />
          </div>
          <div className="shrink">
            <button onClick={() => void createStore()}>注册门店</button>
          </div>
        </div>
        <Msg text={sMsg.text} ok={sMsg.ok} />
        <Table<Store>
          loading={stores.loading}
          rows={stores.data?.items ?? []}
          rowKey={(s) => s.id}
          empty={stores.error || "该租户暂无门店"}
          columns={[
            { key: "id", title: "ID" },
            { key: "name", title: "门店" },
            {
              key: "status",
              title: "状态",
              render: (s) => (
                <span className={`tag ${s.status === "active" ? "ok" : ""}`}>{s.status}</span>
              ),
            },
          ]}
        />
      </div>
    </>
  );
}
