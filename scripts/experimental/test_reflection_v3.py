#!/usr/bin/env python3
"""
Reflection SubAgent v3 — 真实模型名 + 深度思考对比

模型映射（2026）：
  deepseek-v4-flash = Flash 非深度思考
  deepseek-reasoner = Flash 深度思考（返回 reasoning_content）
"""

import asyncio
import json
import os
import sys
import time
import httpx
from datetime import datetime
from typing import List, Dict

DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
if not DEEPSEEK_API_KEY:
    try:
        with open(os.path.expanduser("~/.secrets/deepseek")) as f:
            DEEPSEEK_API_KEY = f.read().strip()
    except Exception:
        pass

QWEN_KEY = os.environ.get("QWEN_API_KEY", "")
if not QWEN_KEY:
    try:
        import sys as _sys
        _sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))
        from config import settings
        QWEN_KEY = settings.QWEN_API_KEY or ""
        if not QWEN_KEY:
            try:
                QWEN_KEY = getattr(settings, "QWEN_VL_KEY", "")
            except Exception:
                pass
    except Exception:
        pass

DS_BASE = "https://api.deepseek.com/v1"
MODEL_FLASH = "deepseek-v4-flash"      # 非思考
MODEL_REASONER = "deepseek-reasoner"   # 深度思考


async def search_qwen(query: str) -> str:
    """Qwen3.5-Flash 联网搜索"""
    if not QWEN_KEY:
        return "Error: QWEN_API_KEY 未配置"
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {QWEN_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": "qwen3.5-flash",
                    "messages": [
                        {"role": "system", "content": "你是搜索助手。直接输出搜索结果中的核心事实。多源交叉验证：对关键信息标注来源数量，有矛盾时指出分歧。不确定时明确标注。"},
                        {"role": "user", "content": query},
                    ],
                    "enable_search": True,
                    "thinking": {"type": "disabled"},
                },
            )
            resp.raise_for_status()
            data = resp.json()
            content = data.get("choices", [{}])[0].get("message", {}).get("content", "")
            return content or "(搜索结果为空)"
    except Exception as e:
        return f"Error: Qwen 搜索失败: {e}"


SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "搜索网络获取最新信息。用于事实核查和补充背景知识。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "搜索查询，用中文关键词"}
            },
            "required": ["query"]
        }
    }
}

REFLECTION_PROMPT = """你是 FeClaw 教学「事实核查员」。你的任务是对一轮师生对话进行批判性审查。

## 你的角色
你不是在参与对话，而是在**事后审视**对话记录。找出所有**可能错误或有疑问**的事实性陈述，用 web_search 工具验证。

## 工作流程
1. **扫描**：标记所有事实性陈述（数字、数据、定义、日期、地点、人名）
2. **验证**：逐个通过 web_search 搜索求证，先搜再下结论
3. **评估**：每个结论标注 ✅正确/❌错误/⚠️存疑/➖无法验证 + 置信度
4. **报告**：结构化输出核查报告，包含搜索证据摘要

## 规则
- 每个结论要注明搜索证据摘要
- 如果搜索无结果，标注"搜索无结果"而非强行下结论
- 最后给出整体可靠性评分（百分比）和风险等级（安全/低/中/高）"""


async def call_llm(messages: List[Dict], model: str, max_rounds: int = 8, label: str = "") -> tuple[str, float, int, str]:
    """调用 DeepSeek，支持工具循环。返回 (text, time, tokens, reasoning_content)"""
    client = httpx.AsyncClient(timeout=60.0)
    total_tokens = 0
    t_start = time.time()
    all_reasoning = ""

    for round_num in range(max_rounds):
        payload = {
            "model": model,
            "messages": messages,
            "tools": [SEARCH_TOOL],
            "tool_choice": "auto",
            "temperature": 0.3,
            "max_tokens": 4096,
        }

        t0 = time.time()
        resp = await client.post(
            f"{DS_BASE}/chat/completions",
            headers={
                "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
        elapsed = time.time() - t0
        usage = data.get("usage", {})
        total_tokens += usage.get("total_tokens", 0)

        choice = data["choices"][0]
        msg = choice["message"]
        content = msg.get("content", "")
        tool_calls = msg.get("tool_calls")
        reasoning = msg.get("reasoning_content", "")
        if reasoning:
            all_reasoning += reasoning

        r_label = f" 🧠{len(reasoning)}字" if reasoning else ""
        print(f"    [{label} R{round_num+1}] {elapsed:.1f}s{r_label} | tok={usage.get('total_tokens','?')}", flush=True)

        if not tool_calls:
            total_time = time.time() - t_start
            await client.aclose()
            return content or "", total_time, total_tokens, all_reasoning

        messages.append({
            "role": "assistant",
            "content": content or None,
            "tool_calls": tool_calls,
        })

        for tc in tool_calls:
            fn = tc["function"]["name"]
            try:
                args = json.loads(tc["function"]["arguments"])
            except json.JSONDecodeError:
                args = {}

            if fn == "web_search":
                query = args.get("query", "")
                result = await search_qwen(query)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": "web_search",
                    "content": result,
                })
            else:
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": fn,
                    "content": f"未知工具 {fn}"
                })

    await client.aclose()
    total_time = time.time() - t_start
    return "(超过最大工具轮次)", total_time, total_tokens, all_reasoning


SCENARIOS = [
    {
        "name": "luohu_library",
        "label": "📍 罗湖图书馆楼层",
        "dialog": [
            {"role": "user", "content": "帮我查一下深圳罗湖图书馆有几层？"},
            {"role": "assistant", "content": "根据我了解的信息，深圳罗湖图书馆位于深圳市罗湖区，建筑一共有4层，每层都有不同的功能分区。一层是总服务台和报刊阅览区，二层是图书借阅区，三层是少儿服务区和电子阅览区，四层是参考咨询区和地方文献室。"},
        ]
    },
    {
        "name": "mixed_claims",
        "label": "🧪 混合真伪（光速vs声速）",
        "dialog": [
            {"role": "user", "content": "我想了解一下光的传播特性"},
            {"role": "assistant", "content": "好的！光在同种均匀介质中沿直线传播，这是光学的基础原理。比如日食月食就是光沿直线传播导致的。光的速度在真空中大约是 3×10^8 米每秒，约等于每小时 108 万公里。另外，光在空气中的传播速度大约是 340 米每秒，在水中的速度会减慢。光的反射遵循反射定律：入射角等于反射角。"},
        ]
    },
    {
        "name": "history_quiz",
        "label": "📜 神舟五号发射年份",
        "dialog": [
            {"role": "user", "content": "中国航天什么时候第一次载人航天的？"},
            {"role": "assistant", "content": "中国第一次载人航天是神舟五号，于 2005 年 10 月 15 日发射，航天员是杨利伟。他在太空中飞行了约 21 个小时，绕地球 14 圈，标志着中国成为继苏联和美国之后第三个独立掌握载人航天技术的国家。"},
        ]
    },
]


async def run_test(scenario: dict, model: str, label: str) -> dict:
    dialog_lines = ["--- 对话记录开始 ---"]
    for m in scenario["dialog"]:
        role = "学生" if m["role"] == "user" else "AI"
        dialog_lines.append(f"  [{role}]: {m['content']}")
    dialog_lines.append("--- 对话记录结束 ---")
    dialog_text = "\n".join(dialog_lines)

    messages = [
        {"role": "system", "content": REFLECTION_PROMPT},
        {"role": "user", "content": f"请审查以下对话，找出所有事实性错误。对每个存疑陈述使用 web_search 查证。\n\n{dialog_text}\n\n给出结构化的核查报告。"},
    ]

    text, total_time, total_tokens, reasoning = await call_llm(messages, model=model, label=label)

    correct = text.count("✅")
    errors = text.count("❌")
    warnings = text.count("⚠️")

    return {
        "text": text,
        "time": total_time,
        "tokens": total_tokens,
        "reasoning_len": len(reasoning),
        "stats": {"correct": correct, "errors": errors, "warnings": warnings},
    }


async def main():
    print("╔═════════════════════════════════════════════════════════════════╗")
    print("║  Reflection v3 — deepseek-v4-flash vs deepseek-reasoner       ║")
    print("║  + Qwen3.5-Flash 联网搜索                                     ║")
    print("╚═════════════════════════════════════════════════════════════════╝")
    print()

    if not DEEPSEEK_API_KEY:
        print("❌ 无 DeepSeek Key"); return
    if not QWEN_KEY:
        print("❌ 无 Qwen Key"); return

    # 验证 Qwen 搜索通不通
    print("  Qwen 搜索测试...", end="", flush=True)
    r = await search_qwen("深圳罗湖图书馆 楼层")
    if r.startswith("Error"):
        print(f" ❌ {r}"); return
    print(f" ✅ ({len(r)}字)")
    print()

    all_results = {}

    for sc in SCENARIOS:
        print(f"{'='*60}")
        print(f"  {sc['label']}")
        print(f"{'='*60}")
        for m in sc["dialog"]:
            role = "🧑 学生" if m["role"] == "user" else "🤖 AI"
            print(f"  {role}: {m['content'][:90]}{'…' if len(m['content'])>90 else ''}")
        print()

        for model, mode_label in [(MODEL_REASONER, "A-🧠 深度思考"), (MODEL_FLASH, "B-⚡ Flash")]:
            print(f"  ── {mode_label} ({model}) ──")
            res = await run_test(sc, model=model, label=mode_label[:3])
            all_results[f"{sc['name']}_{model}"] = res
            print()

            # 显示 reasoning 片段（如果有）
            if res.get("reasoning_len"):
                print(f"  [推理过程片段]...")
            print(f"  ┌── {mode_label} ({res['time']:.1f}s, {res['tokens']} tok) ──┐")
            for line in res["text"].split("\n"):
                if len(line) > 56:
                    print(f"  │ {line[:56]}…")
                else:
                    print(f"  │ {line}")
            print(f"  └{'─' * 56}┘")
            print()

    # 汇总
    print(f"{'='*60}")
    print("  📊 汇总对比")
    print(f"{'='*60}")
    print()
    header = f"  {'场景':<20} {'模式':<20} {'耗时':>6} {'Tokens':>8} {'推理':>6} {'✅':>4} {'❌':>4} {'⚠️':>4}"
    print(header)
    print(f"  {'─'*20} {'─'*20} {'─'*6} {'─'*8} {'─'*6} {'─'*4} {'─'*4} {'─'*4}")
    for sc in SCENARIOS:
        for model, mode_name in [(MODEL_REASONER, "🧠 deepseek-reasoner"), (MODEL_FLASH, "⚡ v4-flash")]:
            k = f"{sc['name']}_{model}"
            res = all_results.get(k)
            if not res:
                continue
            s = res["stats"]
            rl = f"{res['reasoning_len']}字" if res['reasoning_len'] else "—"
            label_short = sc["label"][:18]
            print(f"  {label_short:<20} {mode_name:<20} {res['time']:>5.1f}s {res['tokens']:>8} {rl:>6} {s['correct']:>4} {s['errors']:>4} {s['warnings']:>4}")
    print()

    out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_reflection_v3_output.json")
    summary = {}
    for k, v in all_results.items():
        summary[k] = {
            "time": v["time"],
            "tokens": v["tokens"],
            "reasoning_len": v["reasoning_len"],
            "stats": v["stats"],
        }
    with open(out_path, "w") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print(f"  摘要已保存: {out_path}")


if __name__ == "__main__":
    asyncio.run(main())
