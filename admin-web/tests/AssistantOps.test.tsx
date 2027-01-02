import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { client } from "../src/api/client";
import type { FeedbackSummary, MemoryItem } from "../src/api/types";
import { AssistantFeedback } from "../src/pages/AssistantFeedback";
import { AssistantMemories } from "../src/pages/AssistantMemories";

vi.mock("../src/api/client", () => ({
  client: { GET: vi.fn(), DELETE: vi.fn(), POST: vi.fn(), PATCH: vi.fn() },
  unwrap: vi.fn(async (p: Promise<{ data: unknown }>) => (await p).data),
}));

const GET = vi.mocked(client.GET);
const DELETE = vi.mocked(client.DELETE);
const POST = vi.mocked(client.POST);
const PATCH = vi.mocked(client.PATCH);

const SUMMARY: FeedbackSummary = {
  days: 7,
  total: 3,
  up: 2,
  down: 1,
  satisfaction_rate: 0.6667,
  by_skill: [{ key: "brief_query", total: 3, up: 2, down: 1, satisfaction_rate: 0.6667 }],
  by_intent: [{ key: "ops_query", total: 3, up: 2, down: 1, satisfaction_rate: 0.6667 }],
  hard_cases: [
    {
      id: 9,
      text: "差评几条",
      reply: "2 条",
      intent: "ops_query",
      skill: "brief_query",
      reason: "wrong_data",
      created_at: "2027-01-02T06:00:00Z",
    },
  ],
};

const MEMORIES: MemoryItem[] = [
  {
    id: 11,
    scope: "owner",
    subject_key: "owner:7",
    memory_type: "note",
    content: "周末不营业",
    source: "auto",
    confidence: 0.95,
    expires_at: null,
    created_at: "2027-01-02T06:00:00Z",
  },
  {
    id: 12,
    scope: "customer",
    subject_key: "ch1",
    memory_type: "preference",
    content: "不吃辣",
    source: "auto",
    confidence: 0.85,
    expires_at: "2027-04-01T00:00:00Z",
    created_at: "2027-01-02T06:00:00Z",
  },
];

describe("admin-web 助手反馈与长期记忆", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.spyOn(window, "confirm").mockReturnValue(true);
  });

  it("反馈汇总：KPI、技能拆分与难例渲染", async () => {
    GET.mockResolvedValue({ data: SUMMARY } as never);
    render(<AssistantFeedback />);
    expect(await screen.findByText("差评几条")).toBeInTheDocument();
    expect(screen.getAllByText("67%").length).toBeGreaterThan(0);
    expect(screen.getAllByText("brief_query").length).toBeGreaterThan(0);
    expect(screen.getByText("数据错误")).toBeInTheDocument();
    expect(GET).toHaveBeenCalledWith("/api/v1/admin/assistant/feedback/summary", {
      params: { query: { store_id: 1, days: 7 } },
    });
  });

  it("反馈汇总：导出难例 YAML 草稿弹窗", async () => {
    GET.mockImplementation((async (path: string) => {
      if (path === "/api/v1/admin/assistant/feedback/hard-cases/export") {
        return { data: { days: 7, count: 1, yaml: "cases:\n  - id: FEEDBACK-9\n    type: intent" } };
      }
      if (path === "/api/v1/admin/stores") return { data: { items: [] } };
      return { data: SUMMARY };
    }) as never);
    const user = userEvent.setup();
    render(<AssistantFeedback />);
    await screen.findByText("差评几条");
    await user.click(screen.getByRole("button", { name: "导出难例 YAML" }));
    expect(await screen.findByText(/FEEDBACK-9/)).toBeInTheDocument();
    expect(GET).toHaveBeenLastCalledWith(
      "/api/v1/admin/assistant/feedback/hard-cases/export",
      { params: { query: { store_id: 1, days: 7 } } },
    );
  });

  it("反馈汇总：门店下拉选择切换门店", async () => {
    GET.mockImplementation((async (path: string) => {
      if (path === "/api/v1/admin/stores") {
        return {
          data: {
            items: [
              { id: 1, name: "总店", status: "active" },
              { id: 2, name: "分店", status: "active" },
            ],
          },
        };
      }
      return { data: SUMMARY };
    }) as never);
    const user = userEvent.setup();
    render(<AssistantFeedback />);
    const select = await screen.findByLabelText("门店");
    await user.selectOptions(select, "2");
    await waitFor(() =>
      expect(GET).toHaveBeenLastCalledWith("/api/v1/admin/assistant/feedback/summary", {
        params: { query: { store_id: 2, days: 7 } },
      }),
    );
  });

  it("长期记忆：列表渲染 + 确认删除后刷新", async () => {
    GET.mockResolvedValue({ data: { items: MEMORIES, total: 2 } } as never);
    DELETE.mockResolvedValue({ data: { ok: true } } as never);
    const user = userEvent.setup();
    render(<AssistantMemories />);
    expect(await screen.findByText("周末不营业")).toBeInTheDocument();
    expect(screen.getByText("不吃辣")).toBeInTheDocument();
    expect(screen.getAllByText("店主").length).toBeGreaterThan(0);

    await user.click(screen.getAllByRole("button", { name: "删除" })[0]);
    await waitFor(() =>
      expect(DELETE).toHaveBeenCalledWith("/api/v1/admin/assistant/memories/{memory_id}", {
        params: { path: { memory_id: 11 }, query: { store_id: 1 } },
      }),
    );
    expect(await screen.findByText("已删除，并写入审计日志")).toBeInTheDocument();
    await waitFor(() =>
      expect(
        GET.mock.calls.filter((c) => c[0] === "/api/v1/admin/assistant/memories").length,
      ).toBe(2),
    );
  });

  it("长期记忆：取消确认不调用删除", async () => {
    GET.mockResolvedValue({ data: { items: MEMORIES, total: 2 } } as never);
    vi.spyOn(window, "confirm").mockReturnValue(false);
    const user = userEvent.setup();
    render(<AssistantMemories />);
    await screen.findByText("周末不营业");
    await user.click(screen.getAllByRole("button", { name: "删除" })[0]);
    expect(DELETE).not.toHaveBeenCalled();
  });

  it("长期记忆：手动新增记忆并刷新列表", async () => {
    GET.mockResolvedValue({ data: { items: MEMORIES, total: 2 } } as never);
    POST.mockResolvedValue({ data: { ok: true, id: 99 } } as never);
    const user = userEvent.setup();
    render(<AssistantMemories />);
    await screen.findByText("周末不营业");
    await user.click(screen.getByRole("button", { name: "新增记忆" }));
    await user.type(screen.getByLabelText("主体标识"), "owner:7");
    await user.type(screen.getByLabelText(/^内容/), "周三会员日打 8 折");
    await user.click(screen.getByRole("button", { name: "保存" }));
    await waitFor(() =>
      expect(POST).toHaveBeenCalledWith("/api/v1/admin/assistant/memories", {
        body: {
          store_id: 1,
          scope: "owner",
          subject_key: "owner:7",
          content: "周三会员日打 8 折",
          memory_type: "note",
        },
      }),
    );
    expect(await screen.findByText("已新增记忆，并写入审计日志")).toBeInTheDocument();
    await waitFor(() =>
      expect(
        GET.mock.calls.filter((c) => c[0] === "/api/v1/admin/assistant/memories").length,
      ).toBe(2),
    );
  });

  it("长期记忆：编辑内容并写回", async () => {
    GET.mockResolvedValue({ data: { items: MEMORIES, total: 2 } } as never);
    PATCH.mockResolvedValue({
      data: { ok: true, id: 11, content: "周末正常营业", memory_type: "note" },
    } as never);
    const user = userEvent.setup();
    render(<AssistantMemories />);
    await screen.findByText("周末不营业");
    await user.click(screen.getAllByRole("button", { name: "编辑" })[0]);
    const contentBox = screen.getByLabelText(/^内容/);
    await user.clear(contentBox);
    await user.type(contentBox, "周末正常营业");
    await user.click(screen.getByRole("button", { name: "保存" }));
    await waitFor(() =>
      expect(PATCH).toHaveBeenCalledWith("/api/v1/admin/assistant/memories/{memory_id}", {
        params: { path: { memory_id: 11 } },
        body: { store_id: 1, content: "周末正常营业", memory_type: "note" },
      }),
    );
    expect(await screen.findByText("已更新记忆 #11，并写入审计日志")).toBeInTheDocument();
  });
});
