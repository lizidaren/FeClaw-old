#!/usr/bin/env python3
"""
试卷题目拆分 Pipeline v1 — 化学必修一测试版

分层 "二分法" 拆分（每一级只做一级拆分，不跳级）：
  L1: Flash 深度思考 → 试卷全文 → 章质量评估（"第X章质量评估"）
  L2: Flash 深度思考 → 单章 → 大题板块（"一、选择题" / "二、非选择题"）
  L3: Flash 深度思考 → 大题板块 → 单题（题干+选项+答案号）

先跑 化学必修一 验证效果。
"""
import asyncio, json, os, sys, time, logging, uuid, re
from datetime import datetime
from pathlib import Path

sys.path.insert(0, '/home/lch/Projects/FeClaw')
from dotenv import load_dotenv
load_dotenv('/home/lch/Projects/FeClaw/.env')
import httpx

# ── 配置 ──────────────────────────────────────────────
DS_KEY = os.environ.get('DEEPSEEK_API_KEY', '')
DS_API = 'https://api.deepseek.com/chat/completions'
MODEL_FLASH = 'deepseek-v4-flash'

# 输入文件
PAPER_MD   = '/home/lch/data/test_papers_mineru/化学_必修_第一册_化学_必修_第一册_试卷.zip_试卷/full.md'
ANSWER_MD  = '/home/lch/data/test_papers_mineru/化学_必修_第一册_化学_必修_第一册_试卷.zip_试卷答案/full.md'
IMAGES_DIR = '/home/lch/data/test_papers_mineru/化学_必修_第一册_化学_必修_第一册_试卷.zip_试卷/images'

# 输出
OUT_DIR = '/home/lch/data/test_papers_mineru/chem_b1_parsed'
os.makedirs(OUT_DIR, exist_ok=True)

# 运行时
MAX_CONCURRENT_L1 = 1   # L1 只有 1 个任务
MAX_CONCURRENT_L2 = 4   # 章级别并行
MAX_CONCURRENT_L3 = 8   # 大题级别并行
RETRY_LIMIT = 3
API_TIMEOUT = 300

# 日志
LOG_PATH = os.path.join(OUT_DIR, 'pipeline.log')
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[logging.FileHandler(LOG_PATH, encoding='utf-8'), logging.StreamHandler()]
)
log = logging.getLogger('exam_parse')

# 原始 LLM 响应落盘
RAW_DIR = os.path.join(OUT_DIR, 'raw_responses')
os.makedirs(RAW_DIR, exist_ok=True)
LLM_RAW_COUNTER = 0


# ── LLM 调用 ──────────────────────────────────────────

def save_raw_response(messages, response_json, level_tag):
    """保存原始 LLM 请求/响应，防止解析失败浪费 API 费用"""
    global LLM_RAW_COUNTER
    LLM_RAW_COUNTER += 1
    key = f"{level_tag}_{LLM_RAW_COUNTER:04d}"
    with open(os.path.join(RAW_DIR, f'{key}_req.json'), 'w', encoding='utf-8') as f:
        json.dump({'messages': messages}, f, ensure_ascii=False, indent=2)
    with open(os.path.join(RAW_DIR, f'{key}_resp.json'), 'w', encoding='utf-8') as f:
        json.dump(response_json, f, ensure_ascii=False, indent=2)
    return key


async def call_ds(messages, level_tag='llm', model=MODEL_FLASH, thinking=True):
    """调用 DeepSeek API，自动重试，保存原始响应"""
    for attempt in range(1, RETRY_LIMIT + 1):
        try:
            body = {
                'model': model,
                'messages': messages,
                'max_tokens': 32768,
                'temperature': 0.2,
            }
            if thinking:
                body['thinking'] = {'type': 'enabled'}
            
            async with httpx.AsyncClient(timeout=API_TIMEOUT) as cli:
                t0 = time.time()
                r = await cli.post(DS_API, json=body,
                    headers={'Authorization': f'Bearer {DS_KEY}', 'Content-Type': 'application/json'})
                elapsed = time.time() - t0
            
            result = r.json()
            if 'error' in result:
                raise Exception(f"API error: {result['error']}")
            
            # 保存原始响应
            key = save_raw_response(messages, result, level_tag)
            log.info(f"[{level_tag}] attempt={attempt} elapsed={elapsed:.1f}s saved={key}")
            
            return result['choices'][0]['message']['content'], elapsed
        
        except Exception as e:
            log.warning(f"[{level_tag}] attempt {attempt}/{RETRY_LIMIT} failed: {e}")
            if attempt < RETRY_LIMIT:
                await asyncio.sleep(5 * attempt)
    
    raise Exception(f"[{level_tag}] All {RETRY_LIMIT} attempts failed")


# ── Prompts ───────────────────────────────────────────

L1_PROMPT = '''你是一个试卷结构分析专家。

任务：对 MinerU 输出的试卷 Markdown 文本进行精确的逐行语义切分，按「章质量评估」拆分。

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
    {
      "title": "第一章质量评估",
      "line_start": 15,
      "line_end": 150
    },
    {
      "title": "第二章质量评估",
      "line_start": 151,
      "line_end": 300
    }
  ]
}
```
行号范围必须精确对应原文行号。每章的 line_end 应在下一章开始前一行，或文件末尾。'''


L2_PROMPT = '''你是一个试卷题目类型分析专家。

任务：对某个「章质量评估」的试卷内容，按大题类型拆分。

## 输入格式
每行前面有行号标记 `L00001:` 格式。

## 可识别的大题类型：
- "一、选择题"（单选题）
- "二、选择题"（多选题，如果有）
- "二、非选择题"（或"填空题"/"解答题"/"简答题"）

## 输出格式
```json
{
  "sections": [
    {
      "type": "一、选择题",
      "line_start": 10,
      "line_end": 50,
      "question_count": 10
    },
    {
      "type": "二、非选择题",
      "line_start": 51,
      "line_end": 80,
      "question_count": 4
    }
  ]
}
```
行号范围必须精确。'''


L3_PROMPT = '''你是一个题目拆分专家。

任务：将某个大题板块的内容（如"一、选择题"或"二、非选择题"）精确拆分为单个题目。

## 输入格式
每行前面有行号标记 `L00001:` 格式。

每道题包括：
- 题干
- 选项（选择题 A/B/C/D，可能在同段或分行）
- 可能的表格、图片引用
- 选择题答案号紧跟在题后（文本中的 "1．A" 或 "1.A" 或 "1 A" 等形式）

## 判断题目边界的方式：
1. 选择题：每个新题号（1．/2．/3．或 1./2./3.）为题目起点
2. 非选择题：每个新题号或带分值标注为题目起点
3. 子题（(1)(2)(3)）：属于上一题的子部分，不作单独分离
4. 双栏文本或多列布局：按语义合并

## 输出格式
```json
{
  "questions": [
    {
      "number": 1,
      "text": "下列有关分散系的叙述中错误的是",
      "options": [
        "A. 将FeCl₃饱和溶液与NaOH浓溶液混合，可制得Fe(OH)₃胶体",
        "B. 分散系根据分散质粒子直径大小分为溶液、胶体和浊液三类",
        "C. 利用丁达尔效应可以区分溶液和胶体",
        "D. 纳米材料分散到液体分散剂中可能得到胶体"
      ],
      "answer": "A",
      "has_table": false,
      "has_image": false,
      "images": []
    }
  ]
}
```


'''

# ── 读取 & 编号 ─────────────────────────────────────

def load_numbered(filepath, label='内容'):
    with open(filepath, 'r', encoding='utf-8') as f:
        md = f.read()
    lines = md.split('\n')
    numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(lines))
    log.info(f"[load] {label}: {len(lines)} 行, {len(md)} 字符")
    return md, lines, numbered


# ── L1: 试卷全文 → 章 ────────────────────────────────

async def phase1_l1():
    log.info("=" * 50)
    log.info("Phase L1: 试卷全文 → 章质量评估")
    
    md, lines, numbered = load_numbered(PAPER_MD, '化学必修一试卷')
    
    out_path = os.path.join(OUT_DIR, 'l1_chapters.json')
    if os.path.exists(out_path):
        with open(out_path) as f:
            return json.load(f)
    
    messages = [
        {'role': 'system', 'content': L1_PROMPT},
        {'role': 'user', 'content': numbered}
    ]
    
    content, elapsed = await call_ds(messages, level_tag='L1')
    
    # 解析 JSON
    chapters = parse_json_from_llm(content)
    if not chapters:
        log.error("L1 解析失败，无有效章节")
        return []
    
    # 校验
    for ch in chapters:
        if ch.get('line_start', 0) < 1:
            ch['line_start'] = 1
        if ch.get('line_end', 0) > len(lines):
            ch['line_end'] = len(lines)
        # 提取标题纯文本
        ch['title'] = ch.get('title', '未知章节').strip()
    
    result = {'chapters': chapters, 'elapsed_s': round(elapsed, 1), 'total_lines': len(lines)}
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    
    log.info(f"[L1] 发现 {len(chapters)} 个章节, 耗时 {elapsed:.1f}s")
    for ch in chapters:
        log.info(f"  {ch['title']}: L{ch['line_start']}-L{ch['line_end']}")
    
    return chapters


# ── L2: 单章 → 大题板块 ──────────────────────────────

async def phase2_l2_one(chapter, md_lines, sem):
    """对单个章节进行 L2 切分"""
    title = chapter['title']
    safe = re.sub(r'[^\w\u4e00-\u9fff]', '_', title)
    out_path = os.path.join(OUT_DIR, f'l2_{safe}.json')
    
    if os.path.exists(out_path):
        with open(out_path) as f:
            return json.load(f)
    
    s, e = chapter['line_start'], chapter['line_end']
    chapter_lines = md_lines[s-1:e]
    # 重要：每章从 L1 开始编号，不保留全局行号。LLM 对局部编号更准确
    numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(chapter_lines))
    
    async with sem:
        messages = [
            {'role': 'system', 'content': L2_PROMPT},
            {'role': 'user', 'content': f'## {title}\n\n{numbered}'}
        ]
        
        content, elapsed = await call_ds(messages, level_tag=f'L2_{safe[:10]}')
        
        sections = parse_json_from_llm(content)
        if not sections:
            log.warning(f"[L2] {title} 解析无有效大题")
            sections = []
        
        # 调整行号为全局行号
        for sec in sections:
            if 'line_start' in sec:
                sec['line_start'] = sec['line_start'] + s - 1
            if 'line_end' in sec:
                sec['line_end'] = sec['line_end'] + s - 1
        
        result = {'chapter': title, 'sections': sections, 'elapsed_s': round(elapsed, 1)}
        with open(out_path, 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        
        log.info(f"[L2] {title}: {len(sections)} 个大题, {elapsed:.1f}s")
        for sec in sections:
            log.info(f"  {sec.get('type','?')}: L{sec.get('line_start','?')}-L{sec.get('line_end','?')}")
        
        return result


async def phase2_l2(chapters, md_lines):
    log.info("=" * 50)
    log.info("Phase L2: 单章 → 大题板块")
    
    sem = asyncio.Semaphore(MAX_CONCURRENT_L2)
    tasks = [phase2_l2_one(ch, md_lines, sem) for ch in chapters]
    results = await asyncio.gather(*tasks)
    
    all_sections = []
    for r in results:
        for sec in r.get('sections', []):
            all_sections.append({**sec, 'chapter': r['chapter']})
    
    log.info(f"[L2] 总计 {len(all_sections)} 个大题")
    return all_sections


# ── L3: 大题板块 → 单题 ──────────────────────────────

async def phase3_l3_one(section, md_lines, sem):
    """对单个大题板块进行题目切分"""
    ch_title = section['chapter']
    sec_type = section.get('type', '未知')
    safe_ch = re.sub(r'[^\w\u4e00-\u9fff]', '_', ch_title)[:15]
    safe_sec = re.sub(r'[^\w\u4e00-\u9fff]', '_', sec_type)[:10]
    out_path = os.path.join(OUT_DIR, f'l3_{safe_ch}_{safe_sec}.json')
    
    if os.path.exists(out_path):
        with open(out_path) as f:
            return json.load(f)
    
    s, e = section['line_start'], section['line_end']
    sec_lines = md_lines[s-1:e]
    numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(sec_lines, start=s))
    
    async with sem:
        messages = [
            {'role': 'system', 'content': L3_PROMPT},
            {'role': 'user', 'content': f'## {ch_title} — {sec_type}\n\n{numbered}'}
        ]
        
        content, elapsed = await call_ds(messages, level_tag=f'L3_{safe_sec}')
        
        questions = parse_json_from_llm(content)
        if not questions:
            log.warning(f"[L3] {ch_title}/{sec_type} 解析无有效题目")
            questions = []
        
        result = {
            'chapter': ch_title, 'section_type': sec_type,
            'line_start': s, 'line_end': e,
            'questions': questions, 'elapsed_s': round(elapsed, 1),
        }
        with open(out_path, 'w', encoding='utf-8') as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        
        log.info(f"[L3] {ch_title}/{sec_type}: {len(questions)} 题, {elapsed:.1f}s")
        
        return result


async def phase3_l3(sections, md_lines):
    log.info("=" * 50)
    log.info("Phase L3: 大题板块 → 单题")
    
    sem = asyncio.Semaphore(MAX_CONCURRENT_L3)
    tasks = [phase3_l3_one(sec, md_lines, sem) for sec in sections]
    results = await asyncio.gather(*tasks)
    
    all_questions = []
    q_count = 0
    for r in results:
        for q in r.get('questions', []):
            q_count += 1
            all_questions.append({
                **q,
                'chapter': r['chapter'],
                'section_type': r['section_type'],
            })
    
    log.info(f"[L3] 总计 {q_count} 道题")
    return all_questions


# ── 答案匹配 ─────────────────────────────────────────

def parse_answers(answer_md):
    """解析答案文件，按章节组织答案"""
    with open(answer_md, 'r', encoding='utf-8') as f:
        content = f.read()
    
    # 按 ## 标题切分章节
    lines = content.split('\n')
    chapters = {}
    current_ch = None
    current_answers = []
    
    for i, line in enumerate(lines):
        if line.startswith('## '):
            if current_ch and current_answers:
                chapters[current_ch] = '\n'.join(current_answers)
            current_ch = line.lstrip('#').strip()
            current_answers = []
        elif current_ch:
            current_answers.append(line)
    
    if current_ch and current_answers:
        chapters[current_ch] = '\n'.join(current_answers)
    
    log.info(f"[answers] 发现 {len(chapters)} 个答案章节")
    return chapters


def match_answers(questions, answer_chapters):
    """将答案与问题匹配（按章节名+段落位置对齐）"""
    matched = 0
    for q in questions:
        ch = q.get('chapter', '')
        q_num = q.get('number', 0)
        sec_type = q.get('section_type', '')
        
        # 找对应章
        ans_text = None
        for ch_name, text in answer_chapters.items():
            if ch in ch_name or ch_name in ch:
                ans_text = text
                break
        if not ans_text:
            continue
        
        # 按空行分段，每段对应一题
        paragraphs = []
        current = []
        for line in ans_text.split('\n'):
            line = line.strip()
            if not line:
                if current:
                    paragraphs.append(' '.join(current))
                    current = []
            else:
                current.append(line)
        if current:
            paragraphs.append(' '.join(current))
        
        # 过滤出含内容的段落（排除章节标题等短文本）
        content_paras = [p for p in paragraphs if len(p) > 20 or '解析' in p]
        
        if q_num <= 0 or q_num > len(content_paras):
            continue
        
        para = content_paras[q_num - 1]
        
        if '非选择' in sec_type:
            # 非选择题：存整段解析
            q['answer'] = para[:500]
            q['explanation'] = para[:1000]
            matched += 1
        else:
            # 选择题：从 "A项正确/错误" 中提取选项字母
            found = None
            # Try explicit patterns first
            m = re.search(r'[，,]\s*([A-D])\s*项', para)
            if m:
                found = m.group(1)
            else:
                # Look for "A．B．C．D." style
                for letter in ['A', 'B', 'C', 'D', 'E']:
                    if re.search(rf'[\s,，；;]\s*{letter}\s*[项选]', para):
                        found = letter
                        break
                if not found:
                    # Count which option is most mentioned positively
                    import collections
                    counts = collections.Counter()
                    for letter in ['A', 'B', 'C', 'D']:
                        if re.search(rf'{letter}\s*项\s*(正确|符合|可以)', para):
                            counts[letter] += 1
                    if counts:
                        found = counts.most_common(1)[0][0]
            
            if found:
                q['answer'] = found
                q['explanation'] = para[:500]
                matched += 1
                log.debug(f"  Matched Q{q_num}: {found}")
    
    log.info(f"[match] 匹配了 {matched}/{len(questions)} 道题的答案")
    return questions


# ── 辅助 ─────────────────────────────────────────────

def parse_json_from_llm(text):
    """从 LLM 响应中提取 JSON"""
    # Try ```json ... ``` block first
    js_s = text.find('```json')
    if js_s >= 0:
        js_s = text.find('\n', js_s) + 1
        js_e = text.rfind('```')
        if js_e > js_s:
            text = text[js_s:js_e].strip()
    else:
        # Try ``` ... ``` block
        js_s = text.find('```')
        if js_s >= 0:
            js_s = text.find('\n', js_s) + 1
            js_e = text.rfind('```')
            if js_e > js_s:
                text = text[js_s:js_e].strip()
        else:
            # Try plain JSON object
            js_s = text.find('{')
            js_e = text.rfind('}') + 1
            if js_e > js_s:
                text = text[js_s:js_e]
    
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as e:
        log.error(f"JSON 解析失败: {e}")
        log.debug(f"原始文本: {text[:500]}")
        return []
    
    # Normalize: if root has "chapters"/"sections"/"questions", extract it
    for key in ('chapters', 'sections', 'questions'):
        if key in parsed:
            return parsed[key]
    
    # If it's a list, return directly
    if isinstance(parsed, list):
        return parsed
    
    return [parsed] if isinstance(parsed, dict) else []


# ── 主流程 ───────────────────────────────────────────

async def main():
    t0 = time.time()
    log.info("=" * 60)
    log.info(f"试卷题目拆分 Pipeline — 化学必修一")
    log.info(f"试卷: {PAPER_MD}")
    log.info(f"答案: {ANSWER_MD}")
    log.info(f"输出: {OUT_DIR}")
    log.info("=" * 60)
    
    # 读取试卷
    md, md_lines, _ = load_numbered(PAPER_MD, '试卷')
    
    # Phase L1: 试卷 → 章
    chapters = await phase1_l1()
    if not chapters:
        log.error("L1 无结果，终止")
        return
    
    # Phase L2: 章 → 大题板块
    sections = await phase2_l2(chapters, md_lines)
    if not sections:
        log.error("L2 无结果，终止")
        return
    
    async def phase3_l3_all(sections, md_lines):
        sem = asyncio.Semaphore(MAX_CONCURRENT_L3)
        tasks = [phase3_l3_one(sec, md_lines, sem) for sec in sections]
        results = await asyncio.gather(*tasks)
        
        all_questions = []
        for r in results:
            for q in r.get('questions', []):
                all_questions.append({
                    **q,
                    'chapter': r['chapter'],
                    'section_type': r['section_type'],
                })
        
        log.info(f"[L3] 总计 {len(all_questions)} 道题")
        return all_questions
    
    # Phase L3: 大题 → 单题
    questions = await phase3_l3_all(sections, md_lines)
    
    # 答案匹配
    answer_chapters = parse_answers(ANSWER_MD)
    questions = match_answers(questions, answer_chapters)
    
    # 输出最终结果
    final = {
        'subject': '化学',
        'book': '必修 第一册',
        'source': '金版学案同步辅导与检测',
        'paper': '第一章质量评估 至 期末质量评估',
        'chapters': chapters,
        'sections': sections,
        'questions': questions,
        'stats': {
            'chapters': len(chapters),
            'sections': len(sections),
            'questions': len(questions),
            'answers_matched': sum(1 for q in questions if q.get('answer')),
            'elapsed_s': round(time.time() - t0, 1),
        }
    }
    
    final_path = os.path.join(OUT_DIR, 'final_questions.json')
    with open(final_path, 'w', encoding='utf-8') as f:
        json.dump(final, f, ensure_ascii=False, indent=2)
    
    # 打印统计
    log.info("=" * 60)
    log.info(f"✅ 处理完成!")
    log.info(f"  章节: {len(chapters)} | 大题: {len(sections)} | 题目: {len(questions)}")
    log.info(f"  已匹配答案: {sum(1 for q in questions if q.get('answer'))}/{len(questions)}")
    log.info(f"  总耗时: {final['stats']['elapsed_s']:.1f}s")
    log.info(f"  输出: {final_path}")
    log.info(f"  原始 LLM 响应: {RAW_DIR}/")
    log.info("=" * 60)
    
    # 预览前 3 题
    log.info("\n前 3 题预览:")
    for q in questions[:3]:
        log.info(f"  Q{q.get('number','?')}: {q.get('text','')[:50]}...")
        if q.get('options'):
            for opt in q['options'][:2]:
                log.info(f"    {opt[:40]}...")
        log.info(f"    答案: {q.get('answer','?')}")


if __name__ == '__main__':
    asyncio.run(main())
