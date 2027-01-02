import { useEffect, useState } from "react";
import { client, unwrap } from "../api/client";
import type { ListResp, Store } from "../api/types";

interface StoreSelectProps {
  id: string;
  value: string;
  onChange: (value: string) => void;
  label?: string;
  allowAll?: boolean;
}

/** 门店选择器：优先拉取当前租户门店列表渲染下拉；接口无数据时回落手动输入门店 ID。 */
export function StoreSelect({
  id,
  value,
  onChange,
  label = "门店",
  allowAll = false,
}: StoreSelectProps) {
  const [stores, setStores] = useState<Store[]>([]);

  useEffect(() => {
    let alive = true;
    void (async () => {
      try {
        const res = await unwrap<ListResp<Store>>(client.GET("/api/v1/admin/stores"));
        if (alive) setStores(res.items ?? []);
      } catch {
        /* 无权限/网络异常时回落手动输入 */
      }
    })();
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    if (allowAll) return;
    if (stores.length > 0 && !stores.some((s) => String(s.id) === value)) {
      onChange(String(stores[0].id));
    }
  }, [stores, value, onChange, allowAll]);

  if (stores.length === 0) {
    return (
      <div>
        <label htmlFor={id}>{label} ID</label>
        <input
          id={id}
          type="number"
          value={value}
          placeholder={allowAll ? "留空=全部门店" : undefined}
          onChange={(e) => onChange(e.target.value)}
        />
      </div>
    );
  }

  return (
    <div>
      <label htmlFor={id}>{label}</label>
      <select id={id} value={value} onChange={(e) => onChange(e.target.value)}>
        {allowAll && <option value="">全部门店</option>}
        {stores.map((s) => (
          <option key={s.id} value={String(s.id)}>
            #{s.id} {s.name}
          </option>
        ))}
      </select>
    </div>
  );
}
