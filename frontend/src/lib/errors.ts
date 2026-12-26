import { PROXY_AUTH } from "@/api/config";

export class ApiError extends Error {
  status: number;
  detail: unknown;
  rawMessage: string;

  constructor(status: number, message: string, detail?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.rawMessage = message;
  }
}

export class CapabilityUnavailableError extends Error {
  capability: string;

  constructor(capability: string, message: string) {
    super(message);
    this.name = "CapabilityUnavailableError";
    this.capability = capability;
  }
}

/** Extract FastAPI `detail` (string, object, or validation array) into readable text. */
export function extractDetail(payload: unknown): { text: string; detail: unknown } {
  if (payload == null) return { text: "", detail: undefined };
  if (typeof payload === "string") return { text: payload, detail: payload };
  if (typeof payload === "object" && "detail" in (payload as Record<string, unknown>)) {
    const detail = (payload as Record<string, unknown>).detail;
    if (typeof detail === "string") return { text: detail, detail };
    if (Array.isArray(detail)) {
      const text = detail
        .map((item) => {
          if (item && typeof item === "object" && "msg" in item) {
            const record = item as Record<string, unknown>;
            const loc = Array.isArray(record.loc) ? record.loc.join(".") : "";
            return loc ? `${loc}: ${String(record.msg)}` : String(record.msg);
          }
          return String(item);
        })
        .join("；");
      return { text: text || "请求参数不合法", detail };
    }
    if (detail && typeof detail === "object") {
      const record = detail as Record<string, unknown>;
      if (typeof record.error === "string") {
        const suffix = record.run_id ? `（Run ${String(record.run_id).slice(0, 8)}）` : "";
        return { text: `${translateBackendError(record.error)}${suffix}`, detail };
      }
      if (typeof record.duplicate_run_id === "string") {
        return {
          text: `该请求已提交过（重复请求，原 Run ${record.duplicate_run_id.slice(0, 8)}）`,
          detail,
        };
      }
      return { text: JSON.stringify(detail), detail };
    }
    return { text: String(detail ?? ""), detail };
  }
  return { text: JSON.stringify(payload), detail: payload };
}

export function translateBackendError(code: string): string {
  switch (code) {
    case "Execution failed":
      return "Agent 执行失败";
    case "Session busy":
      return "该会话正在生成回答，请等待完成或停止当前生成";
    case "settled_token_limit":
      return "已达到本次会话的 Token 预算上限";
    case "model_calls":
      return "模型调用次数达到上限";
    case "tool_calls":
      return "工具调用次数达到上限";
    case "search_calls":
      return "检索次数达到上限";
    case "Run closed":
      return "本次执行已结束";
    default:
      return code;
  }
}

export function toApiError(status: number, payload: unknown): ApiError {
  const { text: rawText, detail } = extractDetail(payload);
  const text = rawText ? translateBackendError(rawText) : rawText;
  const fallback =
    status === 401
      ? PROXY_AUTH ? "访问认证失败，请刷新页面重新登录" : "身份凭证无效或未设置，请在设置中填写 API Token"
      : status === 403
        ? "没有权限执行该操作"
        : status === 404
          ? text || "资源不存在或无权访问"
          : status === 409
            ? text || "资源状态冲突，请刷新后重试"
            : status === 413
              ? text || "文件过大，超出上传上限"
              : status === 422
                ? text || "请求参数不合法"
                : status === 429
                  ? text || "已达到执行预算上限"
                  : status === 502
                    ? text || "Agent 执行失败"
                    : status === 503
                      ? text || "服务暂不可用"
                      : status >= 500
                        ? "服务异常，请稍后重试"
                        : text || `请求失败（${status}）`;
  return new ApiError(status, text || fallback, detail);
}

export function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message;
  if (error instanceof CapabilityUnavailableError) return error.message;
  if (error instanceof Error) {
    if (error.name === "AbortError") return "请求已取消";
    if (error.message === "Failed to fetch" || error.message.includes("NetworkError")) {
      return "无法连接后端服务，请确认服务已启动并检查 API 地址";
    }
    return error.message;
  }
  return "发生未知错误";
}
