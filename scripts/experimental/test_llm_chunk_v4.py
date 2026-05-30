#!/usr/bin/env python3
"""
DeepSeek V4 Flash 深度思考语义切块测试 v4——带行号的精确切分
"""

import json, sys, os, zipfile, time
sys.path.insert(0, '/home/lch/Projects/FeClaw')
from config import settings

DEEPSEEK_API_KEY = settings.DEEPSEEK_API_KEY
DEEPSEEK_API = "https://api.deepseek.com/v1/chat/completions"
MODEL = "deepseek-chat"
RESULT_ZIP = "/home/lch/data/textbooks/mineru_results/数学-湘教版/高中数学湘教版必修二_part1_1-3章/result.zip"


def call_deepseek(messages, max_tokens=16384, temperature=0.2):
    import httpx
    payload = {"model": MODEL, "messages": messages, "max_tokens": max_tokens, "temperature": temperature}
    headers = {"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"}
    for attempt in range(3):
        try:
            resp = httpx.post(DEEPSEEK_API, json=payload, headers=headers, timeout=300)
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"]
        except Exception as e:
            print(f"  ⚠️ attempt {attempt+1}/3: {e}")
            if attempt < 2: time.sleep(3 + attempt*2)
    return None


def main():
    print("=" * 60)
    print("🧪 DeepSeek V4 Flash · 带行号精确切块测试")
    print(f"模型: {MODEL}")
    print("=" * 60)

    with zipfile.ZipFile(RESULT_ZIP) as z:
        md = z.read("full.md").decode("utf-8")

    # 为每一行加上行号
    lines = md.split('\n')
    numbered_lines = []
    for i, line in enumerate(lines, start=1):
        numbered_lines.append(f"L{i:05d}:{line}")
    numbered_md = '\n'.join(numbered_lines)

    print(f"\n📖 全文: {len(lines)} 行, {len(md):,} 字符")
    print(f"   行号后: {len(numbered_md):,} 字符")

    system_prompt = """你是一个专业的教材结构分析专家。

任务：对 MinerU（PDF识别工具）输出的教材 Markdown 文本进行**精确的逐行语义切块**。

## 输入格式
每行前面有行号标记 `L00001:` 格式，如：
```
L04385:## 3第3章
L04387:## 复 数
L04395:## 3.1
L04397:## 复数的概念
...
```

## 常见问题（请务必修正）
1. **节编号与节名拆成两行**：如 `L04395:## 3.1` 和 `L04397:## 复数的概念` 是同一个节标题，应合并
2. **OCR 伪影**：如 ￥、● 等
3. **OCR 错字**：如 儿→几、狗量→向量
4. **标题级别不准确**：请根据语义判断正确级别

## 输出格式
请先输出你的思考分析过程，然后输出以下 JSON 格式：

```json
{
  "chapters": [
    {
      "title": "第1章 标题",
      "line_start": 1,
      "line_end": 100,
      "sections": [
        {
          "id": "1.1",
          "title": "节标题",
          "line_start": 15,
          "line_end": 50,
          "subsections": [
            {"title": "小节1", "line_start": 20, "line_end": 30},
            {"title": "小节2", "line_start": 31, "line_end": 50}
          ]
        }
      ],
      "additional_sections": [
        {"title": "小结与复习", "line_start": 90, "line_end": 100}
      ]
    }
  ]
}
```

行号范围必须精确对应原文行号（L00001 = 第1行）。"""

    # 只发第3章来降低 token 消耗（前面已经验证过全量可以）
    start_line = 4385
    end_line = 5492

    chapter_lines = []
    for line in numbered_lines:
        line_num = int(line.split(':')[0][1:])
        if start_line <= line_num <= end_line:
            chapter_lines.append(line)

    chapter_md = '\n'.join(chapter_lines)
    print(f"   第3章: {len(chapter_lines)} 行, {len(chapter_md):,} 字符")

    user_prompt = f"""请分析以下湘教版数学必修二第3章（复数）的教材内容。注意每一行前面都有行号。
请根据实际的语义结构进行精确切分，输出每一节的起始和结束行号。

```
{chapter_md}
```
"""

    print(f"\n🤖 发送 {len(user_prompt):,} 字符...")
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt}
    ]

    start = time.time()
    result = call_deepseek(messages)
    elapsed = time.time() - start

    if result is None:
        print("❌ 失败")
        return

    print(f"\n✅ 响应 ({elapsed:.1f}s)")
    print("\n" + "─" * 60)
    print(result)
    print("─" * 60)

    # 提取 JSON
    for marker in ["```json", "```JSON"]:
        json_start = result.find(marker)
        if json_start >= 0:
            json_start = result.find("\n", json_start) + 1
            json_end = result.rfind("```")
            break
    else:
        json_start = result.find("{")
        json_end = result.rfind("}") + 1

    if json_start >= 0 and json_end > json_start:
        try:
            parsed = json.loads(result[json_start:json_end].strip())
            print(f"\n📊 解析出的精确分块：")
            print(json.dumps(parsed, ensure_ascii=False, indent=2))

            # 验证：根据行号从原文提取片段
            print(f"\n" + "=" * 60)
            print("🔍 验证：按行号提取 3.1 节内容（前5行）")
            for ch in parsed.get("chapters", []):
                for sec in ch.get("sections", []):
                    if sec["id"] == "3.1":
                        ls, le = sec["line_start"], sec["line_end"]
                        # 在原文中找这些行
                        original_lines = lines[start_line-1:end_line]  # 第3章范围
                        for line in original_lines:
                            pass  # 这个验证需要更精确的索引
                        print(f"   3.1: L{ls} ~ L{le}")
                        # Show a few lines from original
                        for i in range(max(ls-1, 0), min(ls+4, len(lines))):
                            if i < len(lines):
                                print(f"   L{i+1}: {lines[i][:100]}")
        except json.JSONDecodeError as e:
            print(f"\n⚠️ JSON parse failed: {e}")
            print(result[json_start:json_end][:500])


if __name__ == "__main__":
    main()
