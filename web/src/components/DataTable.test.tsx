import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { DataTable } from "./DataTable";

type Row = { name: string; n: number };

describe("DataTable", () => {
  it("aligns header and cells the same side", () => {
    render(
      <DataTable<Row>
        columns={[
          { key: "name", label: "名称" },
          { key: "n", label: "数量", align: "right" },
        ]}
        rows={[{ name: "A", n: 1 }]}
        rowKey={(r) => r.name}
      />,
    );
    expect(screen.getByRole("columnheader", { name: "数量" })).toHaveClass("r");
    expect(screen.getByRole("columnheader", { name: "数量" })).toHaveAttribute("scope", "col");
    expect(screen.getByRole("cell", { name: "1" })).toHaveClass("r");
    expect(screen.getByRole("columnheader", { name: "名称" })).not.toHaveClass("r");
    expect(screen.getByRole("region", { name: "数据表" })).toHaveAttribute("tabindex", "0");
  });

  it("supports custom ariaLabel and sticky first column", () => {
    render(
      <DataTable<Row>
        ariaLabel="持仓表"
        stickyFirstCol
        columns={[{ key: "name", label: "名称" }]}
        rows={[{ name: "A", n: 1 }]}
        rowKey={(r) => r.name}
      />,
    );
    expect(screen.getByRole("region", { name: "持仓表" })).toHaveClass("sticky-col");
  });

  it("shows empty state", () => {
    render(<DataTable<Row> columns={[{ key: "name", label: "名称" }]} rows={[]} rowKey={(r) => r.name} />);
    expect(screen.getByText("暂无数据")).toBeInTheDocument();
  });
});
