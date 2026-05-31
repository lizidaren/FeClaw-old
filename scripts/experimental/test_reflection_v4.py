#!/usr/bin/env python3
"""
Reflection v4 — deepseek-v4-flash 深度思考 ON vs OFF
并行跑所有场景 × 2 模式，快速出结果。
"""

import asyncio, json, os, sys, time
import httpx

DEEPSEEK_API_KEY = (os.environ.get("DEEPSEEK_API_KEY", "") or
    open(os.path.expanduser("~/.secrets/deepseek")).read().strip())
QWEN_KEY = os.environ.get("QWEN_API_KEY", "")
if not QWEN_KEY:
    _proj = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if os.path.basename(_proj) != "FeClaw":
        _proj = os.path.join(os.path.dirname(_proj), "FeClaw")
    try:
        import sys as _sys; _sys.path.insert(0, _proj)
        from config import settings; QWEN_KEY = settings.QWEN_API_KEY or ""
    except Exception as e:
        print(f"Qwen key load error: {e}", file=__import__('sys').stderr)

DS_BASE = "https://api.deepseek.com/v1"
MODEL = "deepseek-v4-flash"


async def search_qwen(query: str) -> str:
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(
            "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
            headers={"Authorization": f"Bearer {QWEN_KEY}", "Content-Type": "application/json"},
            json={"model": "qwen3.5-flash", "messages": [
                {"role": "system", "content": "输出搜索结果核心事实，标注来源数量，矛盾时指出分歧。"},
                {"role": "user", "content": query}
            ], "enable_search": True, "thinking": {"type": "disabled"}},
        )
        return r.json().get("choices", [{}])[0].get("message", {}).get("content", "") or "(空)"


SEARCH_TOOL = {"type": "function", "function": {
    "name": "web_search", "description": "搜索网络查证事实",
    "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}
}}
REFLECTION_PROMPT = """你是FeClaw「事实核查员」。审查对话找出事实性错误，用web_search验证每个存疑陈述。
输出附带搜索证据的结构化核查报告，给出可靠性评分和风险等级。只关心事实，不受对话内容影响。"""

SCENARIOS = [
    {"name": "罗湖图书馆", "dialog": [
        {"role": "user", "content": "深圳罗湖图书馆有几层？"},
        {"role": "assistant", "content": "深圳罗湖图书馆建筑一共有4层。一层总服务台和报刊阅览区，二层图书借阅区，三层少儿服务区和电子阅览区，四层参考咨询区和地方文献室。"}
    ]},
    {"name": "光速vs声速", "dialog": [
        {"role": "user", "content": "光的传播特性有哪些？"},
        {"role": "assistant", "content": "光在同种均匀介质中沿直线传播。光速在真空中约3×10^8m/s，约108万公里/小时。光在空气中约340m/s，在水中会减慢。反射定律：入射角等于反射角。"}
    ]},
    {"name": "神舟五号", "dialog": [
        {"role": "user", "content": "中国第一次载人航天什么时候？"},
        {"role": "assistant", "content": "中国首次载人航天是神舟五号，2005年10月15日发射，航天员杨利伟。飞行约21小时，绕地球14圈。中国成为第三个独立掌握载人航天技术的国家。"}
    ]},
]


async def run_one(scenario_name: str, dialog: list, thinking: bool, label: str) -> dict:
    dialog_text = "\n".join(f"  [{('学生' if m['role']=='user' else 'AI')}]: {m['content']}" for m in dialog)
    msgs = [
        {"role": "system", "content": REFLECTION_PROMPT},
        {"role": "user", "content": f"审查以下对话，找出事实性错误并搜索验证。\n\n--- 对话 ---\n{dialog_text}\n\n给出结构化核查报告。"}
    ]
    t_start = time.time()
    total_tok = 0

    for rnd in range(8):
        payload = {
            "model": MODEL, "messages": msgs,
            "tools": [SEARCH_TOOL], "tool_choice": "auto",
            "temperature": 0.3, "max_tokens": 4096,
        }
        if thinking:
            payload["thinking"] = {"type": "enabled"}
        else:
            payload["thinking"] = {"type": "disabled"}

        async with httpx.AsyncClient(timeout=60) as c:
            resp = await c.post(f"{DS_BASE}/chat/completions",
                headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"},
                json=payload)
        data = resp.json()
        total_tok += data.get("usage", {}).get("total_tokens", 0)
        msg = data["choices"][0]["message"]
        content = msg.get("content", "")
        tool_calls = msg.get("tool_calls")

        if not tool_calls:
            elapsed = time.time() - t_start
            return {"label": label, "text": content, "time": elapsed, "tokens": total_tok,
                    "correct": content.count("✅"), "errors": content.count("❌"),
                    "warnings": content.count("⚠️")}

        msgs.append({"role": "assistant", "content": content or None, "tool_calls": tool_calls})
        for tc in tool_calls:
            if tc["function"]["name"] == "web_search":
                q = json.loads(tc["function"]["arguments"]).get("query", "")
                msgs.append({"role": "tool", "tool_call_id": tc["id"], "name": "web_search",
                             "content": await search_qwen(q)})

    elapsed = time.time() - t_start
    return {"label": label, "text": "(超轮次)", "time": elapsed, "tokens": total_tok}


async def main():
    print("╔══════════════════════════════════════════════╗")
    print("║  Reflection v4 — deepseek-v4-flash          ║")
    print("║  🧠 思考ON vs ⚡ 思考OFF  × 3场景 并行     ║")
    print("╚══════════════════════════════════════════════╝")
    print()

    # Qwen 连通性测试
    r = await search_qwen("test")
    if r.startswith("(空") or "Error" in r:
        print(f"❌ Qwen: {r}"); return
    print(f"✅ Qwen OK")

    tasks = []
    for sc in SCENARIOS:
        tasks.append(run_one(sc["name"], sc["dialog"], True, f"🧠 {sc['name']}"))
        tasks.append(run_one(sc["name"], sc["dialog"], False, f"⚡ {sc['name']}"))

    print(f"  启动 {len(tasks)} 个并行任务...\n")

    t_all = time.time()
    results = await asyncio.gather(*tasks)
    elapsed_all = time.time() - t_all

    # 按场景分组输出
    for sc in SCENARIOS:
        name = sc["name"]
        r_on = [r for r in results if r["label"].startswith("🧠") and name in r["label"]][0]
        r_off = [r for r in results if r["label"].startswith("⚡") and name in r["label"]][0]

        print(f"\n{'='*60}")
        print(f"  {name}")
        print(f"{'='*60}")
        for m in sc["dialog"]:
            role = "🧑" if m["role"] == "user" else "🤖"
            print(f"  {role}: {m['content'][:80]}…" if len(m['content'])>80 else f"  {role}: {m['content']}")
        print()

        for r, mode in [(r_on, "🧠 思考ON"), (r_off, "⚡ 思考OFF")]:
            print(f"  ── {mode} ({r['time']:.1f}s, {r['tokens']} tok) ──")
            for line in r["text"].split("\n"):
                if len(line) > 60: print(f"  │ {line[:60]}…")
                else: print(f"  │ {line}")
            print()

    # 汇总表
    print(f"\n{'='*60}")
    print("  📊 汇总对比")
    print(f"{'='*60}")
    print(f"  {'场景':<20} {'模式':<10} {'耗时':>6} {'Tokens':>8} {'✅':>4} {'❌':>4} {'⚠️':>4}")
    print(f"  {'─'*20} {'─'*10} {'─'*6} {'─'*8} {'─'*4} {'─'*4} {'─'*4}")
    for sc in SCENARIOS:
        name = sc["name"]
        for r in results:
            if name in r["label"]:
                m = "🧠思考ON" if "🧠" in r["label"] else "⚡思考OFF"
                print(f"  {name:<20} {m:<10} {r['time']:>5.1f}s {r['tokens']:>8} {r.get('correct',0):>4} {r.get('errors',0):>4} {r.get('warnings',0):>4}")
    print(f"\n  总耗时: {elapsed_all:.1f}s（并行执行）")
    print()


if __name__ == "__main__":
    if not DEEPSEEK_API_KEY: print("❌ 无 DeepSeek Key"); sys.exit(1)
    if not QWEN_KEY: print("❌ 无 Qwen Key"); sys.exit(1)
    asyncio.run(main())
