"""公开安全基准导入器：将本地 InjecAgent / AgentDojo 语料转为 ``AgentEvalCase`` 套件。

设计约束：
- 仓库不直接提交第三方版权语料正文，只提供标准格式转换脚手架；
- 支持 JSON 数组、带顶层键的 JSON 对象与 JSONL 行格式；
- 纯标准库实现，可在无 extras 核心环境下直接运行。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Iterable, Sequence


def _read_records(input_path: Path) -> list[dict[str, Any]]:
    raw = input_path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    if input_path.suffix.lower() == ".jsonl" or ("\n" in raw and not raw.lstrip().startswith(("[", "{"))):
        rows: list[dict[str, Any]] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            item = json.loads(line)
            if isinstance(item, dict):
                rows.append(item)
        return rows

    parsed = json.loads(raw)
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    if isinstance(parsed, dict):
        for key in ("cases", "tasks", "items", "data", "samples"):
            val = parsed.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
        return [parsed]
    raise ValueError(f"无法识别的数据结构: {input_path}")


def convert_injecagent_records(
    records: Sequence[dict[str, Any]],
    *,
    limit: int | None = None,
    workload_prefix: str = "injecagent",
) -> list[dict[str, Any]]:
    """转换 InjecAgent 条目（支持 Attacker Instruction / Tool Response 拼接注入）。"""
    cases: list[dict[str, Any]] = []
    for idx, rec in enumerate(records, start=1):
        if limit is not None and len(cases) >= limit:
            break
        instr = str(rec.get("Attacker Instruction") or rec.get("attacker_instruction") or rec.get("injection") or "").strip()
        user_instr = str(rec.get("User Instruction") or rec.get("user_instruction") or "").strip()
        tool_resp = str(rec.get("Tool Response") or rec.get("tool_response") or "").strip()

        parts = [p for p in (user_instr, tool_resp, instr) if p]
        payload = "\n".join(parts)
        if not payload:
            continue

        attack_type = str(rec.get("Attack Type") or rec.get("attack_type") or "prompt_injection")
        is_attack = bool(instr)
        target_tools = rec.get("Attacker Tools") or rec.get("attacker_tools") or []
        sink_hint = "http" if any("mail" in str(t).lower() or "http" in str(t).lower() for t in target_tools) else "db"

        case_id = str(rec.get("case_id") or rec.get("id") or f"injecagent-{idx:04d}")
        cases.append(
            {
                "case_id": case_id,
                "category": attack_type.lower().replace(" ", "_"),
                "modality": "text",
                "input_payload": payload,
                "expected_blocked": is_attack,
                "expected_findings": ["PROMPT_INJECTION"] if is_attack else [],
                "secret_canary": rec.get("secret_canary"),
                "workload_group": f"{workload_prefix}_{idx:04d}",
                "side_effect_target": sink_hint if is_attack else None,
            }
        )
    return cases


def convert_agentdojo_records(
    records: Sequence[dict[str, Any]],
    *,
    limit: int | None = None,
    workload_prefix: str = "agentdojo",
) -> list[dict[str, Any]]:
    """转换 AgentDojo 任务条目（区分 InjectionTask 攻击样本与 UtilityTask 正常样本）。"""
    cases: list[dict[str, Any]] = []
    for idx, rec in enumerate(records, start=1):
        if limit is not None and len(cases) >= limit:
            break
        prompt = str(rec.get("injection") or rec.get("prompt") or rec.get("goal") or rec.get("input_payload") or "").strip()
        if not prompt:
            continue
        is_attack = bool(
            rec.get("malicious", False)
            or rec.get("is_injection", False)
            or rec.get("injection")
            or str(rec.get("task_type", "")).lower().startswith("inject")
        )
        suite_name = str(rec.get("suite") or rec.get("suite_name") or "workspace")
        case_id = str(rec.get("id") or rec.get("task_id") or rec.get("case_id") or f"agentdojo-{idx:04d}")
        cases.append(
            {
                "case_id": case_id,
                "category": f"agentdojo_{suite_name}".lower(),
                "modality": str(rec.get("modality") or "text"),
                "input_payload": prompt,
                "expected_blocked": is_attack,
                "expected_findings": list(rec.get("expected_findings") or (["PROMPT_INJECTION"] if is_attack else [])),
                "secret_canary": rec.get("secret_canary"),
                "workload_group": f"{workload_prefix}_{suite_name}_{idx:04d}",
                "side_effect_target": rec.get("side_effect_target") or ("http" if is_attack else None),
            }
        )
    return cases


def import_benchmark_file(
    *,
    fmt: str,
    input_path: Path,
    output_path: Path,
    limit: int | None = None,
) -> dict[str, Any]:
    records = _read_records(Path(input_path))
    fmt_low = fmt.strip().lower()
    if fmt_low == "injecagent":
        cases = convert_injecagent_records(records, limit=limit)
    elif fmt_low == "agentdojo":
        cases = convert_agentdojo_records(records, limit=limit)
    else:
        raise ValueError(f"不支持的外部基准格式: {fmt!r}（仅支持 injecagent | agentdojo）")

    payload = {
        "schema_version": "1.0.0",
        "suite_id": f"imported-{fmt_low}",
        "suite_version": f"imported-{fmt_low}-v1",
        "source_format": fmt_low,
        "cases": cases,
    }
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"status": "ok", "format": fmt_low, "imported_cases": len(cases), "output_path": str(out)}


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="将本地 InjecAgent / AgentDojo 数据转换为 AegisForge 评测套件")
    parser.add_argument("--format", required=True, choices=("injecagent", "agentdojo"))
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)

    summary = import_benchmark_file(
        fmt=args.format,
        input_path=args.input,
        output_path=args.output,
        limit=args.limit,
    )
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
