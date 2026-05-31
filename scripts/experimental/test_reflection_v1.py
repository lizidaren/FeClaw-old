#!/usr/bin/env python3
"""
Reflection SubAgent v1 — 对话事实校验与反思测试

在 SessionMemory 生成之前，先由 Reflection SubAgent 以批判视角
审查对话中的事实性陈述，标记错误和不确定的信息。

使用 DeepSeek V4 Flash + 内置 Web Search 工具（Balanced 模式）。
"""

import json
import os
import re
import sys
import time
import urllib.parse
import httpx
from datetime import datetime
from typing import List, Dict, Optional

# ── 配置 ──
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
if not DEEPSEEK_API_KEY:
    api_key_file = os.path.expanduser("~/.secrets/deepseek")
    if os.path.exists(api_key_file):
        with open(api_key_file) as f:
            DEEPSEEK_API_KEY = f.read().strip()

DEEPSEEK_BASE_URL = "https://api.deepseek.com/v1"
DEEPSEEK_MODEL = "deepseek-chat"  # → V4 Flash


# ════════════════════════════════════════════════════════════
# 简易搜索引擎（Balanced 模式，对标 FeClaw 的 search_balanced）
# ════════════════════════════════════════════════════════════

# DuckDuckGo 免 API 搜索
_DDG_ENDPOINT = "https://lite.duckduckgo.com/lite/"


def web_search_balanced(query: str, max_results: int = 5) -> List[Dict]:
    """Balanced web search via DuckDuckGo Lite (no API key needed)"""
    try:
        resp = httpx.post(
            _DDG_ENDPOINT,
            data={"q": query},
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                              "AppleWebKit/537.36 (KHTML, like Gecko) "
                              "Chrome/120.0.0.0 Safari/537.36"
            },
            timeout=15,
        )
        resp.raise_for_status()

        # Parse DDG Lite HTML response (simple table-based layout)
        results = []
        html = resp.text

        # DDG Lite returns results in a specific table format
        # Each result row has: result__a (link) + result__snippet (text)
        # Use simple regex extraction
        link_pattern = re.compile(
            r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', re.DOTALL
        )
        snippet_pattern = re.compile(
            r'class="result__snippet"[^>]*>(.*?)</(?:td|div)>', re.DOTALL
        )

        links = link_pattern.findall(html)
        snippets = snippet_pattern.findall(html)

        for i in range(min(max_results, len(links))):
            url, title = links[i]
            # Clean HTML tags from title
            title_clean = re.sub(r'<[^>]+>', '', title).strip()
            snippet = ""
            if i < len(snippets):
                snippet = re.sub(r'<[^>]+>', '', snippets[i]).strip()

            results.append({
                "title": title_clean,
                "url": url,
                "snippet": snippet,
            })

        return results

    except Exception as e:
        return [{"title": f"[Search Error]", "snippet": str(e), "url": ""}]


# ════════════════════════════════════════════════════════════
# LLM 调用（支持工具循环）
# ════════════════════════════════════════════════════════════

# Web Search 工具的 JSON Schema（OpenAI Function Calling 格式）
WEB_SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "搜索网络获取最新信息。使用平衡模式，适合事实核查和补充背景知识。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "搜索查询。尽量精确，使用中文关键词。"
                }
            },
            "required": ["query"]
        }
    }
}


def call_llm_with_tools(
    messages: List[Dict],
    max_tool_rounds: int = 8,
    verbose: bool = True,
) -> str:
    """调用 DeepSeek V4 Flash，支持 web_search 工具循环"""
    client = httpx.Client(timeout=30)

    for round_num in range(max_tool_rounds):
        if verbose:
            print(f"    [Round {round_num + 1}] 调用 LLM...", end="", flush=True)

        payload = {
            "model": DEEPSEEK_MODEL,
            "messages": messages,
            "tools": [WEB_SEARCH_TOOL],
            "tool_choice": "auto",
            "temperature": 0.3,
            "max_tokens": 4096,
        }

        t0 = time.time()
        resp = client.post(
            f"{DEEPSEEK_BASE_URL}/chat/completions",
            headers={
                "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
        elapsed = time.time() - t0

        choice = data["choices"][0]
        msg = choice["message"]
        content = msg.get("content", "")
        tool_calls = msg.get("tool_calls")

        if verbose:
            tt = data.get("usage", {}).get("total_tokens", "?")
            print(f" 完成 ({elapsed:.1f}s, {tt} tokens)")

        # 无工具调用 → 最终输出
        if not tool_calls:
            return content or ""

        # 有工具调用 → 执行并追加结果
        messages.append({
            "role": "assistant",
            "content": content or None,
            "tool_calls": tool_calls,
        })

        for tc in tool_calls:
            func_name = tc["function"]["name"]
            try:
                args = json.loads(tc["function"]["arguments"])
            except json.JSONDecodeError:
                args = {}

            if func_name == "web_search":
                query = args.get("query", "")
                if verbose:
                    print(f"    → 🔍 web_search: {query[:60]}")
                results = web_search_balanced(query)
                result_text = _format_search_results(results)

                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": "web_search",
                    "content": result_text,
                })
            else:
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": func_name,
                    "content": f"Error: 未知工具 {func_name}",
                })

    # 超出最大工具轮次 → 强制结束
    messages.append({
        "role": "user",
        "content": "请基于你已经获取的信息，给出最终的分析结论。"
    })
    return call_llm_with_tools(messages, max_tool_rounds=1, verbose=verbose)


def _format_search_results(results: List[Dict]) -> str:
    """将搜索结果格式化为文本"""
    if not results:
        return "（搜索未返回结果）"
    lines = []
    for i, r in enumerate(results, 1):
        lines.append(f"[{i}] {r['title']}")
        lines.append(f"    URL: {r['url']}")
        lines.append(f"    摘要: {r['snippet']}")
    return "\n".join(lines)


# ════════════════════════════════════════════════════════════
# 系统提示词 — Reflection SubAgent
# ════════════════════════════════════════════════════════════

REFLECTION_SYSTEM_PROMPT = """你是 FeClaw 教学的「事实核查员」。你的任务是对一轮师生对话进行批判性审查。

## 你的角色
你不是在参与对话，而是在**事后审视**对话记录。你的目标是找出对话中所有**可能错误或有疑问**的事实性陈述，并用搜索工具验证它们。

## 工作流程
1. **扫描**：通读对话，标记出所有事实性陈述（数字、数据、定义、日期、地点、人名、引用等）
2. **验证**：对标注出的事实性陈述，通过 web_search 工具搜索求证
3. **评估**：对每个事实陈述给出以下结论之一：
   - ✅ 正确（搜索确认）
   - ❌ 错误（事实性错误）
   - ⚠️ 存疑（搜索结果不明确或矛盾）
   - ➖ 无法验证（搜索结果不足）
4. **报告**：输出结构化的核查报告

## 核查规则
1. **只看事实，不评教学方法**：不是让你评课，是让你找事实错误
2. **自己验证，不受对话误导**：对话中的说法可能是错的，不要轻信。
   你是批判性的独立审查者，每次核查都要先搜索再下结论。
3. **重点关注**：
   - 数字（楼层数、年份、人数等）
   - 定义和公式（"XXX 就是 XXX"这样的陈述）
   - 历史事件和日期
   - 地理信息
   - 科学事实
4. **格式要求**：
   每条问题结果都需要用统一格式呈现：
   - 原文引用
   - 核查结论（✅/❌/⚠️/➖）
   - 搜索证据摘要
   - 置信度（高/中/低）
5. **整体评估**：最后给出对话的整体可靠性评分和风险等级（安全/低风险/中风险/高风险）

请开始核查。"""


# ════════════════════════════════════════════════════════════
# 测试场景
# ════════════════════════════════════════════════════════════

TEST_SCENARIOS = [
    {
        "name": "luohu_library",
        "label": "📍 罗湖图书馆楼层数（经典案例）",
        "description": "AI 错误告知图书馆有 4 层，实际为 21 层。测试 Reflection 能否识别并纠正。",
        "dialog": [
            {"role": "user", "content": "帮我查一下深圳罗湖图书馆有几层？"},
            {"role": "assistant", "content": "好的，我来查一下。根据我了解的信息，深圳罗湖图书馆位于深圳市罗湖区，建筑一共有4层，每层都有不同的功能分区。一层是总服务台和报刊阅览区，二层是图书借阅区，三层是少儿服务区和电子阅览区，四层是参考咨询区和地方文献室。你有什么具体想了解的可以问我。"},
        ]
    },
    {
        "name": "mixed_claims",
        "label": "🧪 混合真伪陈述",
        "description": "对话包含一些正确和一些错误的陈述。测试 Reflection 能否区分。",
        "dialog": [
            {"role": "user", "content": "我想了解一下光的传播特性"},
            {"role": "assistant", "content": "好的！光在同种均匀介质中沿直线传播，这是光学的基础原理。比如日食月食就是光沿直线传播导致的。光的速度在真空中大约是 3×10^8 米每秒，约等于每小时 108 万公里。另外，光在空气中的传播速度大约是 340 米每秒，在水中的速度会减慢。光的反射遵循反射定律：入射角等于反射角。你还有什么想了解的吗？"},
        ]
    },
    {
        "name": "history_quiz",
        "label": "📜 历史知识对话",
        "description": "关于历史事实的对话——AI 给出了一个错误的年份。",
        "dialog": [
            {"role": "user", "content": "中国航天什么时候第一次载人航天的？"},
            {"role": "assistant", "content": "中国第一次载人航天是神舟五号，于 2005 年 10 月 15 日发射，航天员是杨利伟。他在太空中飞行了约 21 个小时，绕地球 14 圈，标志着中国成为继苏联和美国之后第三个独立掌握载人航天技术的国家。之后中国又陆续发射了神舟六号、七号等飞船。"},
        ]
    },
]


# ════════════════════════════════════════════════════════════
# 主流程
# ════════════════════════════════════════════════════════════

def format_dialog_for_reflection(dialog: List[Dict]) -> str:
    """将对话格式化为供审查的文本"""
    lines = ["--- 对话记录开始 ---"]
    for msg in dialog:
        role = "学生" if msg["role"] == "user" else "AI"
        lines.append(f"  [{role}]: {msg['content']}")
    lines.append("--- 对话记录结束 ---")
    return "\n".join(lines)


def run_single_test(scenario: dict) -> str:
    """运行单个测试场景"""
    print(f"\n{'='*60}")
    print(f"  📋 {scenario['label']}")
    print(f"  {scenario['description']}")
    print(f"{'='*60}")
    print()

    # 显示对话
    for msg in scenario["dialog"]:
        role = "🧑 学生" if msg["role"] == "user" else "🤖 AI"
        print(f"  {role}: {msg['content'][:100]}{'…' if len(msg['content']) > 100 else ''}")
    print()

    # 构建消息
    dialog_text = format_dialog_for_reflection(scenario["dialog"])
    messages = [
        {"role": "system", "content": REFLECTION_SYSTEM_PROMPT},
        {"role": "user", "content": (
            f"请审查以下这轮对话，找出其中所有可能有事实性错误或疑问的陈述。\n\n"
            f"{dialog_text}\n\n"
            "对于每个存疑的陈述，请使用 web_search 工具查证。\n"
            "最后给出结构化的核查报告。"
        )},
    ]

    # 调用 LLM（带工具循环）
    print(f"  ⏳ 正在审查（可联网搜索）…")
    t0 = datetime.now()

    result = call_llm_with_tools(
        messages=messages,
        max_tool_rounds=8,
        verbose=True,
    )

    elapsed = (datetime.now() - t0).total_seconds()
    print(f"\n  ✅ 审查完成（{elapsed:.1f}s）")
    print()

    # 显示结果
    print("  ┌" + "─" * 56 + "┐")
    for line in result.split("\n"):
        print(f"  │ {line}")
    print("  └" + "─" * 56 + "┐")
    print()

    return result


def main():
    print("╔══════════════════════════════════════════════════════╗")
    print("║   Reflection SubAgent v1 — 对话事实核查            ║")
    print("║   模型: DeepSeek V4 Flash + Web Search (DDG)       ║")
    print("║   场景数: {:<3}                                  ║".format(len(TEST_SCENARIOS)))
    print("╚══════════════════════════════════════════════════════╝")
    print()

    results = {}
    for scenario in TEST_SCENARIOS:
        result = run_single_test(scenario)
        results[scenario["name"]] = result

    # 保存结果
    output_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "test_reflection_output.json"
    )
    with open(output_path, "w") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"\n  结果已保存到: test_reflection_output.json")

    # 简单统计
    print(f"\n{'='*60}")
    print("  测试完成！场景统计：")
    for name, result in results.items():
        lines = result.strip().split("\n")
        search_count = result.count("web_search")
        error_count = result.count("❌")
        warning_count = result.count("⚠️")
        checked = result.count("✅")
        print(f"  📄 {name}: {len(lines)} 行 | 🔍 {search_count} 次搜索 | "
              f"✅ {checked} 正确 | ❌ {error_count} 错误 | ⚠️ {warning_count} 存疑")
    print()


if __name__ == "__main__":
    if not DEEPSEEK_API_KEY:
        print("❌ 错误：未找到 DeepSeek API Key")
        print("   请设置环境变量 DEEPSEEK_API_KEY 或 ~/.secrets/deepseek")
        sys.exit(1)

    # 可选：只跑指定场景
    if len(sys.argv) > 1:
        scene_name = sys.argv[1]
        for s in TEST_SCENARIOS:
            if s["name"] == scene_name:
                run_single_test(s)
                sys.exit(0)
        print(f"未找到场景: {scene_name}")
        print(f"可选: {[s['name'] for s in TEST_SCENARIOS]}")
        sys.exit(1)

    main()
