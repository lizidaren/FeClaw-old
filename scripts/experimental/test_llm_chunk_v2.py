#!/usr/bin/env python3
"""
DeepSeek V4 Flash 深度思考语义切块测试 v2——正确提取正文
"""

import json, sys, os, zipfile, time
sys.path.insert(0, '/home/lch/Projects/FeClaw')
from config import settings

DEEPSEEK_API_KEY = settings.DEEPSEEK_API_KEY
DEEPSEEK_API = "https://api.deepseek.com/v1/chat/completions"
MODEL = "deepseek-chat"
RESULT_ZIP = "/home/lch/data/textbooks/mineru_results/数学-湘教版/高中数学湘教版必修二_part1_1-3章/result.zip"

def call_deepseek(messages, max_tokens=8192, temperature=0.3):
    import httpx
    payload = {"model": MODEL, "messages": messages, "max_tokens": max_tokens, "temperature": temperature}
    headers = {"Authorization": f"Bearer {DEEPSEEK_API_KEY}", "Content-Type": "application/json"}
    for attempt in range(3):
        try:
            resp = httpx.post(DEEPSEEK_API, json=payload, headers=headers, timeout=120)
            resp.raise_for_status()
            return resp.json()["choices"][0]["message"]["content"]
        except Exception as e:
            print(f"  ⚠️ 尝试 {attempt+1}/3 失败: {e}")
            if attempt < 2: time.sleep(3 + attempt*2)
    return None

def main():
    print("=" * 60)
    print("🧪 DeepSeek V4 Flash 深度思考语义切块测试 v2")
    print(f"模型: {MODEL}")
    print("=" * 60)
    
    # 1. 提取第3章正文
    print("\n📖 读取 MinerU 原始输出...")
    with zipfile.ZipFile(RESULT_ZIP) as z:
        md = z.read("full.md").decode("utf-8") 
    lines = md.split('\n')
    print(f"   全文 {len(md)} 字符, {len(lines)} 行")
    
    # 第3章正文: L4385~L5492
    chap3_text = '\n'.join(lines[4385:5492+1])
    print(f"   第3章正文: {len(chap3_text)} 字符 / ~{len(chap3_text)//4} tokens")
    
    # 2. 提示词
    system_prompt = """你是一个专业的教材结构分析专家。

任务：对教材 Markdown 文本进行语义分块（semantic chunking）。

注意：MinerU（PDF识别工具）输出的格式可能有以下问题：
1. 节编号与节名可能被拆分到两行（如 `## 3.1` 和 `## 复数的概念` 是同一个标题）
2. 可能出现 OCR 伪影字符（如 ￥、● 等）
3. 标题级别可能不准确
4. 页码、页眉页脚等无关内容混入

请基于**实际内容语义**而非格式来判断章节边界。

输出格式：先用中文写你的思考分析过程（包括你发现了哪些 OCR/格式问题，如何判断章节边界），
然后在最后输出 JSON：

```json
{
  "chunk_scheme": {
    "sections": [
      {
        "id": "3.1",
        "title": "节标题",
        "subsections": ["小节1", "小节2"],
        "content_start_line": 10,
        "content_end_line": 50
      }
    ]
  }
}
```"""
    
    user_prompt = f"""请分析以下湘教版数学必修二第3章（复数）的全文内容，
按照实际的语义结构进行分块。

教材正文：

```markdown
{chap3_text}
```

请先分析 MinerU 输出的格式问题，然后给出正确的分块结构。"""
    
    # 3. 调用
    print(f"\n🤖 调用 DeepSeek 深度思考 ({len(user_prompt)} 字符)...")
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt}
    ]
    
    start = time.time()
    result = call_deepseek(messages)
    elapsed = time.time() - start
    
    if result:
        print(f"\n✅ 响应 ({elapsed:.1f}s)")
        print("\n" + "─" * 60)
        print(result)
        print("─" * 60)
        
        # 提取 JSON
        json_start = result.find("```json")
        if json_start >= 0:
            json_start = result.find("\n", json_start) + 1
            json_end = result.rfind("```")
            if json_end <= json_start:
                json_end = len(result)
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
                print(f"  尝试提取 JSON 片断...")
                print(result[json_start:json_end][:500])
    else:
        print("❌ 失败")

if __name__ == "__main__":
    main()
