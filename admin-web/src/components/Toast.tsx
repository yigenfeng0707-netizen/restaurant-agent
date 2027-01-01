import { useEffect, useRef, useState } from "react";
import { TOAST_EVENT } from "../api/client";
import type { ToastDetail } from "../api/client";

/** 全局错误 toast：监听 client.ts 派发的 TOAST_EVENT（集中错误提示） */
export function Toast() {
  const [detail, setDetail] = useState<ToastDetail | null>(null);
  const timer = useRef<number | null>(null);

  useEffect(() => {
    const onToast = (e: Event) => {
      const d = (e as CustomEvent<ToastDetail>).detail;
      setDetail(d);
      if (timer.current) window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => setDetail(null), 4000);
    };
    window.addEventListener(TOAST_EVENT, onToast);
    return () => {
      window.removeEventListener(TOAST_EVENT, onToast);
      if (timer.current) window.clearTimeout(timer.current);
    };
  }, []);

  if (!detail) return null;
  return (
    <div className="toast" role="alert">
      {detail.message}
    </div>
  );
}
