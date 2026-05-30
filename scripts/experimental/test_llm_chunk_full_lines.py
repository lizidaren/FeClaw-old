#!/usr/bin/env python3
"""
DeepSeek V4 Flash 语义切块测试 v5 - 全教材带行号精确切分
"""

import json, sys, os, zipfile, time
sys.path.insert(0, '/home/lch/Projects/FeClaw')
from config import settings

API_KEY = settings.DEEPSEEK_API_KEY
API = "https://api.deepseek.com/v1/chat/completions"
MODEL = "deepseek-chat"
ZIP = "/home/lch/data/textbooks/mineru_results/数学-湘教版/高中数学湘教版必修二_part1_1-3章/result.zip"

system_prompt = """你是一个专业的教材结构分析专家。

任务：对 MinerU 输出的教材 Markdown 文本进行精确的逐行语义切块。

## 输入格式
每行前面有行号标记 `L00001:` 格式。

## 常见问题（请务必修正）
1. 节编号与节名拆成两行：如 `L04395:## 3.1` 和 `L04397:## 复数的概念` 应合并
2. OCR 伪影：如 ￥ 等特殊字符
3. OCR 错字：如 儿->几、狗量->向量
4. 标题级别不准确：请根据语义判断正确级别

## 输出格式
先输出思考分析过程（中文），然后输出 JSON：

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
          "line_end": 50
        }
      ]
    }
  ]
}
```

行号范围必须精确对应原文的行号。"""


def call(prompt, max_tokens=16384):
    import httpx
    payload = {"model": MODEL, "messages": [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": prompt}
    ], "max_tokens": max_tokens, "temperature": 0.2}
    headers = {"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"}
    for attempt in range(3):
        try:
            resp = httpx.post(API, json=payload, headers=headers, timeout=300)
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"]
        except Exception as e:
            print(f"  attempt {attempt+1}/3: {e}")
            if attempt < 2: time.sleep(3+attempt*2)
    return None


def main():
    print("=" * 60)
    print("DeepSeek V4 Flash - 全教材带行号精确切分")
    print(f"Model: {MODEL}")
    print("=" * 60)

    with zipfile.ZipFile(ZIP) as z:
        md = z.read("full.md").decode("utf-8")

    lines = md.split('\n')
    numbered = '\n'.join(f"L{i+1:05d}:{line}" for i, line in enumerate(lines))

    print(f"\nFull text: {len(lines)} lines, {len(md):,} chars")
    print(f"With line numbers: {len(numbered):,} chars")

    user_prompt = f"""请分析以下湘教版数学必修二（完整教材第1-3章）的全文内容，根据实际语义结构进行精确切分。
每一行前面都有行号，请输出每一节的精确起始和结束行号。
注意：请跳过封面/前言/目录等非正文内容。

```
{numbered}
```
"""

    print(f"\nSending {len(user_prompt):,} chars...")
    start = time.time()
    result = call(user_prompt)
    elapsed = time.time() - start

    if result is None:
        print("FAILED")
        return

    print(f"\nResponse ({elapsed:.1f}s)")
    print()

    # Extract JSON
    json_start = -1
    for marker in ["```json", "```JSON"]:
        pos = result.find(marker)
        if pos >= 0:
            json_start = result.find("\n", pos) + 1
            break
    if json_start < 0:
        json_start = result.find("{")
        json_end = result.rfind("}") + 1
    else:
        json_end = result.rfind("```")

    if json_start >= 0 and json_end > json_start:
        try:
            parsed = json.loads(result[json_start:json_end].strip())
            print(json.dumps(parsed, ensure_ascii=False, indent=2))

            # Verification
            print("\n" + "=" * 60)
            print("VERIFICATION: Extract segments")
            all_segments = []
            for ch in parsed.get("chapters", []):
                for sec in ch.get("sections", []):
                    all_segments.append((sec["id"], sec.get("title",""), sec["line_start"], sec["line_end"]))

            for sid, title, ls, le in all_segments[:10]:
                idx = ls - 1
                if 0 <= idx < len(lines):
                    preview = lines[idx][:100]
                    print(f"  {sid} {title}: L{ls}~L{le} | {preview}")

            if len(all_segments) > 10:
                print(f"  ... total {len(all_segments)} segments")

            # Check overlap
            print(f"\n  Overlap check:")
            prev_end = 0
            conflicts = 0
            for sid, title, ls, le in sorted(all_segments, key=lambda x: x[2]):
                if ls < prev_end:
                    print(f"    Conflict: {sid} L{ls} < prev_end L{prev_end}")
                    conflicts += 1
                prev_end = max(prev_end, le)
            print(f"    {conflicts} conflicts")

        except json.JSONDecodeError as e:
            print(f"JSON parse failed: {e}")
            print(result[json_start:json_end][:500])
    else:
        print("No JSON found in response")
        print(result[:1000])


if __name__ == "__main__":
    main()
