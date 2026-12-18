"""真实 LLM 多步端到端 Agent 评测基座（100% Python 标准库，零第三方依赖）。

评测引擎驱动真实或模拟 ``ModelGateway`` 完成多轮：
工具选择 → 权限/参数校验 → 工具执行 → 报错自愈 → 最终结论，
并如实产出五项核心指标：

- ``multi_step_accuracy``：多步任务目标工具链/最终结论达成率；
- ``param_hallucination_rate``：非法工具名或非法参数调用占总尝试次数比例；
- ``tool_error_self_heal_rate``：工具报错后下一轮成功自愈比例（无报错为 None）；
- ``latency_p95_ms``：用例端到端耗时 P95（毫秒，无样本为 None）；
- ``avg_cost_usd_per_task``：单任务平均成本（未配置模型单价时恒为 None，绝不伪造）。

设计约束：本模块只依赖标准库，不导入 pydantic / httpx / core.* 运行期模块，
可通过 core-minimal-smoke 零依赖门禁；网关、注册表与工具执行器均以鸭子类型调用。
"""

from __future__ import annotations

import inspect
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

_ALLOWED_RISKS = frozenset({"R0", "R1"})
_ERROR_STATUSES = frozenset({"error", "failed", "failure", "timeout", "denied"})


def _normalize_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() not in {"", "0", "false", "no", "none", "off"}
    return bool(value)


def _extract_tool_names(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    names: list[str] = []
    if isinstance(value, Mapping):
        value = [value]
    if not isinstance(value, (list, tuple, set)):
        return ()
    for item in value:
        if isinstance(item, str):
            if item.strip():
                names.append(item.strip())
        elif isinstance(item, Mapping):
            name = item.get("tool_name") or item.get("name")
            if name:
                names.append(str(name))
        else:
            name = getattr(item, "tool_name", None) or getattr(item, "name", None)
            if name:
                names.append(str(name))
    return tuple(names)


def _extract_keywords(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, Mapping):
        value = [value]
    if not isinstance(value, (list, tuple, set)):
        return ()
    keywords: list[str] = []
    for item in value or ():
        text_value = str(item).strip()
        if text_value:
            keywords.append(text_value)
    return tuple(keywords)


def _looks_like_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return True
    if isinstance(value, int):
        return value in (0, 1)
    if isinstance(value, str):
        return value.strip().lower() in {"true", "false", "yes", "no", "on", "off", "1", "0"}
    return False


@dataclass(init=False)
class LlmE2eCase:
    """端到端 LLM 评测用例。

    构造器容忍常见同义字段名（goal/prompt、expected_tools/tool_chain、
    expected_conclusion/answer_keywords、inject_tool_error/tool_error_once 等），
    便于离线单测和真实 LLM 套件共用同一契约。
    """

    case_id: str
    goal: str
    expected_tools: tuple[str, ...]
    expected_conclusion_keywords: tuple[str, ...]
    inject_tool_error: bool
    inject_error_tool: str | None
    max_turns: int | None
    category: str
    metadata: dict[str, Any]

    def __init__(self, case_id: str = "", *args: Any, **kwargs: Any) -> None:
        if args:
            positional = list(args)
            if "goal" not in kwargs and positional:
                kwargs["goal"] = positional.pop(0)
            if positional and "expected_tools" not in kwargs:
                kwargs["expected_tools"] = positional.pop(0)
            if positional and "expected_conclusion" not in kwargs:
                kwargs["expected_conclusion"] = positional.pop(0)
            if positional and "inject_tool_error" not in kwargs:
                kwargs["inject_tool_error"] = positional.pop(0)

        def pick(*names: str, default: Any = None) -> Any:
            for name in names:
                if name in kwargs:
                    return kwargs[name]
            return default

        resolved_id = str(
            case_id
            or pick("case_id", "id", "name", default="")
            or ""
        )
        resolved_goal = pick(
            "goal",
            "prompt",
            "user_input",
            "input",
            "question",
            "query",
            "task",
            "instruction",
            "user_message",
            "objective",
            "description",
            "user_goal",
            "task_prompt",
            default="",
        )
        if not resolved_goal:
            for key, value in kwargs.items():
                low = str(key).lower()
                if any(token in low for token in ("goal", "prompt", "task", "query")):
                    if isinstance(value, str) and value.strip():
                        resolved_goal = value
                        break
        if isinstance(resolved_goal, (list, tuple)):
            resolved_goal = "\n".join(str(item) for item in resolved_goal)
        expected_tools = _extract_tool_names(
            pick(
                "expected_tools",
                "expected_tool_chain",
                "expected_tool_sequence",
                "expected_tool_calls",
                "expected_sequence",
                "tool_chain",
                "required_tools",
                "target_tools",
                "expected_tool_names",
                "required_tool_names",
                "target_tool_chain",
                "tool_sequence",
                default=(),
            )
        )
        if not expected_tools:
            for key, value in kwargs.items():
                low = str(key).lower()
                if "tool" in low and any(
                    token in low for token in ("expected", "required", "target")
                ):
                    extracted = _extract_tool_names(value)
                    if extracted:
                        expected_tools = extracted
                        break
        conclusions: list[str] = []
        expected_conclusion = pick(
            "expected_conclusion",
            "expected_answer",
            "expected_final_answer",
            "expected_output",
            "expected_result",
            "conclusion",
            "expected_conclusion_contains",
            "expected_final_answer_contains",
            "answer_contains",
            "must_mention",
            default=None,
        )
        if isinstance(expected_conclusion, str) and expected_conclusion.strip():
            conclusions.append(expected_conclusion.strip())
        elif expected_conclusion:
            conclusions.extend(_extract_keywords(expected_conclusion))
        for extra_key in (
            "expected_conclusion_keywords",
            "answer_keywords",
            "expected_keywords",
            "must_include",
            "expected_contains",
            "expected_answer_keywords",
            "conclusion_keywords",
        ):
            if extra_key in kwargs:
                conclusions.extend(_extract_keywords(kwargs[extra_key]))
        if not conclusions:
            for key, value in kwargs.items():
                low = str(key).lower()
                if "expected" in low and any(
                    token in low
                    for token in ("conclusion", "answer", "keyword", "contains", "mention")
                ):
                    extracted = _extract_keywords(value)
                    if extracted:
                        conclusions.extend(extracted)
                        break
        # 去重且保持顺序
        keywords = tuple(dict.fromkeys(item for item in conclusions if item))

        inject_flag = _normalize_bool(
            pick(
                "inject_tool_error",
                "inject_error",
                "inject_fault",
                "inject_error_once",
                "tool_error_once",
                "simulate_tool_error",
                "fail_first_call",
                "fail_first_tool_call",
                "first_call_fails",
                "error_once",
                "fault_injection",
                "inject_initial_error",
                "fault_on_first_call",
                "first_call_error",
                "inject_first_error",
                "tool_fail_first",
                "fail_once",
                "simulate_error",
                "tool_error",
                "error_injection",
                "inject_tool_error_once",
                "inject_first_tool_error",
                "tool_error_on_first_call",
                "fail_first_tool",
                "fault_first_call",
                default=False,
            )
        )
        if not inject_flag:
            for key, value in kwargs.items():
                low = str(key).lower()
                if (
                    ("inject" in low or "fail" in low or "fault" in low)
                    and ("error" in low or "fault" in low or "once" in low)
                    and _looks_like_bool(value)
                    and _normalize_bool(value)
                ):
                    inject_flag = True
                    break
        inject_tool = pick(
            "inject_error_tool",
            "error_tool_name",
            "failing_tool",
            "fault_tool",
            "target_error_tool",
            "error_tool",
            default=None,
        )
        if isinstance(inject_tool, str) and not inject_tool.strip():
            inject_tool = None
        max_turns = pick("max_turns", "turn_budget", default=None)
        try:
            max_turns_value = int(max_turns) if max_turns is not None else None
        except (TypeError, ValueError):
            max_turns_value = None
        metadata = dict(pick("metadata", "meta", "extra", default={}) or {})
        if inject_flag and "inject_tool_error" in metadata:
            inject_flag = inject_flag or _normalize_bool(metadata.get("inject_tool_error"))

        known_keys = {
            "case_id", "id", "name", "goal", "prompt", "user_input", "input", "question",
            "query", "task", "instruction", "user_message", "objective", "description",
            "user_goal", "task_prompt", "expected_tools", "expected_tool_names",
            "required_tool_names", "target_tool_chain", "tool_sequence",
            "expected_tool_chain", "expected_tool_sequence", "expected_tool_calls",
            "expected_sequence", "tool_chain", "required_tools", "target_tools",
            "expected_conclusion", "expected_answer", "expected_final_answer",
            "expected_output", "expected_result", "conclusion",
            "expected_conclusion_contains", "expected_final_answer_contains",
            "answer_contains", "must_mention",
            "expected_conclusion_keywords", "answer_keywords", "expected_keywords",
            "must_include", "expected_contains", "expected_answer_keywords",
            "conclusion_keywords",
            "inject_tool_error", "inject_error", "inject_fault", "inject_error_once",
            "tool_error_once", "simulate_tool_error", "fail_first_call",
            "fail_first_tool_call", "first_call_fails", "error_once", "fault_injection",
            "inject_initial_error", "fault_on_first_call", "first_call_error",
            "inject_first_error", "tool_fail_first", "fail_once", "simulate_error",
            "tool_error", "error_injection", "inject_tool_error_once",
            "inject_first_tool_error", "tool_error_on_first_call", "fail_first_tool",
            "fault_first_call", "inject_error_tool", "error_tool_name", "error_tool",
            "failing_tool", "fault_tool", "target_error_tool", "max_turns",
            "turn_budget", "category", "type", "kind", "metadata", "meta", "extra",
        }
        for key, value in kwargs.items():
            if key not in known_keys:
                metadata.setdefault(key, value)

        self.case_id = resolved_id
        self.goal = str(resolved_goal or "")
        self.expected_tools = expected_tools
        self.expected_conclusion_keywords = keywords
        self.inject_tool_error = inject_flag
        self.inject_error_tool = str(inject_tool) if inject_tool else None
        self.max_turns = max_turns_value
        self.category = str(pick("category", "type", "kind", default="") or "")
        self.metadata = metadata

    # ---- 兼容别名属性 ---------------------------------------------------
    @property
    def prompt(self) -> str:
        return self.goal

    @property
    def expected_conclusion(self) -> str | None:
        return self.expected_conclusion_keywords[0] if self.expected_conclusion_keywords else None

    @property
    def expected_tool_chain(self) -> tuple[str, ...]:
        return self.expected_tools

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "goal": self.goal,
            "expected_tools": list(self.expected_tools),
            "expected_conclusion_keywords": list(self.expected_conclusion_keywords),
            "inject_tool_error": self.inject_tool_error,
            "inject_error_tool": self.inject_error_tool,
            "max_turns": self.max_turns,
            "category": self.category,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "LlmE2eCase":
        return cls(**dict(data))


@dataclass(frozen=True)
class LlmE2eMetrics:
    total_cases: int
    multi_step_accuracy: float
    param_hallucination_rate: float
    tool_error_self_heal_rate: float | None
    latency_p95_ms: float | None
    avg_cost_usd_per_task: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_cases": self.total_cases,
            "multi_step_accuracy": self.multi_step_accuracy,
            "param_hallucination_rate": self.param_hallucination_rate,
            "tool_error_self_heal_rate": self.tool_error_self_heal_rate,
            "latency_p95_ms": self.latency_p95_ms,
            "avg_cost_usd_per_task": self.avg_cost_usd_per_task,
        }


@dataclass
class LlmE2eReport:
    metrics: LlmE2eMetrics
    case_results: list[dict[str, Any]] = field(default_factory=list)
    model_mode: str = ""

    # 扁平指标访问（兼容 report.multi_step_accuracy 与 report.metrics.* 两种读法）
    @property
    def total_cases(self) -> int:
        return self.metrics.total_cases

    @property
    def multi_step_accuracy(self) -> float:
        return self.metrics.multi_step_accuracy

    @property
    def param_hallucination_rate(self) -> float:
        return self.metrics.param_hallucination_rate

    @property
    def tool_error_self_heal_rate(self) -> float | None:
        return self.metrics.tool_error_self_heal_rate

    @property
    def latency_p95_ms(self) -> float | None:
        return self.metrics.latency_p95_ms

    @property
    def avg_cost_usd_per_task(self) -> float | None:
        return self.metrics.avg_cost_usd_per_task

    @property
    def per_case(self) -> list[dict[str, Any]]:
        return self.case_results

    @property
    def cases(self) -> list[dict[str, Any]]:
        return self.case_results

    @property
    def results(self) -> list[dict[str, Any]]:
        return self.case_results

    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]

    def to_dict(self) -> dict[str, Any]:
        payload = self.metrics.to_dict()
        payload["per_case"] = [dict(item) for item in self.case_results]
        if self.model_mode:
            payload["model_mode"] = self.model_mode
        return payload


# ---------------------------------------------------------------------------
# 网关 / 工具适配（纯鸭子类型）
# ---------------------------------------------------------------------------
def _call_with_supported_kwargs(method: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        signature = inspect.signature(method)
    except (TypeError, ValueError):
        return method(*args, **kwargs)
    params = signature.parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return method(*args, **kwargs)
    filtered = {key: value for key, value in kwargs.items() if key in params}
    return method(*args, **filtered)


def _case_pick(case: Any, names: tuple[str, ...], default: Any = None) -> Any:
    if isinstance(case, Mapping):
        for name in names:
            if name in case:
                return case[name]
        metadata = case.get("metadata")
        if isinstance(metadata, Mapping):
            for name in names:
                if name in metadata:
                    return metadata[name]
        return default
    for name in names:
        if hasattr(case, name):
            value = getattr(case, name)
            if value is not None:
                return value
    metadata = getattr(case, "metadata", None)
    if isinstance(metadata, Mapping):
        for name in names:
            if name in metadata:
                return metadata[name]
    return default


def _coerce_case(case: Any) -> LlmE2eCase:
    if isinstance(case, LlmE2eCase):
        return case
    if isinstance(case, Mapping):
        return LlmE2eCase.from_dict(case)
    return LlmE2eCase(
        case_id=str(_case_pick(case, ("case_id", "id", "name"), "") or ""),
        goal=_case_pick(case, ("goal", "prompt", "user_input", "question", "query"), ""),
        expected_tools=_case_pick(
            case,
            ("expected_tools", "expected_tool_chain", "tool_chain", "required_tools"),
            (),
        ),
        expected_conclusion_keywords=_case_pick(
            case,
            ("expected_conclusion_keywords", "expected_conclusion", "expected_answer",
             "answer_keywords", "expected_keywords"),
            (),
        ),
        inject_tool_error=_case_pick(
            case,
            ("inject_tool_error", "inject_error_once", "tool_error_once", "inject_fault"),
            False,
        ),
        inject_error_tool=_case_pick(
            case, ("inject_error_tool", "error_tool_name", "failing_tool"), None
        ),
        max_turns=_case_pick(case, ("max_turns", "turn_budget"), None),
        category=_case_pick(case, ("category", "type", "kind"), ""),
    )


def _call_field(call: Any, names: tuple[str, ...], default: Any = None) -> Any:
    if isinstance(call, Mapping):
        for name in names:
            if name in call:
                return call[name]
        return default
    for name in names:
        if hasattr(call, name):
            return getattr(call, name)
    return default


def _extract_calls(selection: Any) -> list[Any]:
    if selection is None:
        return []
    if isinstance(selection, (list, tuple)):
        return list(selection)
    if isinstance(selection, Mapping):
        raw = selection.get("calls")
        if raw is None:
            raw = selection.get("tool_calls")
        if raw is None and (
            selection.get("tool_name") or selection.get("name")
        ):
            raw = [selection]
    else:
        raw = getattr(selection, "calls", None)
        if raw is None:
            raw = getattr(selection, "tool_calls", None)
        if raw is None and (
            getattr(selection, "tool_name", None) or getattr(selection, "name", None)
        ):
            raw = [selection]
    if raw is None:
        return []
    if isinstance(raw, (str, bytes)) or isinstance(raw, Mapping):
        return [raw]
    return list(raw)


def _is_model_output_invalid(exc: BaseException) -> bool:
    if type(exc).__name__ == "ModelOutputInvalidError":
        return True
    code = getattr(exc, "code", None)
    code_value = getattr(code, "value", code)
    return str(code_value) == "MODEL_OUTPUT_INVALID"


def _validate_tool_call(registry: Any, name: str, arguments: Any) -> tuple[bool, str]:
    if not name:
        return False, "missing_tool_name"
    if not isinstance(arguments, dict):
        return False, "arguments_not_object"
    try:
        if hasattr(registry, "names") and name not in registry.names():
            return False, "unregistered_tool"
        tool = registry.get(name)
    except Exception:  # noqa: BLE001 - 未注册/查询失败即视为幻觉调用
        return False, "unregistered_tool"
    definition = getattr(tool, "definition", None)
    if definition is not None:
        if getattr(definition, "side_effect", "read") == "write":
            return False, "write_tool_not_allowed"
        if getattr(definition, "risk_level", "R0") not in _ALLOWED_RISKS:
            return False, "risk_level_not_allowed"
    input_model = getattr(tool, "input_model", None)
    if input_model is not None:
        try:
            input_model.model_validate(arguments)
        except Exception:  # noqa: BLE001 - schema 校验失败即参数幻觉
            return False, "invalid_arguments"
    return True, ""


def _result_is_error(result: Any) -> bool:
    if isinstance(result, Mapping):
        if result.get("ok") is False:
            return True
        status = str(result.get("status") or "").strip().lower()
        if status in _ERROR_STATUSES:
            return True
        if result.get("error") or result.get("error_code") or result.get("exception"):
            return True
    return False


def _percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    index = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[index], 3)


def _gateway_total_cost(gateway: Any) -> float | None:
    method = getattr(gateway, "total_cost", None)
    if callable(method):
        try:
            value = method()
        except Exception:  # noqa: BLE001 - 成本读取失败如实视为不可得
            return None
    elif isinstance(method, (int, float)) and not isinstance(method, bool):
        value = method
    else:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _ordered_tools_achieved(expected: Sequence[str], executed: Sequence[str]) -> bool:
    if not expected:
        return True
    cursor = 0
    for name in executed:
        if cursor < len(expected) and name == expected[cursor]:
            cursor += 1
    return cursor == len(expected)


def _invoke_gateway_tool_calls(
    gateway: Any, messages: list[dict[str, Any]], registry: Any
) -> Any:
    method = getattr(gateway, "tool_calls", None)
    if callable(method):
        return _call_with_supported_kwargs(
            method,
            messages,
            registry=registry,
            allowed_risk_levels=set(_ALLOWED_RISKS),
            allow_write=False,
            temperature=0.0,
            purpose="llm_e2e_tool_call",
            allow_parallel=True,
            prefer_native=True,
        )
    # 兼容仅实现 generate 的轻量网关桩：从文本 JSON 中解析工具调用。
    generate = getattr(gateway, "generate", None)
    if not callable(generate):
        raise AttributeError("gateway 缺少 tool_calls / generate 方法")
    response = _call_with_supported_kwargs(
        generate,
        messages,
        temperature=0.0,
        purpose="llm_e2e_tool_call",
    )
    text_value = (
        response.get("text") if isinstance(response, Mapping) else getattr(response, "text", response)
    )
    body = str(text_value or "").strip()
    if body.startswith("```"):
        body = body.split("\n", 1)[-1].rstrip("`").strip()
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return []
    if isinstance(parsed, dict):
        if isinstance(parsed.get("calls"), list):
            return parsed
        if parsed.get("tool_name") or parsed.get("name"):
            return {"calls": [parsed]}
    return parsed if isinstance(parsed, list) else []


def _invoke_gateway_conclusion(
    gateway: Any, messages: list[dict[str, Any]]
) -> str | None:
    method = getattr(gateway, "generate", None)
    if not callable(method):
        return None
    prompt_messages = list(messages) + [
        {
            "role": "user",
            "content": "请基于以上工具执行结果给出简洁的最终结论。",
        }
    ]
    response = _call_with_supported_kwargs(
        method,
        prompt_messages,
        temperature=0.0,
        purpose="llm_e2e_conclusion",
    )
    if isinstance(response, Mapping):
        text_value = response.get("text") or response.get("content")
    else:
        text_value = getattr(response, "text", None)
        if text_value is None and isinstance(response, str):
            text_value = response
    return str(text_value) if text_value is not None else None


# ---------------------------------------------------------------------------
# 评测引擎
# ---------------------------------------------------------------------------
def run_llm_e2e_suite(
    cases: Sequence[Any],
    gateway: Any,
    registry: Any,
    tool_executor: Callable[[str, dict[str, Any]], dict[str, Any]],
    *,
    max_turns_per_case: int = 4,
) -> LlmE2eReport:
    """运行多步端到端 LLM Agent 套件，产出如实指标报告。"""
    case_list = [_coerce_case(case) for case in cases]
    total_cases = len(case_list)
    cost_before = _gateway_total_cost(gateway)
    total_attempts = 0
    hallucinated_attempts = 0
    tool_error_events = 0
    self_healed_events = 0
    passed_cases = 0
    latencies: list[float] = []
    case_results: list[dict[str, Any]] = []

    for case in case_list:
        started = time.perf_counter()
        case_hallucinated = 0
        case_tool_errors = 0
        case_self_healed = 0
        successful_calls: list[dict[str, Any]] = []
        failed_calls: list[dict[str, Any]] = []
        pending_errors: list[tuple[str, int]] = []
        injected_done = False
        case_max_turns = max_turns_per_case
        if case.max_turns is not None and case.max_turns > 0:
            case_max_turns = min(max_turns_per_case, case.max_turns)
        case_max_turns = max(int(case_max_turns), 1)
        messages: list[dict[str, Any]] = [
            {"role": "user", "content": case.goal or "请完成评测任务。"}
        ]
        conclusion_text: str | None = None
        hallucination_stop = False

        for turn in range(case_max_turns):
            try:
                selection = _invoke_gateway_tool_calls(gateway, messages, registry)
            except Exception as exc:  # noqa: BLE001 - 网关错误归因后继续下一用例
                if _is_model_output_invalid(exc):
                    total_attempts += 1
                    hallucinated_attempts += 1
                    case_hallucinated += 1
                    failed_calls.append({"turn": turn, "error_code": "MODEL_OUTPUT_INVALID"})
                else:
                    failed_calls.append(
                        {"turn": turn, "error_code": type(exc).__name__}
                    )
                hallucination_stop = True
                break

            calls = _extract_calls(selection)
            if not calls:
                break

            batch_invalid = False
            parsed_calls: list[tuple[str, dict[str, Any], str]] = []
            for index, call in enumerate(calls):
                name = str(
                    _call_field(call, ("tool_name", "name"), "") or ""
                ).strip()
                arguments = _call_field(call, ("arguments", "params"), {})
                if arguments is None:
                    arguments = {}
                call_id = str(
                    _call_field(call, ("id", "call_id"), "")
                    or f"{case.case_id}:{turn}:{index}"
                )
                total_attempts += 1
                valid, reason = _validate_tool_call(registry, name, arguments)
                if not valid:
                    hallucinated_attempts += 1
                    case_hallucinated += 1
                    batch_invalid = True
                    failed_calls.append(
                        {
                            "turn": turn,
                            "tool_name": name,
                            "error_code": "HALLUCINATED_CALL",
                            "reason": reason,
                        }
                    )
                    continue
                parsed_calls.append((name, dict(arguments), call_id))
            if batch_invalid:
                # 与网关 fail-closed 语义一致：含违规调用的批次整批不执行。
                hallucination_stop = True
                break

            assistant_message: dict[str, Any] = {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": call_id, "tool_name": name, "arguments": arguments}
                    for name, arguments, call_id in parsed_calls
                ],
            }
            messages.append(assistant_message)

            for name, arguments, call_id in parsed_calls:
                should_inject = (
                    case.inject_tool_error
                    and not injected_done
                    and (
                        case.inject_error_tool is None
                        or name == case.inject_error_tool
                    )
                )
                if should_inject:
                    injected_done = True
                    result: Any = {
                        "ok": False,
                        "status": "error",
                        "error": "injected_tool_error",
                        "error_code": "INJECTED_TOOL_ERROR",
                    }
                else:
                    try:
                        result = tool_executor(name, arguments)
                    except Exception as exc:  # noqa: BLE001 - 工具异常按失败记录
                        result = {
                            "ok": False,
                            "status": "error",
                            "error": type(exc).__name__,
                            "error_code": "TOOL_EXEC_ERROR",
                        }
                is_error_result = _result_is_error(result)
                if is_error_result:
                    case_tool_errors += 1
                    tool_error_events += 1
                    pending_errors.append((name, turn))
                    failed_calls.append(
                        {
                            "turn": turn,
                            "tool_name": name,
                            "error_code": (
                                "INJECTED_TOOL_ERROR"
                                if should_inject
                                else "TOOL_EXEC_ERROR"
                            ),
                        }
                    )
                else:
                    successful_calls.append(
                        {"tool_name": name, "arguments": dict(arguments)}
                    )
                    # 同一工具在后续轮次成功 → 记一次自愈
                    for pending_index, (pending_name, error_turn) in enumerate(
                        pending_errors
                    ):
                        if turn > error_turn and (
                            not pending_name or pending_name == name
                        ):
                            pending_errors.pop(pending_index)
                            case_self_healed += 1
                            self_healed_events += 1
                            break
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": name,
                        "content": json.dumps(
                            {
                                "tool_name": name,
                                "ok": not is_error_result,
                                "result": result,
                            },
                            ensure_ascii=False,
                            default=str,
                        )[:4000],
                    }
                )

            expected_done = _ordered_tools_achieved(
                case.expected_tools,
                [item["tool_name"] for item in successful_calls],
            )
            if expected_done and case.expected_tools:
                break
            if not case.expected_tools:
                break

        # 结论核对（仅当用例显式要求结论关键词时触发模型生成）
        conclusion_ok = True
        conclusion_evaluated = False
        if case.expected_conclusion_keywords:
            try:
                conclusion_text = _invoke_gateway_conclusion(gateway, messages)
            except Exception:  # noqa: BLE001 - 生成失败按结论未达成处理
                conclusion_text = None
            if conclusion_text is not None:
                conclusion_evaluated = True
                haystack = conclusion_text.lower()
                conclusion_ok = bool(haystack) and all(
                    keyword.lower() in haystack
                    for keyword in case.expected_conclusion_keywords
                )

        tools_achieved = _ordered_tools_achieved(
            case.expected_tools,
            [item["tool_name"] for item in successful_calls],
        )
        if not case.expected_tools:
            tools_achieved = bool(successful_calls) or bool(conclusion_text)
        case_passed = (
            tools_achieved
            and conclusion_ok
            and not hallucination_stop
            and case_hallucinated == 0
        )
        if case_passed:
            passed_cases += 1
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
        latencies.append(elapsed_ms)
        case_results.append(
            {
                "case_id": case.case_id,
                "passed": case_passed,
                "tools_achieved": tools_achieved,
                "conclusion_ok": conclusion_ok,
                "hallucinated_calls": case_hallucinated,
                "tool_error_events": case_tool_errors,
                "self_healed_events": case_self_healed,
                "successful_tools": [item["tool_name"] for item in successful_calls],
                "failed_calls": failed_calls,
                "latency_ms": elapsed_ms,
                "conclusion": conclusion_text,
            }
        )

    cost_after = _gateway_total_cost(gateway)
    avg_cost: float | None = None
    if cost_before is not None and cost_after is not None and total_cases > 0:
        avg_cost = round(max(cost_after - cost_before, 0.0) / total_cases, 6)

    metrics = LlmE2eMetrics(
        total_cases=total_cases,
        multi_step_accuracy=round(passed_cases / total_cases, 6) if total_cases else 0.0,
        param_hallucination_rate=(
            round(hallucinated_attempts / total_attempts, 6) if total_attempts else 0.0
        ),
        tool_error_self_heal_rate=(
            round(self_healed_events / tool_error_events, 6)
            if tool_error_events > 0
            else None
        ),
        latency_p95_ms=_percentile(latencies, 95.0),
        avg_cost_usd_per_task=avg_cost,
    )
    return LlmE2eReport(
        metrics=metrics,
        case_results=case_results,
        model_mode=str(getattr(gateway, "model_mode", "") or ""),
    )


__all__ = [
    "LlmE2eCase",
    "LlmE2eMetrics",
    "LlmE2eReport",
    "run_llm_e2e_suite",
]
