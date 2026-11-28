"""DeepSeek（OpenAI 兼容）LLM 客户端。

职责：线程绑定的 client、JSON 输出约束、超时/重试、输出截断自动加预算、
API 健康度统计与 token 计数（供 llm_polish 精修与视觉 OCR 通道复用）。
"""
import os
import json
import time
import threading
from openai import OpenAI

# ============================================================
# 调用超时与重试（2026-09-15 事故：客户端没设超时）
# 背景：API 侧先返回畸形响应、随后长时间无响应，而 SDK 默认单次 600 秒 + 自带重试、
# 外层又重试 4 次 → 单次调用最坏能阻塞近 2 小时，界面看起来像"自动暂停"，其实在死等。
# 现在：显式超时 + 收敛 SDK 重试，卡死会很快暴露成失败（进而触发下面的"掉线保护"）。
# ============================================================
_LLM_TIMEOUT = float(os.environ.get("PDF2EPUB_LLM_TIMEOUT", "120"))
_LLM_SDK_RETRIES = int(os.environ.get("PDF2EPUB_LLM_SDK_RETRIES", "1"))

# ============================================================
# 单次输出预算（2026-09-27 背景：长 JSON 被 max_tokens 截断）
# 批量调用方不传 max_tokens，用的是这个默认值。
# 默认 4096 会让偏大的理论 JSON 被截断，而报错是 `Unterminated string ...`，看起来像
# "模型乱写 JSON" → 重试 4 次同一预算必然同样失败（用户看到"重试依旧失败"）。
# 默认提到 8192（`deepseek-chat` 的单次输出上限）；截断后还会自动加倍到此上限重试。
# ============================================================
_DEFAULT_MAX_TOKENS = int(os.environ.get("PDF2EPUB_LLM_MAX_TOKENS", "8192"))
_MAX_TOKENS_CAP = max(_DEFAULT_MAX_TOKENS,
                      int(os.environ.get("PDF2EPUB_LLM_MAX_TOKENS_CAP", "8192")))


class LLMCallError(RuntimeError):
    """LLM 调用失败（已重试）。

    `api_outage=True` 表示失败**不是本次调用的问题**，而是整条 API 不健康
    （超时/连接失败/限流/服务端错误/响应体畸形）。调用方据此可以：
      · 停止继续烧配额，把任务挂起；
      · 等 API 恢复后**从失败处继续**（本次调用不记为 error，保持"未处理"）。

    `truncated=True` 表示失败原因是**输出撞到了 max_tokens 上限**（`finish_reason=length`），
    重试同一个输入只会得到同样的结果。调用方据此可以换个策略 ——
    例如把输入**切得更小**再试，让期望输出也变小（长输出就是这么兜底的）。
    """

    def __init__(self, message: str, *, api_outage: bool = False,
                 truncated: bool = False) -> None:
        super().__init__(message)
        self.api_outage = bool(api_outage)
        self.truncated = bool(truncated)


# ------------------------------------------------------------
# API 健康度：跨线程统计，供运行器判断"该不该暂停、恢复没有"
# ------------------------------------------------------------
_health_lock = threading.Lock()
_health: dict = {
    "consecutive_failures": 0,   # 连续失败次数（成功即清零）
    "last_error": "",
    "last_failure_at": 0.0,
    "last_success_at": 0.0,
    "total_calls": 0,
    "total_failures": 0,
}


def _outage_signature(err: BaseException) -> bool:
    """这个异常是否属于"整条 API 不健康"（而不是本次调用/模型输出的问题）。"""
    if getattr(err, "api_outage", False):
        return True
    name = type(err).__name__
    if name in ("APITimeoutError", "APIConnectionError", "RateLimitError",
                "InternalServerError", "APIStatusError", "APIError",
                "ReadTimeout", "ConnectTimeout", "Timeout", "ConnectionError"):
        return True
    msg = str(err)
    for hint in ("choices 为空", "choices 是 None", "timeout", "timed out", "超时",
                 "Connection", "rate limit", "429", "502", "503", "504",
                 "Service Unavailable", "Bad Gateway"):
        if hint.lower() in msg.lower():
            return True
    return False


def note_api_result(err: BaseException | None = None, *, api_outage: bool = False) -> None:
    """记录一次调用结果（成功传 err=None）。"""
    with _health_lock:
        _health["total_calls"] += 1
        if err is None:
            _health["consecutive_failures"] = 0
            _health["last_success_at"] = time.time()
            return
        _health["total_failures"] += 1
        _health["last_failure_at"] = time.time()
        _health["last_error"] = f"{type(err).__name__}: {err}"[:300]
        if api_outage:
            _health["consecutive_failures"] += 1


def api_health() -> dict:
    """当前 API 健康快照（供接口/界面展示与运行器判断）。"""
    with _health_lock:
        return dict(_health)


def reset_api_health() -> None:
    with _health_lock:
        _health.update({"consecutive_failures": 0, "last_error": "",
                        "last_failure_at": 0.0, "last_success_at": 0.0,
                        "total_calls": 0, "total_failures": 0})


def probe_api(timeout: float = 8.0) -> bool:
    """用一次极小请求判断 API 是否恢复（供"掉线自动挂起"后轮询）。

    刻意设短超时，避免探测本身挂住；任何异常都视为"还没好"。
    """
    try:
        client = OpenAI(api_key=_require_api_keys()[0], base_url=_DEEPSEEK_BASE_URL,
                        timeout=timeout, max_retries=0)
        resp = client.chat.completions.create(
            model="deepseek-chat",
            messages=[{"role": "user", "content": "ping"}],
            max_tokens=4,
            temperature=0.0,
        )
        ok = bool(getattr(resp, "choices", None))
        if ok:
            with _health_lock:
                _health["consecutive_failures"] = 0
                _health["last_success_at"] = time.time()
        return ok
    except Exception:  # noqa: BLE001
        return False


# ============================================================
# 多 API Key 池：轮转分配，支持并发处理
# 在 .env 中设置 DEEPSEEK_API_KEY, DEEPSEEK_API_KEY_2, DEEPSEEK_API_KEY_3 ...
# ============================================================
_api_keys = []
for i in range(1, 20):
    key_name = f"DEEPSEEK_API_KEY_{i}" if i > 1 else "DEEPSEEK_API_KEY"
    key = os.environ.get(key_name, "")
    if key:
        _api_keys.append(key)
    elif i == 1:
        # 不在 import 期抛错：本包可被无 LLM 需求的场景正常导入/安装，
        # 真正调用 LLM 时再由 _require_api_keys() 给出明确报错。
        pass
    else:
        break


def _require_api_keys() -> list:
    """确保至少配置了一个 DeepSeek API Key，否则给出可操作的报错。"""
    if not _api_keys:
        raise RuntimeError(
            "未配置 DEEPSEEK_API_KEY：LLM 精修 / 视觉 OCR 需要该环境变量"
            "（可写入 .env，或使用 --llm 之外的转换路径）。")
    return _api_keys

# 客户端池：**惰性创建**。
# 构造 OpenAI 客户端会创建 httpx.Client + Windows SSL 上下文（实测每个约 1.8s）；
# 若在 import 时按 Key 数预建，会白等数秒（4 个 Key ≈ 6.8s）——这是服务启动慢的主因之一。
# 改为首次真正用到时才创建，并按 Key 索引缓存（线程安全）。
_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
_clients: list = []
_clients_lock = threading.Lock()
_client_index = 0
_client_lock = threading.Lock()

# 线程本地存储：每个线程绑定一个专属 client
_thread_local = threading.local()


def _ensure_clients() -> list:
    """按需创建客户端池（只创建一次，缓存复用）。"""
    global _clients
    _require_api_keys()
    if len(_clients) >= len(_api_keys):
        return _clients
    with _clients_lock:
        if len(_clients) < len(_api_keys):
            _clients = [
                OpenAI(api_key=k, base_url=_DEEPSEEK_BASE_URL,
                       timeout=_LLM_TIMEOUT, max_retries=_LLM_SDK_RETRIES)
                for k in _api_keys
            ]
    return _clients


def get_client_count() -> int:
    """返回可用 API Key 数量（不触发客户端创建）"""
    return len(_api_keys)


def get_client():
    """Round-robin 轮转获取一个 API client（首次调用时才创建客户端池）"""
    global _client_index
    clients = _ensure_clients()
    with _client_lock:
        client = clients[_client_index % len(clients)]
        _client_index += 1
    return client


def assign_thread_client():
    """为当前线程分配一个专属 client（并发安全）"""
    _thread_local.client = get_client()


def _get_current_client():
    """获取当前线程绑定的 client，未绑定时自动分配"""
    client = getattr(_thread_local, 'client', None)
    if client is None:
        client = get_client()
        _thread_local.client = client
    return client


# 兼容旧代码：`llm_client.client` 现在**惰性**返回一个 client（不再在 import 时预建客户端池）。
# 用模块级 __getattr__（PEP 562）实现，避免 import 阶段触发 SSL/httpx 构建。
def __getattr__(name):
    if name == "client":
        return get_client()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _record_usage_tokens(usage):
    """从 usage 对象记录 token 指标（普通/流式/工具调用共用）。

    DeepSeek 在 usage 中额外返回 prompt_cache_hit_tokens / prompt_cache_miss_tokens，
    用于观测输入缓存命中率。防御式读取（不同 SDK 版本字段位置不同）。
    """
    if usage is None:
        return
    try:
        from .monitoring import llm_api_tokens
    except Exception:
        return
    try:
        out = getattr(usage, "completion_tokens", None)
        hit = getattr(usage, "prompt_cache_hit_tokens", None)
        miss = getattr(usage, "prompt_cache_miss_tokens", None)
        if hit is None or miss is None:
            extra = getattr(usage, "model_extra", None) or {}
            hit = hit if hit is not None else extra.get("prompt_cache_hit_tokens")
            miss = miss if miss is not None else extra.get("prompt_cache_miss_tokens")
        if out:
            llm_api_tokens.labels(type="completion").inc(out)
        if hit:
            llm_api_tokens.labels(type="prompt_cache_hit").inc(hit)
        if miss:
            llm_api_tokens.labels(type="prompt_cache_miss").inc(miss)
    except Exception:
        pass


def _record_usage(response):
    try:
        _record_usage_tokens(response.usage)
    except Exception:
        pass


def _response_head(response, limit: int = 200) -> str:
    """把异常响应体前若干字符记下来，便于事后判断"是不是 API 侧畸形响应"。"""
    try:
        dump = response.model_dump()
        return json.dumps(dump, ensure_ascii=False)[:limit]
    except Exception:  # noqa: BLE001
        return repr(response)[:limit]


def call_deepseek(system_prompt: str, user_content: dict, retry_count: int = 3,
                  max_tokens: int | None = None, temperature: float = 0.1) -> dict:
    """调用 DeepSeek 模型并强制 JSON 输出，自带重试和回退机制。使用线程绑定的 client。

    ## 输出被截断时会自动加大预算（2026-09-27 现场）

    批量调用方原先都用默认 `max_tokens=4096`。
    长 JSON 一旦超过这个长度就被**截断**，`json.loads` 报的却是
    `Unterminated string starting at ... / Expecting property name ...`——看起来像"模型乱写
    JSON"，于是重试 4 次都用同一个预算，**必然同样失败**（用户看到的就是"重试依旧失败"）。
    现在：识别 `finish_reason == "length"` → 自动加倍预算重试（上限见 `_MAX_TOKENS_CAP`），
    并把"被截断"如实写进最终错误，避免再把长度问题误诊成格式问题。
    """
    budget = int(max_tokens or _DEFAULT_MAX_TOKENS)
    last_error = None
    last_outage = False
    truncated = False
    for attempt in range(retry_count + 1):  # +1 为最终回退尝试
        use_json_format = attempt < retry_count  # 最后一次不用 json_object 约束
        try:
            kwargs = {
                "model": "deepseek-chat",
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(user_content, ensure_ascii=False)}
                ],
                "temperature": temperature,
                "max_tokens": budget
            }
            if use_json_format:
                kwargs["response_format"] = {"type": "json_object"}

            response = _get_current_client().chat.completions.create(**kwargs)
            _record_usage(response)
            # 畸形响应（API 侧返回 choices: null / message: null）必须给出**可读**错误，
            # 而不是让它以 `'NoneType' object is not subscriptable` 的形式炸出来
            # —— 后者看不出是 API 的问题，也就没法据此挂起任务省配额。
            choices = getattr(response, "choices", None) or []
            if not choices:
                raise LLMCallError(
                    "LLM 响应异常：choices 为空（API 侧畸形响应）。"
                    f"响应体前 200 字：{_response_head(response)}",
                    api_outage=True)
            message = getattr(choices[0], "message", None)
            if message is None:
                raise LLMCallError(
                    "LLM 响应异常：choices[0].message 缺失。"
                    f"响应体前 200 字：{_response_head(response)}",
                    api_outage=True)
            content = message.content

            # ---- 长度截断：先判它，别去解析半截 JSON ----
            finish = str(getattr(choices[0], "finish_reason", "") or "").lower()
            if finish == "length":
                label = f"尝试 {attempt + 1}/{retry_count + 1}"
                truncated = True
                last_outage = False
                last_error = f"输出被 max_tokens={budget} 截断（finish_reason=length）"
                if budget < _MAX_TOKENS_CAP:
                    grew = min(budget * 2, _MAX_TOKENS_CAP)
                    print(f"  [输出截断] {label}：{budget} tokens 不够（输出 JSON 太长），"
                          f"提高到 {grew} 重试")
                    budget = grew
                    time.sleep(1)
                    continue
                # 已到上限：再重试也只是把同样的钱再烧一遍，直接如实报错
                print(f"  [输出截断] {label}：已达上限 {budget} tokens，"
                      f"本次调用要输出的 JSON 超过模型单次输出上限")
                break

            if not content or not content.strip():
                label = f"尝试 {attempt + 1}/{retry_count + 1}"
                if attempt >= retry_count:
                    raise LLMCallError("LLM 返回空内容，所有重试和回退均失败", api_outage=True)
                print(f"  [警告] LLM 返回空内容，{label}，1秒后重试...")
                last_error = "LLM 返回空内容"
                last_outage = True
                time.sleep(1)
                continue

            # 提取 JSON
            raw = content.strip()
            if raw.startswith("```"):
                lines = raw.split("\n")
                raw = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
            parsed = json.loads(raw)
            note_api_result(None)          # 成功 → 连续失败计数清零
            return parsed

        except json.JSONDecodeError as e:
            # 模型输出不是合法 JSON：本次调用自身的问题，不算 API 掉线
            label = f"尝试 {attempt + 1}/{retry_count + 1}"
            print(f"  [JSON解析失败] {label}，错误: {e}")
            print(f"  [原始响应前200字符] {content[:200] if 'content' in dir() else '(空)'}")
            last_error = str(e)
            last_outage = False
            if attempt < retry_count:
                time.sleep(1)
        except LLMCallError as e:
            label = f"尝试 {attempt + 1}/{retry_count + 1}"
            print(f"  [调用失败] {label}，错误: {e}")
            last_error = str(e)
            last_outage = bool(e.api_outage)
            if attempt < retry_count:
                time.sleep(1)
        except Exception as e:  # noqa: BLE001
            label = f"尝试 {attempt + 1}/{retry_count + 1}"
            print(f"  [调用失败] {label}，错误: {e}")
            last_error = str(e)
            last_outage = _outage_signature(e)
            if attempt < retry_count:
                time.sleep(1)

    if truncated:
        # 长度问题 ≠ 格式问题：如实报"被截断"，否则用户只会看到莫名其妙的 JSON 解析错误，
        # 再去"重试"（而重试同一预算必然再失败）。
        err = LLMCallError(
            f"Agent 输出被截断（max_tokens={budget}，已达模型单次输出上限）："
            f"本次调用要生成的 JSON 超过上限，重试无法解决。"
            f"可设 PDF2EPUB_LLM_MAX_TOKENS_CAP 提高上限（需模型支持）或让该步输出更紧凑。"
            f"最后错误: {last_error}",
            api_outage=False,   # 本次调用自身的问题，不是 API 掉线（不该挂起整条任务）
            truncated=True)     # 让调用方能换策略（把输入切小再试），而不是白白丢内容
    else:
        err = LLMCallError(
            f"Agent 调用失败，已重试 {retry_count} 次（含回退）。最后错误: {last_error}",
            api_outage=last_outage)
    note_api_result(err, api_outage=last_outage)
    raise err


def call_deepseek_stream(system_prompt: str, user_content: dict, retry_count: int = 3):
    """流式调用 DeepSeek，适合需要实时展示进度的场景。使用线程绑定的 client。"""
    last_error = None
    for attempt in range(retry_count):
        try:
            stream = _get_current_client().chat.completions.create(
                model="deepseek-chat",
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(user_content, ensure_ascii=False)}
                ],
                response_format={"type": "json_object"},
                temperature=0.1,
                stream=True,
                stream_options={"include_usage": True},
            )
            full_content = ""
            _usage = None
            for chunk in stream:
                if getattr(chunk, "usage", None) is not None:
                    _usage = chunk.usage
                if chunk.choices and chunk.choices[0].delta.content:
                    full_content += chunk.choices[0].delta.content
            _record_usage_tokens(_usage)
            if not full_content.strip():
                print(f"  [警告] 流式调用返回空内容，尝试 {attempt + 1}/{retry_count}")
                last_error = "流式调用返回空内容"
                time.sleep(1)
                continue
            raw = full_content.strip()
            if raw.startswith("```"):
                lines = raw.split("\n")
                raw = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
            return json.loads(raw)
        except json.JSONDecodeError as e:
            print(f"  [JSON解析失败] 流式 尝试 {attempt + 1}/{retry_count}，错误: {e}")
            print(f"  [原始响应前200字符] {full_content[:200] if 'full_content' in dir() else '(空)'}")
            last_error = str(e)
            time.sleep(1)
        except Exception as e:
            print(f"  [调用失败] 流式 尝试 {attempt + 1}/{retry_count}，错误: {e}")
            last_error = str(e)
            time.sleep(1)
    raise Exception(f"Agent 流式调用失败，已重试 {retry_count} 次。最后错误: {last_error}")


def call_deepseek_with_tools(system_prompt: str, user_content: dict,
                              tools: list, tool_executors: dict,
                              max_turns: int = 10, retry_count: int = 3) -> dict:
    """
    带 Function Calling 的 DeepSeek 调用，带重试机制。
    支持模型自主决定是否调用工具，自动执行工具并回传结果。
    使用线程绑定的 client。
    """
    last_error = None

    for attempt in range(retry_count + 1):
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_content, ensure_ascii=False)}
        ]

        try:
            for turn in range(max_turns):
                response = _get_current_client().chat.completions.create(
                    model="deepseek-chat",
                    messages=messages,
                    tools=tools,
                    tool_choice="auto",
                    temperature=0.1
                )
                _record_usage(response)
                msg = response.choices[0].message

                # 模型直接返回了最终文本（无工具调用）
                if not msg.tool_calls:
                    content = msg.content
                    if not content or not content.strip():
                        raise Exception("Function Calling 最终返回空内容")

                    try:
                        if "```" in content:
                            parts = content.split("```")
                            content = parts[1] if len(parts) > 1 else content
                            content = content.lstrip("json").lstrip("\n").rstrip("\n")
                        return json.loads(content)
                    except json.JSONDecodeError:
                        # 尝试直接解析
                        if msg.content:
                            return json.loads(msg.content)
                        raise

                # 处理工具调用
                messages.append(msg.model_dump())
                for tool_call in msg.tool_calls:
                    func_name = tool_call.function.name
                    args = json.loads(tool_call.function.arguments)
                    print(f"  [Function Call] {func_name}({args.get(list(args.keys())[0]) if args else ''})")

                    executor = tool_executors.get(func_name)
                    if executor:
                        result = executor(args)
                    else:
                        result = {"error": f"未知工具: {func_name}"}

                    messages.append({
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "content": json.dumps(result, ensure_ascii=False)
                    })

            raise RuntimeError(f"Agent 未能在 {max_turns} 轮内完成 Function Calling")

        except json.JSONDecodeError as e:
            print(f"  [FC JSON解析失败] 尝试 {attempt + 1}/{retry_count + 1}，错误: {e}")
            print(f"  [原始响应前200字符] {msg.content[:200] if 'msg' in dir() else '(空)'}")
            last_error = str(e)
            if attempt < retry_count:
                time.sleep(1)
        except Exception as e:
            print(f"  [FC调用失败] 尝试 {attempt + 1}/{retry_count + 1}，错误: {e}")
            last_error = str(e)
            if attempt < retry_count:
                time.sleep(1)

    raise Exception(f"Function Calling 调用失败，已重试 {retry_count} 次。最后错误: {last_error}")