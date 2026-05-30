#!/usr/bin/env python3
"""
DeepSeek V4 Flash 深度思考语义切块测试 v3——全教材
"""

import json, sys, os, zipfile, time
sys.path.insert(0, '/home/lch/Projects/FeClaw')
from config import settings

DEEPSEEK_API_KEY = settings.DEEPSEEK_API_KEY
DEEPSEEK_API = "https://api.deepseek.com/v1/chat/completions"
MODEL = "deepseek-chat"
RESULT_ZIP = "/home/lch/data/textbooks/mineru_results/数学-湘教版/高中数学湘教版必修二_part1_1-3章/result.zip"

def call_deepseek(messages, max_tokens=16384, temperature=0.3):
    import httpx
    payload = {"model": MODEL, "messages": messages, "max_tokens": max_tokens, "temperature": temperature}
    headers = {"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"}
    for attempt in range(3):
        try:
            resp = httpx.post(DEEPSEEK_API, json=payload, headers=headers, timeout=300)
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"]
        except Exception as e:
            print(f"  ⚠️ 尝试 {attempt+1}/3 失败: {e}")
            if attempt < 2: time.sleep(3 + attempt*2)
    return None

def main():
    print("=" * 60)
    print("🧪 DeepSeek V4 Flash 深度思考 · 全教材语义切块测试")
    print(f"模型: {MODEL}")
    print("=" * 60)
    
    with zipfile.ZipFile(RESULT_ZIP) as z:
        md = z.read("full.md").decode("utf-8")
    print(f"\n📖 全文: {len(md):,} 字符")
    
    system_prompt = """你是一个专业的教材结构分析专家。

任务：对 MinerU（PDF识别工具）输出的教材 Markdown 文本进行**语义分块**。

## 常见问题
MinerU 输出存在以下典型问题，请根据**内容语义**而非格式来判断：
1. 节编号与节名拆成两行：如 `## 3.1` 和 `## 复数的概念` 是同一个标题
2. OCR 伪影：如 ￥、●、特殊字符
3. 标题级别不准确
4. OCR 错字：如 儿→几

## 输出格式
请先展示你的思考分析过程，然后以以下 JSON 格式输出分块方案：

```json
{
  "chapters": [
    {
      "title": "第X章 标题",
      "sections": [
        {
          "id": "N.N",
          "title": "节标题",
          "subsections": ["小节1", "小节2"],
          "has_exercises": true
        }
      ],
      "additional_sections": ["小结与复习", "复习题X"]
    }
  ]
}
```
"""
    
    user_prompt = f"""请分析以下湘教版数学必修二（第1-3章）的完整教材文本，
按照实际语义结构进行分块。注意处理 MinerU 的 OCR 识别问题。

```markdown
{md}
```
"""
    
    print(f"\n🤖 发送 {len(user_prompt):,} 字符给 DeepSeek（1M 上下文）...")
    print(f"   超出部分: {max(0, len(user_prompt) - 1_000_000):,} 字符")
    
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt}
    ]
    
    start = time.time()
    result = call_deepseek(messages)
    elapsed = time.time() - start
    
    if result:
        print(f"\n✅ 响应完成 ({elapsed:.1f}s)")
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
                print(f"\n📊 解析出的章节结构：")
                print(json.dumps(parsed, ensure_ascii=False, indent=2))
            except json.JSONDecodeError as e:
                print(f"\n⚠️ JSON 解析失败: {e}")
    else:
        print("❌ 失败")

if __name__ == "__main__":
    main()
