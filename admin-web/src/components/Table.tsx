import type { ReactNode } from "react";

export interface Column<T> {
  key: string;
  title: string;
  render?: (row: T) => ReactNode;
}

interface TableProps<T> {
  columns: Column<T>[];
  rows: T[];
  rowKey?: (row: T, index: number) => string | number;
  empty?: string;
  loading?: boolean;
}

/** 轻量表格组件（无第三方 UI 库） */
export function Table<T>({ columns, rows, rowKey, empty = "暂无数据", loading }: TableProps<T>) {
  if (loading) return <div className="empty">加载中…</div>;
  if (!rows.length) return <div className="empty">{empty}</div>;
  return (
    <table>
      <thead>
        <tr>
          {columns.map((c) => (
            <th key={c.key}>{c.title}</th>
          ))}
        </tr>
      </thead>
      <tbody>
        {rows.map((row, i) => (
          <tr key={rowKey ? rowKey(row, i) : i}>
            {columns.map((c) => (
              <td key={c.key}>
                {c.render
                  ? c.render(row)
                  : String((row as Record<string, unknown>)[c.key] ?? "")}
              </td>
            ))}
          </tr>
        ))}
      </tbody>
    </table>
  );
}
