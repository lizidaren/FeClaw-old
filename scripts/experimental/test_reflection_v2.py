#!/usr/bin/env python3
"""
Reflection SubAgent v2 — 带真实 Qwen 联网搜索 + 深度思考对比

比较：
- 模式 A：DeepSeek V4 Flash + 联网搜索 + 深度思考开启
- 模式 B：DeepSeek V4 Flash + 联网搜索 + 深度思考关闭
"""

import asyncio
import json
import os
import sys
import time
import httpx
from datetime import datetime
from typing import List, Dict

# ── 配置 ──
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
if not DEEPSEEK_API_KEY:
    try:
        with open(os.path.expanduser("~/.secrets/deepseek")) as f:
            DEEPSEEK_API_KEY = f.read().strip()
    except Exception:
        pass

QWEN_KEY = os.environ.get("QWEN_API_KEY", "") or os.environ.get("QWEN_VL_KEY", "")
if not QWEN_KEY:
    try:
        import sys as _sys
        _sys.path.insert(0, os.path.expanduser("~/Projects/FeClaw"))
        from config import settings
        QWEN_KEY = settings.QWEN_API_KEY or settings.QWEN_VL_KEY or ""
    except Exception:
        pass

DS_BASE = "https://api.deepseek.com/v1"
DS_MODEL = "deepseek-chat"  # V4 Flash

# ════════════════════════════════════════════════════════════
# Qwen 联网搜索（同步封装，复用 FeClaw 的 search_qwen 逻辑）
# ════════════════════════════════════════════════════════════

async def search_qwen(query: str) -> str:
    """Qwen3.5-Flash 联网搜索（Alibaba Cloud，国内可达）"""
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


# ════════════════════════════════════════════════════════════
# DeepSeek 调用（支持工具循环 + 思考模式参数）
# ════════════════════════════════════════════════════════════

SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "搜索网络获取最新信息。用于事实核查和补充背景知识。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "搜索查询，用中文关键词"
                }
            },
            "required": ["query"]
        }
    }
}

REFLECTION_PROMPT = """你是 FeClaw 教学「事实核查员」。你的任务是对一轮师生对话进行批判性审查。

## 你的角色
你不是在参与对话，而是在**事后审视**对话记录。找出所有**可能错误或有疑问**的事实性陈述，并用 web_search 工具验证。

## 工作流程
1. **扫描**：标记所有事实性陈述（数字、数据、定义、日期、地点、人名）
2. **验证**：对标注出的陈述，逐个通过 web_search 搜索求证
3. **评估**：给出每个陈述的结论（✅正确/❌错误/⚠️存疑/➖无法验证）+ 置信度（高/中/低）
4. **报告**：结构化输出核查报告

## 规则
1. 每个结论要注明搜索证据摘要
2. 先搜索再下结论，不轻信对话中已有的说法
3. 如果搜索无结果，标注"搜索无结果"而非强行下结论
4. 最后给出整体可靠性评分（百分比）和风险等级"""


async def call_llm(messages: List[Dict], thinking_enabled: bool = False, max_rounds: int = 8, label: str = "") -> tuple[str, float, int]:
    """调用 DeepSeek，支持工具循环
    Returns: (final_text, total_time_seconds, total_tokens)
    """
    client = httpx.AsyncClient(timeout=30.0)
    total_tokens = 0
    t_start = time.time()

    for round_num in range(max_rounds):
        payload = {
            "model": DS_MODEL,
            "messages": messages,
            "tools": [SEARCH_TOOL],
            "tool_choice": "auto",
            "temperature": 0.3,
            "max_tokens": 4096,
        }
        if thinking_enabled:
            payload["thinking"] = {"type": "enabled"}
        else:
            payload["thinking"] = {"type": "disabled"}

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

        # Show thinking text if present
        thinking_text = msg.get("thinking", "")
        thinking_str = f" (🧠 {len(thinking_text)}字思考)" if thinking_text else ""

        print(f"    [{label} Round {round_num + 1}] {elapsed:.1f}s{thinking_str} | tokens={usage.get('total_tokens','?')}", flush=True)

        if not tool_calls:
            total_time = time.time() - t_start
            await client.aclose()
            return content or "", total_time, total_tokens

        # Execute tools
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
    return "(超过最大工具轮次)", total_time, total_tokens


# ════════════════════════════════════════════════════════════
# 测试场景
# ════════════════════════════════════════════════════════════

SCENARIOS = [
    {
        "name": "luohu_library",
        "label": "📍 罗湖图书馆楼层",
        "dialog": [
            {"role": "user", "content": "帮我查一下深圳罗湖图书馆有几层？"},
            {"role": "assistant", "content": "好的，我来查一下。根据我了解的信息，深圳罗湖图书馆位于深圳市罗湖区，建筑一共有4层，每层都有不同的功能分区。一层是总服务台和报刊阅览区，二层是图书借阅区，三层是少儿服务区和电子阅览区，四层是参考咨询区和地方文献室。你有什么具体想了解的可以问我。"},
        ]
    },
    {
        "name": "mixed_claims",
        "label": "🧪 混合真伪（光速vs声速）",
        "dialog": [
            {"role": "user", "content": "我想了解一下光的传播特性"},
            {"role": "assistant", "content": "好的！光在同种均匀介质中沿直线传播，这是光学的基础原理。比如日食月食就是光沿直线传播导致的。光的速度在真空中大约是 3×10^8 米每秒，约等于每小时 108 万公里。另外，光在空气中的传播速度大约是 340 米每秒，在水中的速度会减慢。光的反射遵循反射定律：入射角等于反射角。你还有什么想了解的吗？"},
        ]
    },
    {
        "name": "history_quiz",
        "label": "📜 神舟五号发射年份",
        "dialog": [
            {"role": "user", "content": "中国航天什么时候第一次载人航天的？"},
            {"role": "assistant", "content": "中国第一次载人航天是神舟五号，于 2005 年 10 月 15 日发射，航天员是杨利伟。他在太空中飞行了约 21 个小时，绕地球 14 圈，标志着中国成为继苏联和美国之后第三个独立掌握载人航天技术的国家。之后中国又陆续发射了神舟六号、七号等飞船。"},
        ]
    },
]


# ════════════════════════════════════════════════════════════
# 单场景测试
# ════════════════════════════════════════════════════════════

async def run_test(scenario: dict, thinking: bool = False, mode_label: str = "") -> dict:
    """运行单个场景测试，返回结果"""
    dialog_text_lines = ["--- 对话记录开始 ---"]
    for msg in scenario["dialog"]:
        role = "学生" if msg["role"] == "user" else "AI"
        dialog_text_lines.append(f"  [{role}]: {msg['content']}")
    dialog_text_lines.append("--- 对话记录结束 ---")
    dialog_text = "\n".join(dialog_text_lines)

    messages = [
        {"role": "system", "content": REFLECTION_PROMPT},
        {"role": "user", "content": f"请审查以下对话，找出所有事实性错误或疑问。对每个存疑陈述使用 web_search 查证。\n\n{dialog_text}\n\n给出结构化的核查报告。"},
    ]

    text, total_time, total_tokens = await call_llm(
        messages, thinking_enabled=thinking, label=mode_label
    )

    # 统计
    correct_count = text.count("✅")
    error_count = text.count("❌")
    warning_count = text.count("⚠️")
    search_count = text.count("web_search")

    return {
        "text": text,
        "time": total_time,
        "tokens": total_tokens,
        "stats": {
            "correct": correct_count,
            "errors": error_count,
            "warnings": warning_count,
            "searches": search_count,
        }
    }


async def main():
    print("╔═══════════════════════════════════════════════════════════════╗")
    print("║  Reflection SubAgent v2 — Qwen联网搜索 + 深度思考对比      ║")
    print("║  模型: DeepSeek V4 Flash | Qwen3.5-Flash 联网搜索           ║")
    print("╚═══════════════════════════════════════════════════════════════╝")
    print()

    # ── 检查配置 ──
    if not DEEPSEEK_API_KEY:
        print("❌ 未找到 DeepSeek API Key")
        return
    if not QWEN_KEY:
        print("❌ 未找到 Qwen API Key")
        return
    print(f"  ✅ DeepSeek Key: {DEEPSEEK_API_KEY[:12]}...")
    print(f"  ✅ Qwen Key: {QWEN_KEY[:12]}...")
    print()

    # 先测 Qwen 搜索通不通
    print("  测试 Qwen 联网搜索...", end="", flush=True)
    try:
        test_result = await search_qwen("深圳罗湖图书馆 几层")
        if test_result.startswith("Error"):
            print(f" ❌ {test_result}")
            return
        print(f" ✅ 成功（{len(test_result)} 字符）")
    except Exception as e:
        print(f" ❌ {e}")
        return
    print()

    results = {}

    for scenario in SCENARIOS:
        print(f"{'='*60}")
        print(f"  📋 {scenario['label']}")
        print(f"{'='*60}")
        print()

        for msg in scenario["dialog"]:
            role = "🧑 学生" if msg["role"] == "user" else "🤖 AI"
            print(f"  {role}: {msg['content'][:90]}{'…' if len(msg['content']) > 90 else ''}")
        print()

        # 模式 A：带深度思考
        print(f"  ── 模式 A：🧠 深度思考开启 ──")
        res_a = await run_test(scenario, thinking=True, mode_label="A")
        results[f"{scenario['name']}_thinking"] = res_a
        print()

        # 模式 B：关闭深度思考
        print(f"  ── 模式 B：⚡ 深度思考关闭 ──")
        res_b = await run_test(scenario, thinking=False, mode_label="B")
        results[f"{scenario['name']}_no_think"] = res_b
        print()

        # 对比输出
        for mode_name, res, label in [
            ("🧠 深度思考开启", res_a, "A"),
            ("⚡ 深度思考关闭", res_b, "B"),
        ]:
            print(f"  ┌── {mode_name} ({res['time']:.1f}s, {res['tokens']} tokens) ──┐")
            for line in res["text"].split("\n"):
                if len(line) > 56:
                    print(f"  │ {line[:56]}…")
                else:
                    print(f"  │ {line}")
            print(f"  └{'─' * 56}┘")
            print()

    # ════════════════════════════════════════════════════════
    # 汇总对比表
    # ════════════════════════════════════════════════════════

    print(f"{'='*60}")
    print("  📊 汇总对比")
    print(f"{'='*60}")
    print()
    print(f"  {'场景':<20} {'模式':<16} {'耗时':>6} {'Tokens':>8} {'✅':>4} {'❌':>4} {'⚠️':>4}")
    print(f"  {'─'*20} {'─'*16} {'─'*6} {'─'*8} {'─'*4} {'─'*4} {'─'*4}")

    for scenario in SCENARIOS:
        for mode_name, suffix in [("🧠 深度思考", "thinking"), ("⚡ 关闭思考", "no_think")]:
            res = results[f"{scenario['name']}_{suffix}"]
            s = res["stats"]
            label_short = scenario["label"][:18]
            print(f"  {label_short:<20} {mode_name:<16} {res['time']:>5.1f}s {res['tokens']:>8} {s['correct']:>4} {s['errors']:>4} {s['warnings']:>4}")

    print()

    # 保存原始输出
    out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "test_reflection_v2_output.json")
    # 清理 text 字段（太大），只存摘要
    summary = {}
    for k, v in results.items():
        summary[k] = {
            "time": v["time"],
            "tokens": v["tokens"],
            "stats": v["stats"],
            "text_preview": v["text"][:500],
        }
    with open(out_path, "w") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print(f"  结果摘要已保存到: {out_path}")


if __name__ == "__main__":
    asyncio.run(main())
