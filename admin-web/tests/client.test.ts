import { afterEach, describe, expect, it, vi } from "vitest";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("api client 中间件", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.resetModules();
    document.cookie = "ra_csrf=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/";
  });

  it("非 GET 请求自动附带 X-CSRF-Token（读取 ra_csrf Cookie）", async () => {
    document.cookie = "ra_csrf=tok-123; path=/";
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) =>
      jsonResponse({ status: "logged_out" }),
    );
    vi.stubGlobal("fetch", fetchMock);
    vi.resetModules();
    const { client } = await import("../src/api/client");

    await client.POST("/api/v1/admin/auth/logout");

    const req = fetchMock.mock.calls[0][0] as Request;
    expect(req.headers.get("X-CSRF-Token")).toBe("tok-123");
  });

  it("401 触发 UNAUTHORIZED_EVENT（登录接口除外）", async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) =>
      jsonResponse({ detail: "登录已过期" }, 401),
    );
    vi.stubGlobal("fetch", fetchMock);
    vi.resetModules();
    const { client, UNAUTHORIZED_EVENT } = await import("../src/api/client");

    const unauth = vi.fn();
    window.addEventListener(UNAUTHORIZED_EVENT, unauth);

    await client.GET("/api/v1/admin/auth/me");
    expect(unauth).toHaveBeenCalledTimes(1);

    // 登录接口的 401（密码错误）不应触发「回登录页」事件
    unauth.mockClear();
    await client.POST("/api/v1/admin/auth/login", { body: { phone_mac: "a", password: "b" } });
    expect(unauth).not.toHaveBeenCalled();

    window.removeEventListener(UNAUTHORIZED_EVENT, unauth);
  });

  it("非 401 错误触发 TOAST_EVENT 并带后端 detail 文案", async () => {
    const fetchMock = vi.fn(async (_input: RequestInfo | URL, _init?: RequestInit) =>
      jsonResponse({ detail: "权限不足" }, 403),
    );
    vi.stubGlobal("fetch", fetchMock);
    vi.resetModules();
    const { client, TOAST_EVENT } = await import("../src/api/client");

    const onToast = vi.fn();
    window.addEventListener(TOAST_EVENT, onToast);
    await client.POST("/api/v1/admin/tenants", { body: { name: "x" } });
    expect(onToast).toHaveBeenCalledTimes(1);
    const evt = onToast.mock.calls[0][0] as CustomEvent<{ message: string; status: number }>;
    expect(evt.detail.message).toBe("权限不足");
    expect(evt.detail.status).toBe(403);
    window.removeEventListener(TOAST_EVENT, onToast);
  });
});
