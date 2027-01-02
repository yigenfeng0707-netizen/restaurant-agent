import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { client } from "../src/api/client";
import type { ReviewInsights } from "../src/api/types";
import { ReviewInsightsPage } from "../src/pages/ReviewInsights";

vi.mock("../src/api/client", () => ({
  client: { GET: vi.fn() },
  unwrap: vi.fn(async (p: Promise<{ data: unknown }>) => (await p).data),
}));

const GET = vi.mocked(client.GET);

const INSIGHTS: ReviewInsights = {
  days: 30,
  store_id: null,
  overview: {
    total: 20,
    bad: 5,
    replied: 12,
    ignored: 1,
    pending: 7,
    bad_replied: 4,
    bad_reply_rate: 0.8,
    reply_rate: 0.6,
    avg_rating: 4.1,
    avg_reply_hours: 2.5,
  },
  by_platform: [
    { platform: "美团", total: 15, bad: 4, replied: 10, bad_replied: 3, bad_reply_rate: 0.75 },
    { platform: "抖音", total: 5, bad: 1, replied: 2, bad_replied: 1, bad_reply_rate: 1 },
  ],
  daily: [
    { date: "2027-01-01", day: "01-01", total: 10, bad: 2, replied: 6, bad_replied: 2 },
    { date: "2027-01-02", day: "01-02", total: 10, bad: 3, replied: 6, bad_replied: 2 },
  ],
  recent_bad: [
    {
      id: 7,
      store_id: 1,
      platform: "美团",
      rating: 2,
      content: "出餐太慢",
      reply_status: "replied",
      reply_content: "非常抱歉，已加急改进",
      synced_at: "2027-01-02T06:00:00Z",
    },
  ],
};

describe("admin-web 评价回复效果", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    GET.mockImplementation((async (path: string) => {
      if (path === "/api/v1/admin/stores") {
        return { data: { items: [{ id: 1, name: "总店", status: "active" }] } };
      }
      return { data: INSIGHTS };
    }) as never);
  });

  it("渲染 KPI、平台拆分、趋势与最近差评", async () => {
    render(<ReviewInsightsPage />);
    expect(await screen.findByText("出餐太慢")).toBeInTheDocument();
    expect(screen.getAllByText("差评回复率").length).toBeGreaterThan(0);
    expect(screen.getAllByText("80%").length).toBeGreaterThan(0);
    expect(screen.getByText("2.5 小时")).toBeInTheDocument();
    expect(screen.getAllByText("美团").length).toBeGreaterThan(0);
    expect(GET).toHaveBeenCalledWith("/api/v1/admin/reviews/insights", {
      params: { query: { days: 30 } },
    });
  });

  it("切换统计窗口与门店后重新查询", async () => {
    const user = userEvent.setup();
    render(<ReviewInsightsPage />);
    await screen.findByText("出餐太慢");
    await user.selectOptions(screen.getByLabelText("统计窗口"), "7");
    await waitFor(() =>
      expect(GET).toHaveBeenCalledWith("/api/v1/admin/reviews/insights", {
        params: { query: { days: 7 } },
      }),
    );
    await user.selectOptions(await screen.findByLabelText("门店"), "1");
    await waitFor(() =>
      expect(GET).toHaveBeenCalledWith("/api/v1/admin/reviews/insights", {
        params: { query: { days: 7, store_id: 1 } },
      }),
    );
  });
});
