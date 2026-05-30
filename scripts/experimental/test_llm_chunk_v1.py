#!/usr/bin/env python3
"""
DeepSeek V4 Flash 深度思考语义切块测试

测试目标：用 LLM 对 MinerU 输出的教材 Markdown 进行语义分块，
         观察是否能正确识别并切出 3.1/3.2/3.3/3.4 等章节。
"""

import json
import sys
import os
import zipfile
import time

sys.path.insert(0, '/home/lch/Projects/FeClaw')

# 加载 settings 以读取 API key
from config import settings

DEEPSEEK_API_KEY = settings.DEEPSEEK_API_KEY
DEEPSEEK_API = "https://api.deepseek.com/v1/chat/completions"
MODEL = "deepseek-chat"  # 最新 DeepSeek 模型（路由到 V4 Flash）

RESULT_ZIP = "/home/lch/data/textbooks/mineru_results/数学-湘教版/高中数学湘教版必修二_part1_1-3章/result.zip"
def extract_textbook_md(zip_path):
    """从 MinerU result.zip 中提取 full.md"""
    with zipfile.ZipFile(zip_path) as z:
        md = z.read("full.md").decode("utf-8")
    return md


def call_deepseek(messages, max_tokens=8192, temperature=0.3):
    """调用 DeepSeek API"""
    import httpx
    
    payload = {
        "model": MODEL,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    
    headers = {
        "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
        "Content-Type": "application/json"
    }
    
    for attempt in range(3):
        try:
            resp = httpx.post(
                DEEPSEEK_API,
                json=payload,
                headers=headers,
                timeout=120
            )
            resp.raise_for_status()
            data = resp.json()
            return data["choices"][0]["message"]["content"]
        except Exception as e:
            print(f"  ⚠️  API 调用失败 (attempt {attempt+1}/3): {e}")
            if attempt < 2:
                time.sleep(3 + attempt * 2)
    return None


def main():
    print("=" * 60)
    print("🧪 DeepSeek V4 Flash 深度思考语义切块测试")
    print(f"模型: {MODEL}")
    print("=" * 60)
    
    # 1. 读取原始教材 Markdown
    print("\n📖 读取 MinerU 原始输出...")
    md = extract_textbook_md(RESULT_ZIP)
    print(f"   全文共 {len(md)} 字符")
    
    # 2. 提取第3章（复数）内容
    print("\n🔍 提取第3章（复数）内容...")
    lines = md.split('\n')
    
    # 找第3章起始位置
    chap_start = None
    chap_end = None
    chapter3_end_markers = ["## 3第4章", "## 第4章", "第4章", "## 4第4章"]
    
    for i, line in enumerate(lines):
        stripped = line.strip()
        if "3第3章" in stripped or "第3章" in stripped or "第三章" in stripped:
            if chap_start is None:
                chap_start = i
                print(f"   第3章起始: L{i} | {stripped}")
    
    # 找第4章或结尾
    if chap_start is not None:
        for i in range(chap_start + 1, len(lines)):
            stripped = lines[i].strip()
            if any(m in stripped for m in chapter3_end_markers) or ("第4章" in stripped and stripped.startswith("#")):
                chap_end = i
                print(f"   第3章结束: L{i} | {stripped}")
                break
        if chap_end is None:
            for i in range(chap_start + 1, len(lines)):
                if lines[i].strip().startswith("#") and "复数" not in lines[i] and "第3" not in lines[i] and "第三章" not in lines[i] and i > chap_start + 5:
                    chap_end = i
                    print(f"   第3章结束(推测): L{i} | {lines[i].strip()}")
                    break
    
    if chap_start is None:
        print("   ❌ 未找到第3章！")
        sys.exit(1)
    
    if chap_end is None:
        chap_end = len(lines)
        print(f"   第3章结束(文档末尾): L{chap_end}")
    
    chapter3_text = '\n'.join(lines[chap_start:chap_end])
    print(f"   第3章共 {len(chapter3_text)} 字符")
    
    # 如果是第一次输出太长，只取前半部分（控制 token 数）
    # 第3章大概 5000-8000 tokens，应该一次能处理
    print(f"   (将发送 {len(chapter3_text)} 字符 / ~{len(chapter3_text)//4} tokens)")
    
    # 3. 构建 DeepSeek 深度思考提示词
    system_prompt = """你是一个专业的教材结构分析专家。你的任务是对教材 Markdown 文本进行语义分块。

## 任务要求
1. 仔细阅读整个教材文本，理解其章节结构
2. Markdown 中的 `##` 级别标题不一定可靠（MinerU OCR 可能拆分标题行）
3. 你需要根据 **语义内容** 判断真正的章节边界
4. 请用中文输出分析过程和结果

## 输出格式
请先展示你的思考过程（分析章节结构、识别章节边界、发现 OCR 问题等），
然后以以下 JSON 格式输出最终的分块结果：

```json
{
  "chapters": [
    {
      "title": "章节标题",
      "sections": [
        {
          "id": "3.1",
          "title": "节标题",
          "summary": "本节内容概括(20-50字)",
          "subsections": ["小节标题1", "小节标题2"]
        }
      ]
    }
  ]
}
```
"""
    
    user_prompt = f"""请分析以下湘教版数学必修二第3章（复数）的教材内容，按照语义结构进行分块。

注意：MinerU（PDF 识别工具）输出的 Markdown 中，章节标题可能存在以下问题：
- 节编号和节名可能被拆成两行（如 `## 3.1` 和 `## 复数的概念` 是同一个标题）
- 可能存在 OCR 伪影字符（如 ￥、● 等）
- 标题级别可能不准确（如本应是 `##` 的节标题成了 `#`）

请忽略这些格式问题，根据**实际内容**判断正确的章节结构。

```markdown
{chapter3_text}
```

请先分析有哪些 OCR/格式问题，再给出正确分块结果。"""
    
    # 4. 调用 DeepSeek
    print("\n🤖 调用 DeepSeek V4 Flash 深度思考...")
    print(f"   发送 {len(user_prompt)} 字符...")
    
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
        
        # 提取 JSON 部分
        json_start = result.find("```json")
        if json_start == -1:
            json_start = result.find("{")
            json_end = result.rfind("}") + 1
        else:
            json_start = result.find("\n", json_start) + 1
            json_end = result.rfind("```")
        
        if json_start >= 0 and json_end > json_start:
            try:
                json_str = result[json_start:json_end].strip()
                parsed = json.loads(json_str)
                print(f"\n📊 解析出的章节结构：")
                print(json.dumps(parsed, ensure_ascii=False, indent=2))
            except json.JSONDecodeError as e:
                print(f"\n⚠️  JSON 解析失败: {e}")
                print(f"   提取的 JSON 文本: {result[json_start:json_end][:200]}...")
        else:
            print("\n⚠️  响应中未找到 JSON 结构")
    else:
        print("❌ API 调用失败")


if __name__ == "__main__":
    main()
