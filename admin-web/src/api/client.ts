import createClient from "openapi-fetch";
import type { paths } from "./schema";

/** 模式 A：留空（同源，回落 window.location.origin）；模式 B：注入 VITE_API_BASE=https://api.<domain> */
export const API_BASE = (import.meta.env.VITE_API_BASE ?? "").replace(/\/+$/, "");
const RESOLVED_BASE =
  API_BASE || (typeof window !== "undefined" ? window.location.origin : "");

/** 401 未授权事件：会话层监听后回到登录页 */
export const UNAUTHORIZED_EVENT = "ra:unauthorized";
/** 全局错误 toast 事件 */
export const TOAST_EVENT = "ra:toast";

export interface ToastDetail {
  message: string;
  status: number;
  code?: string;
}

export class ApiError extends Error {
  status: number;
  code?: string;

  constructor(message: string, status: number, code?: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

/** 读取 CSRF 双提交 Cookie（非 httpOnly，登录成功时由后端下发） */
export function readCsrfToken(): string {
  const m = document.cookie.match(/(?:^|;\s*)ra_csrf=([^;]+)/);
  return m ? decodeURIComponent(m[1]) : "";
}

export const client = createClient<paths>({ baseUrl: RESOLVED_BASE, credentials: "include" });

client.use({
  onRequest({ request }) {
    const method = (request.method || "GET").toUpperCase();
    if (!["GET", "HEAD", "OPTIONS"].includes(method)) {
      const csrf = readCsrfToken();
      if (csrf) request.headers.set("X-CSRF-Token", csrf);
    }
    return request;
  },
  async onResponse({ request, response }) {
    const url = request.url || "";
    if (response.status === 401 && !url.includes("/admin/auth/login")) {
      window.dispatchEvent(new Event(UNAUTHORIZED_EVENT));
    }
    if (!response.ok) {
      let message = `请求失败（${response.status}）`;
      let code: string | undefined;
      try {
        const body = (await response.clone().json()) as Record<string, unknown>;
        const detail = body.detail ?? body.message;
        if (typeof detail === "string" && detail) message = detail;
        if (typeof body.code === "string") code = body.code;
      } catch {
        /* 非 JSON 响应：保留默认文案 */
      }
      window.dispatchEvent(
        new CustomEvent<ToastDetail>(TOAST_EVENT, {
          detail: { message, status: response.status, code },
        }),
      );
    }
    return response;
  },
});

type FetchResult = { data?: unknown; error?: unknown; response: Response };

/** 统一解包 openapi-fetch 结果：失败抛 ApiError（消息取后端 detail/message） */
export async function unwrap<T>(promise: Promise<FetchResult>): Promise<T> {
  const res = await promise;
  if (res.error !== undefined) {
    const err = res.error as { detail?: string; message?: string; code?: string } | null;
    const msg =
      (err && (err.detail || err.message)) || `请求失败（${res.response.status}）`;
    throw new ApiError(msg, res.response.status, err?.code);
  }
  return res.data as T;
}
