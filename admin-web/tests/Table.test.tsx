import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { Pagination } from "../src/components/Pagination";
import { Table } from "../src/components/Table";

interface Row {
  id: number;
  name: string;
}

describe("Table / Pagination", () => {
  it("渲染列与行；空数据展示空态", () => {
    const rows: Row[] = [
      { id: 1, name: "老王餐饮" },
      { id: 2, name: "小李面馆" },
    ];
    render(
      <Table<Row>
        rows={rows}
        rowKey={(r) => r.id}
        columns={[
          { key: "id", title: "ID" },
          { key: "name", title: "名称" },
        ]}
      />,
    );
    expect(screen.getByText("ID")).toBeInTheDocument();
    expect(screen.getByText("老王餐饮")).toBeInTheDocument();
    expect(screen.getAllByRole("row")).toHaveLength(3); // 表头 + 2 行
  });

  it("空数据展示空态文案", () => {
    render(<Table<Row> rows={[]} columns={[{ key: "id", title: "ID" }]} empty="暂无租户" />);
    expect(screen.getByText("暂无租户")).toBeInTheDocument();
  });

  it("分页：点击下一页/上一页触发回调，边界按钮禁用", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const { rerender } = render(
      <Pagination page={1} pageSize={10} total={25} onChange={onChange} />,
    );
    expect(screen.getByText(/第 1 \/ 3 页/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "上一页" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "下一页" }));
    expect(onChange).toHaveBeenCalledWith(2);

    rerender(<Pagination page={3} pageSize={10} total={25} onChange={onChange} />);
    expect(screen.getByRole("button", { name: "下一页" })).toBeDisabled();
  });

  it("只有一页时不渲染分页", () => {
    const { container } = render(
      <Pagination page={1} pageSize={10} total={5} onChange={vi.fn()} />,
    );
    expect(container).toBeEmptyDOMElement();
  });
});
