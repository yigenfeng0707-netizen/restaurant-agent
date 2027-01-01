import { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react";
import type { ReactNode } from "react";
import { fetchMe, logoutApi } from "../api/auth";
import { UNAUTHORIZED_EVENT } from "../api/client";
import type { MeInfo } from "../api/types";

export type SessionStatus = "loading" | "anon" | "authed";

interface SessionValue {
  status: SessionStatus;
  me: MeInfo | null;
  markAuthed: (me: MeInfo) => void;
  logout: () => Promise<void>;
  expire: () => void;
}

const SessionContext = createContext<SessionValue | null>(null);

export function SessionProvider({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<SessionStatus>("loading");
  const [me, setMe] = useState<MeInfo | null>(null);

  const expire = useCallback(() => {
    setMe(null);
    setStatus("anon");
  }, []);

  const markAuthed = useCallback((info: MeInfo) => {
    setMe(info);
    setStatus("authed");
  }, []);

  // 启动时探测会话（Cookie 会话 → GET /auth/me 200；否则 401 → 登录页）
  useEffect(() => {
    let alive = true;
    fetchMe()
      .then((info) => {
        if (alive) {
          setMe(info);
          setStatus("authed");
        }
      })
      .catch(() => {
        if (alive) setStatus("anon");
      });
    return () => {
      alive = false;
    };
  }, []);

  // 401 统一回登录页
  useEffect(() => {
    const onUnauthorized = () => expire();
    window.addEventListener(UNAUTHORIZED_EVENT, onUnauthorized);
    return () => window.removeEventListener(UNAUTHORIZED_EVENT, onUnauthorized);
  }, [expire]);

  const logout = useCallback(async () => {
    try {
      await logoutApi();
    } catch {
      /* 网络异常不阻断本地退出 */
    }
    expire();
  }, [expire]);

  const value = useMemo(
    () => ({ status, me, markAuthed, logout, expire }),
    [status, me, markAuthed, logout, expire],
  );

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): SessionValue {
  const ctx = useContext(SessionContext);
  if (!ctx) throw new Error("useSession must be used within SessionProvider");
  return ctx;
}
