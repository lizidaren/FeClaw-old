#!/usr/bin/env python3
"""
DeepSeek V4 Flash 真实深度思考（reasoning_effort）语义切块测试
"""

import sys, json, os, zipfile, time, asyncio, httpx
sys.path.insert(0, '/home/lch/Projects/FeClaw')
from config import settings

API_KEY = settings.DEEPSEEK_API_KEY
API = "https://api.deepseek.com/v1/chat/completions"
OUTPUT_DIR = "/home/lch/data/textbooks/chunk_reasoning_test"
os.makedirs(OUTPUT_DIR, exist_ok=True)

SYSTEM_PROMPT = """你是一个专业的教材结构分析专家。

任务：对 MinerU 输出的教材 Markdown 文本进行精确的逐行语义切块。

## 常见问题
1. 节编号与节名拆分两行，应合并
2. OCR 伪影字符
3. OCR 错字：如 儿->几、狗量->向量
4. 标题级别不准确

## 输出格式
```json
{"chapters": [{"title":"","line_start":1,"line_end":100,"sections":[{"id":"1.1","title":"","line_start":15,"line_end":50}]}]}
```
行号精确对应原文。"""

async def chunk_one(session, zip_path, book_key):
    for attempt in range(1, 4):
        try:
            with zipfile.ZipFile(zip_path) as z:
                md = z.read("full.md").decode("utf-8")
            lines = md.split("\n")
            numbered = "\n".join(f"L{i+1:05d}:{line}" for i, line in enumerate(lines))
            if len(numbered) > 900_000:
                return {"book": book_key, "status": "skipped"}
            prompt = f"""请分析以下教材全文，精确切分，输出每节起止行号。跳过封面/前言/目录。
\n```\n{numbered}\n```\n"""
            payload = {"model": "deepseek-chat", "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": prompt}
            ], "max_tokens": 16384, "temperature": 0.1, "reasoning_effort": "high"}
            headers = {"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"}
            t0 = time.time()
            resp = await session.post(API, json=payload, headers=headers, timeout=300)
            data = resp.json()
            msg = data["choices"][0]["message"]
            content = msg["content"]
            reasoning = msg.get("reasoning_content", "")
            elapsed = time.time() - t0
            js = content.find("```json")
            if js >= 0:
                js = content.find("\n", js) + 1
                je = content.rfind("```")
            else:
                js = content.find("{")
                je = content.rfind("}") + 1
            if js < 0 or je <= js:
                return {"book": book_key, "status": "no_json", "content": content[:300]}
            parsed = json.loads(content[js:je].strip())
            parsed["_meta"] = {"book": book_key, "chars": len(numbered), "lines": len(lines),
                                "elapsed": round(elapsed, 1), "reasoning_chars": len(reasoning)}
            safe = book_key.replace("/", "_").replace("\\", "_")
            with open(os.path.join(OUTPUT_DIR, f"{safe}.json"), "w", encoding="utf-8") as f:
                json.dump(parsed, f, ensure_ascii=False, indent=2)
            print(f"  [OK] {book_key}: {len(lines)}l {len(numbered)//1000}K {elapsed:.1f}s (reasoning: {len(reasoning)//1000}K)")
            return {"book": book_key, "status": "ok", "elapsed": round(elapsed, 1), "lines": len(lines), "reasoning_chars": len(reasoning)}
        except httpx.TimeoutException:
            print(f"  [TIMEOUT] {book_key} ({attempt}/3)")
            if attempt < 3: await asyncio.sleep(5 * attempt)
        except httpx.HTTPStatusError as e:
            print(f"  [HTTP {e.response.status_code}] {book_key} ({attempt}/3)")
            await asyncio.sleep(10 * attempt) if e.response.status_code == 429 else await asyncio.sleep(3 * attempt)
        except Exception as e:
            print(f"  [ERR] {book_key}: {e} ({attempt}/3)")
            if attempt < 3: await asyncio.sleep(3 * attempt)
    print(f"  [FAIL] {book_key}")
    return {"book": book_key, "status": "failed"}

async def main():
    print("=" * 60)
    print("V4 Flash 真实深度思考 reasoning_effort=high")
    print("=" * 60)
    base = "/home/lch/data/textbooks/mineru_results"
    books = [("数学-湘教版", "高中数学湘教版必修二_part1_1-3章"), ("物理", "高中物理必修一"), ("语文", "高中语文必修上")]
    zips = []
    for subj, name in books:
        p = os.path.join(base, subj, name, "result.zip")
        if os.path.exists(p):
            zips.append((p, f"{subj}/{name}"))
            print(f"  {subj}/{name}")
    print(f"\nStarting {len(zips)} tests in parallel...\n")
    async with httpx.AsyncClient(timeout=310) as sess:
        res = await asyncio.gather(*[chunk_one(sess, z, k) for z, k in zips])
    print(f"\n" + "=" * 60 + "\nRESULTS\n" + "=" * 60)
    for r in res:
        if r["status"] == "ok":
            print(f"  {r['book']}: OK | {r['lines']}l | {r['elapsed']}s | reasoning: {r['reasoning_chars']//1000}K")
        else:
            print(f"  {r['book']}: {r['status']}")
    t = sum(r.get("elapsed", 0) for r in res if r["status"] == "ok")
    print(f"\n  {sum(1 for r in res if r['status']=='ok')}/{len(res)} OK, {t:.1f}s")

if __name__ == "__main__":
    asyncio.run(main())
