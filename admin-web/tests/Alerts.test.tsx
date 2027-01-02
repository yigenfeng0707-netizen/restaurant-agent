import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { client } from "../src/api/client";
import type { AlertListResp, AlertSettings, AlertStats } from "../src/api/types";
import { MonitoringAlerts } from "../src/pages/MonitoringAlerts";

vi.mock("../src/api/client", () => ({
  client: { GET: vi.fn(), POST: vi.fn(), PUT: vi.fn(), DELETE: vi.fn() },
  unwrap: vi.fn(async (p: Promise<{ data: unknown }>) => (await p).data),
}));

const GET = vi.mocked(client.GET);
const POST = vi.mocked(client.POST);
const PUT = vi.mocked(client.PUT);
const DELETE = vi.mocked(client.DELETE);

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

const THRESHOLDS = {
  satisfaction_min_samples: 5,
  satisfaction_min_rate: 0.7,
  guardrail_block_min_samples: 20,
  guardrail_block_rate: 0.2,
  queue_backlog_threshold: 100,
};

const SETTINGS: AlertSettings = {
  thresholds: THRESHOLDS,
  channels: { wecom_enabled: true, feishu_enabled: true, webhook_enabled: true },
  mute_until: null,
  mute_reason: "",
  muted: false,
  defaults: {
    thresholds: THRESHOLDS,
    channels: { wecom_enabled: true, feishu_enabled: true, webhook_enabled: true },
  },
};

const STATS: AlertStats = {
  days: 14,
  daily: [
    { date: "2027-01-01", day: "01-01", fired: 1, resolved: 0 },
    { date: "2027-01-02", day: "01-02", fired: 2, resolved: 1 },
  ],
  by_type: [{ alert_type: "queue_backlog", count: 2, open: 1, resolved: 1 }],
  totals: { fired: 3, resolved: 1 },
};

function mockGets(list: AlertListResp = LIST, settings: AlertSettings = SETTINGS) {
  GET.mockImplementation((async (path: string) => {
    if (path === "/api/v1/admin/alerts/settings") return { data: settings };
    if (path === "/api/v1/admin/alerts/stats") return { data: STATS };
    return { data: list };
  }) as never);
}

function listCalls(): number {
  return GET.mock.calls.filter((c) => c[0] === "/api/v1/admin/alerts").length;
}

describe("admin-web 监控告警", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("告警列表：KPI、级别/来源/状态渲染与状态筛选", async () => {
    mockGets();
    const user = userEvent.setup();
    render(<MonitoringAlerts />);
    expect(await screen.findByText("会话消息队列积压")).toBeInTheDocument();
    expect(screen.getByText("待处理 150 条（阈值 100）")).toBeInTheDocument();
    expect(screen.getAllByText("警告").length).toBeGreaterThan(0);
    expect(screen.getAllByText("未处理").length).toBeGreaterThan(0);
    expect(GET).toHaveBeenCalledWith("/api/v1/admin/alerts", {
      params: { query: { limit: 50 } },
    });
    expect(GET).toHaveBeenCalledWith("/api/v1/admin/alerts/settings");
    expect(GET).toHaveBeenCalledWith("/api/v1/admin/alerts/stats", {
      params: { query: { days: 14 } },
    });

    await user.selectOptions(screen.getByLabelText("状态"), "resolved");
    await waitFor(() =>
      expect(GET).toHaveBeenCalledWith("/api/v1/admin/alerts", {
        params: { query: { status: "resolved", limit: 50 } },
      }),
    );
  });

  it("确认告警：调用 ack 接口、提示并刷新", async () => {
    mockGets();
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
    await waitFor(() => expect(listCalls()).toBe(2));
  });

  it("立即评估：展示触发/恢复数量并刷新", async () => {
    mockGets();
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
    await waitFor(() => expect(listCalls()).toBe(2));
  });

  it("告警配置：修改阈值与渠道开关并保存", async () => {
    mockGets();
    PUT.mockResolvedValue({ data: SETTINGS } as never);
    const user = userEvent.setup();
    render(<MonitoringAlerts />);
    await screen.findByText("会话消息队列积压");
    const backlog = screen.getByLabelText("队列积压阈值（条）");
    await user.clear(backlog);
    await user.type(backlog, "80");
    await user.click(screen.getByLabelText(/启用通用 Webhook/));
    await user.click(screen.getByRole("button", { name: "保存配置" }));
    await waitFor(() =>
      expect(PUT).toHaveBeenCalledWith("/api/v1/admin/alerts/settings", {
        body: {
          thresholds: { ...THRESHOLDS, queue_backlog_threshold: 80 },
          channels: { wecom_enabled: true, feishu_enabled: true, webhook_enabled: false },
        },
      }),
    );
    expect(await screen.findByText("告警配置已保存，并写入审计日志")).toBeInTheDocument();
  });

  it("静默窗口：展示静默状态并可解除", async () => {
    mockGets(LIST, {
      ...SETTINGS,
      muted: true,
      mute_until: "2027-01-02T12:00:00+00:00",
      mute_reason: "计划维护",
    });
    DELETE.mockResolvedValue({ data: { ...SETTINGS, muted: false } } as never);
    const user = userEvent.setup();
    render(<MonitoringAlerts />);
    expect(await screen.findByText("静默中")).toBeInTheDocument();
    expect(screen.getByText(/计划维护/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "解除静默" }));
    await waitFor(() => expect(DELETE).toHaveBeenCalledWith("/api/v1/admin/alerts/mute"));
    expect(await screen.findByText("已解除静默窗口")).toBeInTheDocument();
  });

  it("趋势统计：展示新增/恢复与按类型汇总", async () => {
    mockGets();
    render(<MonitoringAlerts />);
    expect(await screen.findByText("近 14 天告警趋势")).toBeInTheDocument();
    expect(screen.getByText("新增告警")).toBeInTheDocument();
    expect(screen.getAllByText("queue_backlog").length).toBeGreaterThan(0);
  });
});
