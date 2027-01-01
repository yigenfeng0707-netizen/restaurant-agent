import { useState } from "react";
import { client, unwrap } from "../api/client";
import type { QuotaResp } from "../api/types";
import { Modal } from "../components/Modal";
import { useAsync } from "../hooks/useAsync";

function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export function Quota() {
  const [tenantInput, setTenantInput] = useState("1");
  const [tenantQ, setTenantQ] = useState("1");
  const [adjustOpen, setAdjustOpen] = useState(false);
  const [adjStore, setAdjStore] = useState("");
  const [adjLimit, setAdjLimit] = useState("");
  const [adjErr, setAdjErr] = useState("");

  const quota = useAsync(
    () =>
      unwrap<QuotaResp>(
        client.GET("/api/v1/admin/quota/{tenant_id}", {
          params: { path: { tenant_id: Number(tenantQ) || 1 } },
        }),
      ),
    [tenantQ],
  );

  async function submitAdjust() {
    try {
      await unwrap<unknown>(
        client.PATCH("/api/v1/admin/quota/{tenant_id}", {
          params: { path: { tenant_id: Number(tenantQ) || 1 } },
          body: { store_id: Number(adjStore), daily_limit: Number(adjLimit) },
        }),
      );
      setAdjustOpen(false);
      setAdjErr("");
      quota.reload();
    } catch (e) {
      setAdjErr(errText(e));
    }
  }

  const data = quota.data;

  return (
    <>
      <h2>配额面板</h2>
      <div className="card">
        <div className="row">
          <div>
            <label htmlFor="q-tenant">租户 ID</label>
            <input
              id="q-tenant"
              type="number"
              value={tenantInput}
              onChange={(e) => setTenantInput(e.target.value)}
            />
          </div>
          <div className="shrink">
            <button onClick={() => setTenantQ(tenantInput)}>查询</button>
          </div>
        </div>
      </div>

      <div className="card">
        {quota.loading && <div className="empty">加载中…</div>}
        {!quota.loading && quota.error && <div className="empty">{quota.error}</div>}
        {!quota.loading && data && (
          <>
            <p>
              套餐：<span className="tag">{data.plan}</span> 月配额 {data.quota_tokens} tokens
              已用 <b>{data.total_used}</b> 重置：{data.reset_at}
            </p>
            {data.stores?.length ? (
              <table>
                <thead>
                  <tr>
                    <th>门店</th>
                    <th>已用</th>
                    <th>上限</th>
                    <th>水位</th>
                  </tr>
                </thead>
                <tbody>
                  {data.stores.map((s) => (
                    <tr key={s.store_id}>
                      <td>{s.store_id}</td>
                      <td>{s.used}</td>
                      <td>{s.limit}</td>
                      <td>
                        <div className="bar">
                          <i style={{ width: `${Math.min(100, s.used_pct * 100)}%` }} />
                        </div>
                        <span className="pct">{(s.used_pct * 100).toFixed(1)}%</span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : (
              <div className="empty">该租户暂无门店</div>
            )}
            <div className="mt10">
              <button className="ghost" onClick={() => setAdjustOpen(true)}>
                手动调整配额
              </button>
            </div>
          </>
        )}
      </div>

      <Modal open={adjustOpen} title="手动调整配额" onClose={() => setAdjustOpen(false)}>
        <label htmlFor="q-adj-store">门店 ID</label>
        <input
          id="q-adj-store"
          type="number"
          value={adjStore}
          onChange={(e) => setAdjStore(e.target.value)}
        />
        <label htmlFor="q-adj-limit">新上限（tokens/日）</label>
        <input
          id="q-adj-limit"
          type="number"
          value={adjLimit}
          onChange={(e) => setAdjLimit(e.target.value)}
        />
        {adjErr ? <div className="msg err">{adjErr}</div> : null}
        <div className="modal-actions">
          <button className="ghost" onClick={() => setAdjustOpen(false)}>
            取消
          </button>
          <button onClick={() => void submitAdjust()}>保存</button>
        </div>
      </Modal>
    </>
  );
}
