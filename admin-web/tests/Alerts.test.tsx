import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { client } from "../src/api/client";
import type { AlertListResp } from "../src/api/types";
import { MonitoringAlerts } from "../src/pages/MonitoringAlerts";

vi.mock("../src/api/client", () => ({
  client: { GET: vi.fn(), POST: vi.fn() },
  unwrap: vi.fn(async (p: Promise<{ data: unknown }>) => (await p).data),
}));

const GET = vi.mocked(client.GET);
const POST = vi.mocked(client.POST);

const LIST: AlertListResp = {
  items: [
    {
      id: 1,
      tenant_id: 0,
      store_id: null,
      alert_type: "queue_backlog",
      level: "warn",
      title: "会话消息队列积压",
      status: "open",
      detail: "待处理 150 条（阈值 100）",
      source: "queue",
      dedup_key: "queue_backlog",
      count: 3,
      last_fired_at: "2027-01-02T08:00:00Z",
    },
    {
      id: 2,
      tenant_id: 0,
      store_id: null,
      alert_type: "sync_lag",
      level: "critical",
      title: "平台同步延迟告警",
      status: "resolved",
      detail: "超 30 分钟的门店键：s1",
      source: "sync",
      dedup_key: "sync_lag",
      count: 1,
      last_fired_at: "2027-01-02T07:00:00Z",
    },
  ],
  counts: { open: 1, ack: 0, resolved: 1 },
  total: 2,
};

describe("admin-web 监控告警", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("告警列表：KPI、级别/来源/状态渲染与状态筛选", async () => {
    GET.mockResolvedValue({ data: LIST } as never);
    const user = userEvent.setup();
    render(<MonitoringAlerts />);
    expect(await screen.findByText("会话消息队列积压")).toBeInTheDocument();
    expect(screen.getByText("待处理 150 条（阈值 100）")).toBeInTheDocument();
    expect(screen.getAllByText("警告").length).toBeGreaterThan(0);
    expect(screen.getAllByText("未处理").length).toBeGreaterThan(0);
    expect(GET).toHaveBeenCalledWith("/api/v1/admin/alerts", {
      params: { query: { limit: 50 } },
    });

    await user.selectOptions(screen.getByLabelText("状态"), "resolved");
    await waitFor(() =>
      expect(GET).toHaveBeenLastCalledWith("/api/v1/admin/alerts", {
        params: { query: { status: "resolved", limit: 50 } },
      }),
    );
  });

  it("确认告警：调用 ack 接口、提示并刷新", async () => {
    GET.mockResolvedValue({ data: LIST } as never);
    POST.mockResolvedValue({ data: { ok: true, alert: { id: 1, status: "ack" } } } as never);
    const user = userEvent.setup();
    render(<MonitoringAlerts />);
    await screen.findByText("会话消息队列积压");
    await user.click(screen.getByRole("button", { name: "确认" }));
    await waitFor(() =>
      expect(POST).toHaveBeenCalledWith("/api/v1/admin/alerts/{alert_id}/ack", {
        params: { path: { alert_id: 1 } },
      }),
    );
    expect(await screen.findByText("已确认告警 #1，并写入审计日志")).toBeInTheDocument();
    await waitFor(() => expect(GET).toHaveBeenCalledTimes(2));
  });

  it("立即评估：展示触发/恢复数量并刷新", async () => {
    GET.mockResolvedValue({ data: LIST } as never);
    POST.mockResolvedValue({
      data: { fired: ["queue_backlog"], resolved: ["sync_lag"] },
    } as never);
    const user = userEvent.setup();
    render(<MonitoringAlerts />);
    await screen.findByText("会话消息队列积压");
    await user.click(screen.getByRole("button", { name: "立即评估" }));
    await waitFor(() =>
      expect(POST).toHaveBeenCalledWith("/api/v1/admin/alerts/evaluate"),
    );
    expect(await screen.findByText("评估完成：触发 1 项，恢复 1 项")).toBeInTheDocument();
    await waitFor(() => expect(GET).toHaveBeenCalledTimes(2));
  });
});
