import "@testing-library/jest-dom/vitest";
import { cleanup } from "@testing-library/react";
import { afterEach, vi } from "vitest";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  document.title = "QUANT";
});

// jsdom 没有 canvas：图表组件在测试中替换为占位元素（图表在本地截图检查中验证）
vi.mock("../charts/LineChart", () => ({ LineChart: () => null }));
vi.mock("../charts/CandleChart", () => ({ CandleChart: () => null }));

// jsdom 尚未实现 HTMLDialogElement.showModal / close，测试环境做最小兼容
if (typeof HTMLDialogElement !== "undefined" && !HTMLDialogElement.prototype.showModal) {
  HTMLDialogElement.prototype.showModal = function showModal() {
    this.setAttribute("open", "");
  };
  HTMLDialogElement.prototype.close = function close(returnValue?: string) {
    if (returnValue !== undefined) this.returnValue = returnValue;
    this.removeAttribute("open");
    this.dispatchEvent(new Event("close"));
  };
}
