#!/usr/bin/env python3
"""
答案文件语义切分 Pipeline — 用 DeepSeek V4 Flash 同款方法切答案
L1: 答案全文 → 章质量评估
L2: 单章 → 大题（选择题/非选择题）
L3: 大题 → 逐题答案段落
"""
import asyncio, json, os, sys, time, logging, re

sys.path.insert(0, '/home/lch/Projects/FeClaw')
from dotenv import load_dotenv
load_dotenv('/home/lch/Projects/FeClaw/.env')
import httpx

DS_KEY = os.environ.get('DEEPSEEK_API_KEY', '')
DS_API = 'https://api.deepseek.com/chat/completions'
MODEL = 'deepseek-v4-flash'

ANSWER_PATH = '/home/lch/data/test_papers_mineru/化学_必修_第一册_化学_必修_第一册_试卷.zip_试卷答案/full.md'
PAPER_QUESTIONS_PATH = '/home/lch/data/test_papers_mineru/chem_b1_parsed/final_questions.json'
OUT_DIR = '/home/lch/data/test_papers_mineru/chem_b1_parsed'
os.makedirs(OUT_DIR, exist_ok=True)
RAW_DIR = os.path.join(OUT_DIR, 'raw_answers_parse')
os.makedirs(RAW_DIR, exist_ok=True)

LOG = os.path.join(OUT_DIR, 'parse_answers.log')
logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s',
                    handlers=[logging.FileHandler(LOG, encoding='utf-8'), logging.StreamHandler()])
log = logging.getLogger('ans_parse')

CONCURRENCY = 16
RETRY_LIMIT = 3
API_TIMEOUT = 300
LLM_COUNTER = 0

# ── Prompts ──

L1_PROMPT = '''你是一个试卷结构分析专家。

任务：对试卷答案的 Markdown 文本进行精确的逐行语义切分，按「章质量评估」拆分。

## 输入格式
每行前面有行号标记 `L00001:` 格式。

## 可识别的章节标题模式（按优先级）：
1. "# 第X章质量评估"（如 # 第一章质量评估）
2. "# 第X章学业质量评估"
3. "# 期末质量评估" / "# 模块综合检测"

## 输出格式
```json
{
  "chapters": [
    {"title": "第一章质量评估", "line_start": 1, "line_end": 50},
    {"title": "第二章质量评估", "line_start": 51, "line_end": 100}
  ]
}
```
行号范围必须精确对应原文行号。'''

L2_PROMPT = '''你是一个试卷结构分析专家。

任务：对某个「章质量评估」的答案内容，按大题类型拆分。

## 输入格式
每行前面有行号标记 `L00001:` 格式。

## 可识别的题型标题：
- "一、选择题" 或 "选择题"
- "二、非选择题" 或 "非选择题" / "填空题" / "解答题"

注意：答案文件中可能没有显式的题型标题行。
请根据答案内容的语义自行判断哪里是选择题答案、哪里是非选择题答案。
选择题答案通常是以「解析:」开头的段落组成。
非选择题答案通常是直接写答案（化学式、编号如"18.(1)"、"答案:"等）。

## 输出格式
```json
{
  "sections": [
    {"type": "一、选择题", "line_start": 5, "line_end": 80, "question_count": 16},
    {"type": "二、非选择题", "line_start": 81, "line_end": 130, "question_count": 4}
  ]
}
```
行号范围必须精确。question_count 尽量从内容中推断。'''

L3_PROMPT = '''你是一个答案拆分专家。

任务：将某个大题板块的答案内容精确拆分为单个题目的答案段落。

## 输入格式
每行前面有行号标记 `L00001:` 格式，代表试卷答案的原始文本。

## 选择题答案识别方式：
- 每个「解析:」或「解析 」开头的内容 = 一道选择题的答案
- 每道题的答案段落以「解析:」开头，持续到下一个「解析:」或章节结束
- 答案中可能提取出选项字母（如「A项正确」「B项错误」等形式）
- 答案段落可能包含化学式（$\\mathrm{...}$）、图片(![](images/xxx.jpg))等

## 非选择题答案识别方式：
- 每个带编号的答案（如"18.(1)" "(2)" "答案:"等）或空行分隔的段落 = 一道非选择题的答案
- 非选择题答案通常包含化学方程式、计算结果、填空内容等
- 多个小问(1)(2)(3)都属于同一道大题

## 输出格式
```json
{
  "answers": [
    {
      "number": 1,
      "answer_text": "解析:将FeCl₃饱和溶液与NaOH浓溶液混合生成Fe(OH)₃沉淀...A项错误",
      "answer_letter": "A",
      "has_explanation": true
    },
    {
      "number": 2,
      "answer_text": "解析:钠是银白色金属...",
      "answer_letter": "B",
      "has_explanation": true
    },
    {
      "number": 3,
      "answer_text": "18.(1)②③④① (2)Fe₂O₃ + 3CO...",
      "answer_letter": null,
      "has_explanation": false
    }
  ]
}
```
number 字段从 1 开始递增。选择题答案需提取 answer_letter（A/B/C/D）。非选择题的 answer_letter 为 null。'''


# ── 工具函数 ──

def save_raw(messages, resp, tag):
    global LLM_COUNTER
    LLM_COUNTER += 1
    with open(os.path.join(RAW_DIR, f'{LLM_COUNTER:04d}_{tag}_req.json'), 'w', encoding='utf-8') as f:
        json.dump({'messages': messages}, f, ensure_ascii=False, indent=2)
    with open(os.path.join(RAW_DIR, f'{LLM_COUNTER:04d}_{tag}_resp.json'), 'w', encoding='utf-8') as f:
        json.dump(resp, f, ensure_ascii=False, indent=2)

def parse_json(text):
    """从 LLM 响应中提取 JSON（处理LaTeX反斜杠）"""
    for marker in ['```json', '```']:
        s = text.find(marker)
        if s >= 0:
            s = text.find('\n', s) + 1
            e = text.rfind('```')
            if e > s:
                text = text[s:e].strip()
                break
    
    # Try to find outermost { }
    s = text.find('{')
    e = text.rfind('}') + 1
    if e > s:
        text = text[s:e]
    
    # Sanitize: escape LaTeX backslashes for valid JSON
    # Valid JSON escapes: \\, \", \/, \b, \f, \n, \r, \t, \uXXXX
    sanitized = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == '\\' and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt in '\\"':
                # \\ or \" — valid JSON, keep
                sanitized.append(ch)
                sanitized.append(nxt)
                i += 2
            elif nxt == 'u' and i + 5 < len(text):
                # \uXXXX — check if 4 hex digits follow
                try:
                    int(text[i+2:i+6], 16)
                    sanitized.append(text[i:i+6])
                    i += 6
                except ValueError:
                    sanitized.append('\\\\' + nxt)
                    i += 2
            else:
                sanitized.append('\\\\' + nxt)
                i += 2
        else:
            sanitized.append(ch)
            i += 1
    text = ''.join(sanitized)
    
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    
    for key in ('chapters', 'sections', 'answers'):
        if key in data:
            return data[key]
    if isinstance(data, list):
        return data
    return [data] if isinstance(data, dict) else []

async def call_ds(messages, tag):
    for attempt in range(1, RETRY_LIMIT + 1):
        try:
            body = {'model': MODEL, 'messages': messages,
                    'max_tokens': 32768, 'temperature': 0.2,
                    'thinking': {'type': 'disabled'}}
            async with httpx.AsyncClient(timeout=API_TIMEOUT) as cli:
                t0 = time.time()
                r = await cli.post(DS_API, json=body,
                    headers={'Authorization': f'Bearer {DS_KEY}', 'Content-Type': 'application/json'})
                elapsed = time.time() - t0
            result = r.json()
            if 'error' in result:
                raise Exception(f"API error: {result['error']}")
            content = result['choices'][0]['message']['content']
            save_raw(messages, result, tag)
            log.info(f"[{tag}] attempt={attempt} {elapsed:.1f}s")
            return content, elapsed
        except Exception as e:
            log.warning(f"[{tag}] attempt {attempt}: {e}")
            if attempt < RETRY_LIMIT:
                await asyncio.sleep(3 * attempt)
    raise Exception(f"[{tag}] All failed")


# ── Phase L1: 答案全文 → 章 ──

async def phase_l1():
    log.info("=" * 50)
    log.info("Phase L1: 答案全文 → 章")
    
    with open(ANSWER_PATH, encoding='utf-8') as f:
        text = f.read()
    lines = text.split('\n')
    numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(lines))
    log.info(f"答案文件: {len(lines)} 行, {len(text)} 字符")
    
    out = os.path.join(OUT_DIR, 'ans_l1_chapters.json')
    if os.path.exists(out):
        with open(out) as f:
            cached = json.load(f)
            return cached.get('chapters', []) if isinstance(cached, dict) else cached
    
    content, elapsed = await call_ds([
        {'role': 'system', 'content': L1_PROMPT},
        {'role': 'user', 'content': numbered}
    ], 'L1_ans')
    
    chapters = parse_json(content)
    for ch in chapters:
        if ch.get('line_start', 0) < 1: ch['line_start'] = 1
        if ch.get('line_end', 0) > len(lines): ch['line_end'] = len(lines)
    
    result = {'chapters': chapters, 'elapsed_s': round(elapsed, 1), 'total_lines': len(lines)}
    with open(out, 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    
    log.info(f"[L1] 发现 {len(chapters)} 章")
    for ch in chapters:
        log.info(f"  {ch['title']}: L{ch['line_start']}-L{ch['line_end']}")
    return chapters


# ── Phase L2: 章 → 大题板块 ──

async def phase_l2_one(ch, lines, sem):
    title = ch['title']
    safe = re.sub(r'[^\w\u4e00-\u9fff]', '_', title)
    out = os.path.join(OUT_DIR, f'ans_l2_{safe}.json')
    if os.path.exists(out):
        with open(out) as f:
            cached = json.load(f)
            return cached if isinstance(cached, dict) else {'sections': cached}
    
    s, e = ch['line_start'], ch['line_end']
    ch_lines = lines[s-1:e]
    numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(ch_lines))
    
    async with sem:
        content, elapsed = await call_ds([
            {'role': 'system', 'content': L2_PROMPT},
            {'role': 'user', 'content': f'## {title}\n\n{numbered}'}
        ], f'L2_{safe[:10]}')
        
        sections = parse_json(content)
        for sec in sections:
            if 'line_start' in sec: sec['line_start'] += s - 1
            if 'line_end' in sec: sec['line_end'] += s - 1
        
        result = {'chapter': title, 'sections': sections, 'elapsed_s': round(elapsed, 1)}
        with open(out, 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        
        log.info(f"[L2] {title}: {len(sections)} 大题")
        for sec in sections:
            log.info(f"  {sec.get('type','?')}: L{sec.get('line_start','?')}-{sec.get('line_end','?')} cnt={sec.get('question_count','?')}")
        return result

async def phase_l2(chapters, lines):
    sem = asyncio.Semaphore(CONCURRENCY)
    tasks = [phase_l2_one(ch, lines, sem) for ch in chapters]
    results = await asyncio.gather(*tasks)
    all_sec = []
    for r in results:
        for sec in r.get('sections', []):
            all_sec.append({**sec, 'chapter': r['chapter']})
    log.info(f"[L2] 总计 {len(all_sec)} 大题")
    return all_sec


# ── Phase L3: 大题 → 逐题答案段落 ──

async def phase_l3_one(sec, lines, sem):
    ch_title = sec['chapter']
    sec_type = sec.get('type', '未知')
    safe_ch = re.sub(r'[^\w\u4e00-\u9fff]', '_', ch_title)[:12]
    safe_sec = re.sub(r'[^\w\u4e00-\u9fff]', '_', sec_type)[:8]
    out = os.path.join(OUT_DIR, f'ans_l3_{safe_ch}_{safe_sec}.json')
    if os.path.exists(out):
        with open(out) as f:
            return json.load(f)
    
    s, e = sec['line_start'], sec['line_end']
    sec_lines = lines[s-1:e]
    numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(sec_lines, start=s))
    
    async with sem:
        content, elapsed = await call_ds([
            {'role': 'system', 'content': L3_PROMPT},
            {'role': 'user', 'content': f'## {ch_title} — {sec_type}\n\n{numbered}'}
        ], f'L3_{safe_sec}')
        
        answers = parse_json(content)
        result = {
            'chapter': ch_title, 'section_type': sec_type,
            'line_start': s, 'line_end': e,
            'answers': answers, 'elapsed_s': round(elapsed, 1),
        }
        with open(out, 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        
        log.info(f"[L3] {ch_title}/{sec_type}: {len(answers)} 个答案段落")
        return result

async def phase_l3(sections, lines):
    sem = asyncio.Semaphore(CONCURRENCY)
    tasks = [phase_l3_one(sec, lines, sem) for sec in sections]
    results = await asyncio.gather(*tasks)
    all_answers = []
    for r in results:
        for a in r.get('answers', []):
            all_answers.append({**a, 'chapter': r['chapter'], 'section_type': r['section_type']})
    log.info(f"[L3] 总计 {len(all_answers)} 个答案段落")
    return all_answers


# ── 对齐：试卷题目 ↔ 答案段落 ──

def align(paper_questions, answer_entries):
    """按 chapter + section_type + number 对齐"""
    aligned = 0
    for q in paper_questions:
        ch = q.get('chapter', '')
        sec = q.get('section_type', '')
        num = q.get('number', 0)
        
        # Find matching answer
        for a in answer_entries:
            if a.get('chapter') == ch and a.get('section_type') == sec and a.get('number') == num:
                q['answer'] = a.get('answer_letter') or ''
                q['answer_text'] = a.get('answer_text', '')[:500]
                aligned += 1
                break
    
    log.info(f"[align] 对齐 {aligned}/{len(paper_questions)} 题")
    return paper_questions


# ── Main ──

async def main():
    t0 = time.time()
    log.info("=" * 60)
    log.info("📝 答案语义切分 Pipeline")
    
    # Load paper questions for reference
    with open(PAPER_QUESTIONS_PATH) as f:
        paper = json.load(f)
    paper_questions = paper['questions']
    log.info(f"试卷题目: {len(paper_questions)} 题")
    
    # Load answer file
    with open(ANSWER_PATH, encoding='utf-8') as f:
        ans_text = f.read()
    ans_lines = ans_text.split('\n')
    
    # L1
    chapters = await phase_l1()
    if not chapters:
        log.error("L1 无结果")
        return
    
    # L2
    sections = await phase_l2(chapters, ans_lines)
    if not sections:
        log.error("L2 无结果")
        return
    
    # L3
    answer_entries = await phase_l3(sections, ans_lines)
    
    # Align
    paper_questions = align(paper_questions, answer_entries)
    
    # Save
    result = {
        'subject': '化学', 'book': '必修第一册',
        'paper_chapters': paper.get('chapters', []),
        'answer_chapters': chapters,
        'answer_sections': sections,
        'answer_entries': answer_entries,
        'questions': paper_questions,
        'stats': {
            'paper_questions': len(paper_questions),
            'answer_entries': len(answer_entries),
            'aligned': sum(1 for q in paper_questions if q.get('answer')),
            'elapsed_s': round(time.time() - t0, 1),
            'api_calls': LLM_COUNTER,
        }
    }
    
    out = os.path.join(OUT_DIR, 'final_aligned_questions.json')
    with open(out, 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    
    log.info(f"\n{'='*60}")
    log.info(f"✅ 完成!")
    log.info(f"  答案段落: {len(answer_entries)}")
    log.info(f"  对齐题目: {result['stats']['aligned']}/{len(paper_questions)}")
    log.info(f"  耗时: {result['stats']['elapsed_s']:.1f}s")
    log.info(f"  API调用: {LLM_COUNTER} 次")
    log.info(f"  输出: {out}")
    log.info(f"{'='*60}")
    
    # Preview
    log.info("\n前5题答案对齐:")
    for q in paper_questions[:5]:
        log.info(f"  Q{q['number']:2d}: {str(q.get('answer','?')):4s} | {q['text'][:35]}...")
    log.info("")

if __name__ == '__main__':
    asyncio.run(main())
