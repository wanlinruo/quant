export type * from "./types";

export class ApiError extends Error {
  readonly status: number;
  readonly detail: unknown;

  constructor(status: number, detail: unknown) {
    super(ApiError.describe(detail, status));
    this.status = status;
    this.detail = detail;
  }

  /** 接口错误的中文说明；422 的错误列表用“；”连接。 */
  static describe(detail: unknown, status: number): string {
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
      return detail
        .map((d) => (typeof d === "string" ? d : (d as { msg?: string }).msg ?? JSON.stringify(d)))
        .join("；");
    }
    return `请求失败（${status}）`;
  }

  /** 422 时逐条错误，便于表单逐行显示。 */
  get messages(): string[] {
    return Array.isArray(this.detail)
      ? this.detail.map((d) => (typeof d === "string" ? d : (d as { msg?: string }).msg ?? ""))
      : [this.message];
  }
}

type Params = Record<string, string | number | (string | number)[] | undefined>;

function url(path: string, params?: Params): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(params ?? {})) {
    if (v === undefined) continue;
    for (const x of Array.isArray(v) ? v : [v]) q.append(k, String(x));
  }
  const s = q.toString();
  return s ? `${path}?${s}` : path;
}

async function handle<T>(res: Response): Promise<T> {
  const body: unknown = await res.json().catch(() => null);
  if (!res.ok) {
    throw new ApiError(res.status, (body as { detail?: unknown } | null)?.detail ?? null);
  }
  return body as T;
}

type RequestOptions = { signal?: AbortSignal; timeoutMs?: number };

const DEFAULT_GET_TIMEOUT_MS = 30_000;
const DEFAULT_POST_TIMEOUT_MS = 60_000;

function createSignal(
  signal: AbortSignal | undefined,
  timeoutMs: number,
): { signal?: AbortSignal; cleanup?: () => void } {
  const hasTimeout = typeof AbortSignal !== "undefined" && "timeout" in AbortSignal;
  if (!signal) {
    return { signal: hasTimeout ? AbortSignal.timeout(timeoutMs) : undefined };
  }
  if (hasTimeout && "any" in AbortSignal) {
    return { signal: AbortSignal.any([signal, AbortSignal.timeout(timeoutMs)]) };
  }
  // 缺少 AbortSignal.any 时的兜底：保留调用方取消信号与超时双保障
  const merged = new AbortController();
  const onAbort = () => merged.abort(signal.reason);
  if (signal.aborted) {
    merged.abort(signal.reason);
    return { signal: merged.signal };
  }
  signal.addEventListener("abort", onAbort, { once: true });
  const timer = setTimeout(() => {
    merged.abort(new DOMException("The operation timed out.", "TimeoutError"));
  }, timeoutMs);
  return {
    signal: merged.signal,
    cleanup: () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", onAbort);
    },
  };
}

async function request<T>(input: string, init: RequestInit | undefined, opts: RequestOptions | undefined, defaultTimeoutMs: number): Promise<T> {
  const { signal, cleanup } = createSignal(opts?.signal, opts?.timeoutMs ?? defaultTimeoutMs);
  try {
    return await handle<T>(await fetch(input, signal ? { ...init, signal } : init));
  } catch (err) {
    if (err instanceof DOMException && err.name === "TimeoutError") {
      throw new Error("请求超时，请稍后重试", { cause: err });
    }
    throw err;
  } finally {
    cleanup?.();
  }
}

export const api = {
  async get<T>(path: string, params?: Params, opts?: RequestOptions): Promise<T> {
    return request<T>(url(path, params), undefined, opts, DEFAULT_GET_TIMEOUT_MS);
  },
  async post<T>(path: string, body: unknown, opts?: RequestOptions): Promise<T> {
    return request<T>(
      path,
      {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(body),
      },
      opts,
      DEFAULT_POST_TIMEOUT_MS,
    );
  },
};
