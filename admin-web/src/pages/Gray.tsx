import { useEffect, useState } from "react";
import { client, unwrap } from "../api/client";
import type { GrayResp } from "../api/types";
import { Msg } from "../components/Msg";
import { useAsync } from "../hooks/useAsync";

function errText(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

export function Gray() {
  const [value, setValue] = useState("");
  const [msg, setMsg] = useState<{ text: string; ok: boolean }>({ text: "", ok: false });

  const gray = useAsync(
    () => unwrap<GrayResp>(client.GET("/api/v1/admin/gray/stores")),
    [],
  );

  useEffect(() => {
    if (gray.data) setValue((gray.data.store_ids ?? []).join(","));
  }, [gray.data]);

  async function save() {
    try {
      await unwrap<unknown>(
        client.POST("/api/v1/admin/gray/stores", {
          body: {
            store_ids: value
              .split(/[,，]/)
              .map((s) => Number(s.trim()))
              .filter(Boolean),
          },
        }),
      );
      setMsg({ text: "已保存", ok: true });
    } catch (e) {
      setMsg({ text: errText(e), ok: false });
    }
  }

  return (
    <>
      <h2>灰度种子门店</h2>
      <div className="card">
        <label htmlFor="g-stores">门店 ID（逗号分隔）</label>
        <input
          id="g-stores"
          placeholder="1,2,3"
          value={value}
          onChange={(e) => setValue(e.target.value)}
        />
        <div className="mt10">
          <button onClick={() => void save()}>保存</button>{" "}
          <button className="ghost" onClick={() => gray.reload()}>
            刷新
          </button>
        </div>
        {gray.error ? <Msg text={gray.error} /> : null}
        <Msg text={msg.text} ok={msg.ok} />
      </div>
    </>
  );
}
