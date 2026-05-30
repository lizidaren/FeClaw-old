#!/usr/bin/env python3
"""
试卷批量处理 — 在同一个 Python 进程内依次处理所有试卷
在每个试卷内用 64 线程并行。
"""
import asyncio, json, os, sys, time, logging, re

sys.path.insert(0, '/home/lch/Projects/FeClaw')
from dotenv import load_dotenv
load_dotenv('/home/lch/Projects/FeClaw/.env')
import httpx

DS_KEY = os.environ.get('DEEPSEEK_API_KEY', 'sk-5dd402c6e74a4bedb1f866c23807de1e')
DS_API = 'https://api.deepseek.com/chat/completions'
MODEL = 'deepseek-v4-flash'
RETRY = 3
TIMEOUT = 300

PAPERS_DIR = '/home/lch/data/test_papers_mineru'
OUT_BASE = '/home/lch/data/test_papers_mineru/parsed'
os.makedirs(OUT_BASE, exist_ok=True)

log = logging.getLogger('batch')
logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s',
                    handlers=[logging.FileHandler(os.path.join(OUT_BASE, 'batch.log'), encoding='utf-8'),
                              logging.StreamHandler()])

# ── 试卷定义 ─────────────────────────────────────────

PAPERS = [
    # (label, paper_md, answer_md_or_None, concurrency)
    ('化学必修二',
     f'{PAPERS_DIR}/化学_必修_第二册_化学_必修_第二册_质量评估.zip_金版学案 高中同步辅导与检测 化学必修二 （人教版/full.md',
     None, 64),
    ('化学选必三',
     f'{PAPERS_DIR}/化学_选择性必修_第三册_化学_选择性必修_第三册_试卷.zip_高中同步辅导与检测 化学 选择性必修3 （人教版/full.md',
     None, 64),
    ('数学必修一',
     f'{PAPERS_DIR}/数学_必修_第一册_数学_必修_第一册_试卷.zip_2025秋金版学案数学（A版）必修第一册检测卷/full.md',
     f'{PAPERS_DIR}/数学_必修_第一册_数学_必修_第一册_试卷.zip_2025秋金版学案数学（A版）必修第一册检测卷答案/full.md', 64),
    ('数学必修二',
     f'{PAPERS_DIR}/数学_必修_第二册_数学_必修_第二册_试卷.zip_2026春金版学案数学必修第二册（A版）检测卷+答/full.md',
     None, 64),
    ('数学选必一',
     f'{PAPERS_DIR}/数学_选择性必修_第一册_数学_选择性必修_第一册_试卷.zip_2025秋金版学案数学（A版）选择性必修第一册检测/full.md',
     None, 64),
    ('数学选必三',
     f'{PAPERS_DIR}/数学_选择性必修_第三册_数学_选择性必修_第三册_试卷.zip_高中金版选择性必修第三册检测卷/full.md',
     f'{PAPERS_DIR}/数学_选择性必修_第三册_数学_选择性必修_第三册_试卷.zip_高中金版选择性必修第三册检测卷答案/full.md', 64),
    ('物理必修一',
     f'{PAPERS_DIR}/物理_必修_第一册_物理_必修_第一册_试卷.zip_25秋  物理必修第一册   检测卷及答案（人教版/full.md',
     None, 64),
    ('物理必修二',
     f'{PAPERS_DIR}/物理_必修_第二册_物理_必修_第二册_试卷.zip_金版·物理·必修第二册（人教版）试卷+试卷答案/full.md',
     None, 64),
    ('物理必修三',
     f'{PAPERS_DIR}/物理_必修_第三册_物理_必修_第三册_试卷.zip_25秋   物理 必修第三册   检测卷及答案（人/full.md',
     None, 64),
    ('生物必修1',
     f'{PAPERS_DIR}/生物学_必修1_分子与细胞_生物学_必修1_分子与细胞_质量评估.zip_╛φ╫╙/full.md',
     f'{PAPERS_DIR}/生物学_必修1_分子与细胞_生物学_必修1_分子与细胞_质量评估.zip_╛φ╫╙┤≡░╕/full.md', 64),
    ('生物必修2',
     f'{PAPERS_DIR}/生物学_必修2_遗传与进化_生物学_必修2_遗传与进化_试卷.zip_金版学案生物学必修2（卷子+卷子答案）/full.md',
     None, 64),
    ('生物选必2',
     f'{PAPERS_DIR}/生物学_选择性必修2_生物与环境_生物学_选择性必修2_生物与环境_质量评估.zip_金版学案生物学选择性必修2质量评估及答案/full.md',
     None, 64),
    ('语文必修下册',
     f'{PAPERS_DIR}/语文_必修下册_语文_必修下册_试卷.zip_金版 高中语文必修下册-试卷（电子版）/full.md',
     None, 64),
]


# ── 工具函数 ─────────────────────────────────────────

async def call_ds(messages, model=MODEL, thinking=True, timeout=TIMEOUT, retries=RETRY):
    """调用 API，自动重试。
    增强逻辑：thinking=True 返回空 content → 自动降级为 thinking=False 重试
    """
    for attempt in range(1, retries + 2):  # +1 for thinking=False fallback
        try:
            use_thinking = thinking
            body = {'model': model, 'messages': messages, 'max_tokens': 32768, 'temperature': 0.2}
            if use_thinking:
                body['thinking'] = {'type': 'enabled'}
            async with httpx.AsyncClient(timeout=timeout) as cli:
                t0 = time.time()
                r = await cli.post(DS_API, json=body,
                    headers={'Authorization': f'Bearer {DS_KEY}', 'Content-Type': 'application/json'})
                elapsed = time.time() - t0
            result = r.json()
            if 'error' in result:
                raise Exception(f"API error: {result['error']}")
            content = result['choices'][0]['message']['content']
            
            # 增强：thinking 模式下返回空 → 降级为无思考重试
            if use_thinking and (not content or len(content.strip()) == 0):
                log.warning(f"  deep thinking 返回空, 降级为无思考重试 (attempt {attempt})")
                thinking = False
                continue
            
            return content, elapsed
        except Exception as e:
            log.warning(f"  attempt {attempt}: {e}")
            if attempt < retries:
                await asyncio.sleep(3 * attempt)
            elif thinking:
                # 异常后也降级尝试
                log.warning(f"  异常后降级为无思考重试")
                thinking = False
    return '', 0

def extract_json(text):
    """从 LLM 响应中提取 JSON（处理 LaTeX 反斜杠）"""
    for marker in ['```json', '```']:
        s = text.find(marker)
        if s >= 0:
            s = text.find('\n', s) + 1
            e = text.rfind('```')
            if e > s:
                text = text[s:e].strip()
                break
    s = text.find('{')
    e = text.rfind('}') + 1
    if e > s:
        text = text[s:e]
    # Escape LaTeX backslashes
    san = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == '\\' and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt in '\\"':
                san.append(ch); san.append(nxt); i += 2
            elif nxt == 'u' and i + 5 < len(text):
                try:
                    int(text[i+2:i+6], 16)
                    san.append(text[i:i+6]); i += 6
                except ValueError:
                    san.append('\\\\' + nxt); i += 2
            else:
                san.append('\\\\' + nxt); i += 2
        else:
            san.append(ch); i += 1
    text = ''.join(san)
    try:
        data = json.loads(text)
        for key in ('chapters', 'sections', 'answers', 'questions'):
            if key in data:
                return data[key]
        if isinstance(data, list):
            return data
        return [data]
    except:
        return []


# ── 试卷题目切分（L1+L2+L3）─────────────────────────

async def split_paper(paper_md, out_dir, concurrency):
    L123_PROMPTS = {
        'L1': '''你是一个试卷结构分析专家。任务：对试卷 Markdown 文本进行精确的行号切分，按「章质量评估」拆分。
可识别的章节标题：第X章质量评估 / 第X章学业质量评估 / 期末质量评估 / 模块综合检测
输出 JSON: {"chapters": [{"title": "...", "line_start": N, "line_end": N}]}
行号格式 L00001:，行号范围必须精确。''',
        'L2': '''你是一个试卷题目类型分析专家。任务：对某章质量评估，按大题类型拆分。
可识别：一、选择题 / 二、非选择题 / 填空题 / 解答题 / 简答题
输出 JSON: {"sections": [{"type": "...", "line_start": N, "line_end": N, "question_count": N}]}''',
        'L3_exam': '''你是一个题目拆分专家。任务：将大题板块精确拆为单题。
每道题含题干+选项（选择题）、图片引用。按题号（1．/2．/3．）判断边界。子题(1)(2)属于上一题。
输出 JSON: {"questions": [{"number": N, "text": "...", "options": [...], "answer": null, "has_table": bool}]}''',
        'L3_ans': '''你是一个答案拆分专家。任务：将大题板块的答案拆为逐题答案段落。
选择题以「解析:」为分隔。非选择题以编号(17.)(18.)为分隔。提取答案字母(A项正确/B项正确等)。
输出 JSON: {"answers": [{"number": N, "answer_text": "...", "answer_letter": "A", "has_explanation": true}]}''',
    }
    
    # Read file
    with open(paper_md, encoding='utf-8') as f:
        md = f.read()
    lines = md.split('\n')
    
    # L1
    log.info("  L1: 切章...")
    numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(lines))
    content, _ = await call_ds([
        {'role': 'system', 'content': L123_PROMPTS['L1']},
        {'role': 'user', 'content': numbered}
    ])
    chapters = extract_json(content)
    if not chapters:
        log.error("  L1 失败")
        return None, None
    log.info(f"  -> {len(chapters)} 章")
    
    # L2
    log.info("  L2: 切大题板块...")
    sem2 = asyncio.Semaphore(concurrency)
    
    async def l2_one(ch):
        title = ch['title']
        s, e = ch['line_start'], ch['line_end']
        ch_lines = lines[s-1:e]
        numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(ch_lines))
        async with sem2:
            content, _ = await call_ds([
                {'role': 'system', 'content': L123_PROMPTS['L2']},
                {'role': 'user', 'content': f'## {title}\n\n{numbered}'}
            ])
            secs = extract_json(content)
            for sec in secs:
                if 'line_start' in sec:
                    sec['line_start'] += s - 1
                if 'line_end' in sec:
                    sec['line_end'] += s - 1
            return {'chapter': title, 'sections': secs}
    
    l2_results = await asyncio.gather(*[l2_one(ch) for ch in chapters])
    all_secs = []
    for r in l2_results:
        for sec in r.get('sections', []):
            all_secs.append({**sec, 'chapter': r['chapter']})
    log.info(f"  -> {len(all_secs)} 大题")
    
    # L3: split questions
    log.info(f"  L3: 切单题 (并发={concurrency})...")
    sem3 = asyncio.Semaphore(concurrency)
    
    async def l3_exam_one(sec):
        ch_title = sec['chapter']
        sec_type = sec.get('type', '')
        s, e = sec['line_start'], sec['line_end']
        sec_lines = lines[s-1:e]
        numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(sec_lines, start=s))
        async with sem3:
            content, elapsed = await call_ds([
                {'role': 'system', 'content': L123_PROMPTS['L3_exam']},
                {'role': 'user', 'content': f'## {ch_title} — {sec_type}\n\n{numbered}'}
            ])
            qs = extract_json(content)
            log.info(f"    {ch_title[:10]}/{sec_type[:5]}: {len(qs)} 题 ({elapsed:.0f}s)")
            return {'chapter': ch_title, 'section_type': sec_type, 'questions': qs}
    
    l3_results = await asyncio.gather(*[l3_exam_one(sec) for sec in all_secs])
    all_qs = []
    for r in l3_results:
        for q in r.get('questions', []):
            all_qs.append({**q, 'chapter': r['chapter'], 'section_type': r['section_type']})
    log.info(f"  -> {len(all_qs)} 题")
    
    return chapters, all_qs, all_secs


# ── 答案切分（L1+L2+L3）─────────────────────────────

async def split_answers(answer_md, concurrency, paper_qs_count):
    with open(answer_md, encoding='utf-8') as f:
        md = f.read()
    lines = md.split('\n')
    
    # L1
    log.info("  Ans L1: 切章...")
    numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(lines))
    content, _ = await call_ds([
        {'role': 'system', 'content': '''你是一个试卷结构分析专家。任务：对试卷答案按章质量评估拆分。
可识别的章节标题：第X章质量评估 / 期末质量评估
输出 JSON: {"chapters": [{"title": "...", "line_start": N, "line_end": N}]}'''},
        {'role': 'user', 'content': numbered}
    ], thinking=False)
    chapters = extract_json(content)
    log.info(f"  -> {len(chapters)} 章")
    
    # L2
    log.info(f"  Ans L2: 切大题...")
    sem2 = asyncio.Semaphore(concurrency)
    
    async def l2_one(ch):
        title = ch['title']
        s, e = ch['line_start'], ch['line_end']
        ch_lines = lines[s-1:e]
        numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(ch_lines))
        async with sem2:
            content, _ = await call_ds([
                {'role': 'system', 'content': '''你是一个试卷结构分析专家。任务：对答案按大题类型拆分至选择题/非选择题。
输出 JSON: {"sections": [{"type": "...", "line_start": N, "line_end": N, "question_count": N}]}'''},
                {'role': 'user', 'content': f'## {title}\n\n{numbered}'}
            ], thinking=False)
            secs = extract_json(content)
            for sec in secs:
                if 'line_start' in sec:
                    sec['line_start'] += s - 1
                if 'line_end' in sec:
                    sec['line_end'] += s - 1
            return {'chapter': title, 'sections': secs}
    
    l2_results = await asyncio.gather(*[l2_one(ch) for ch in chapters])
    all_secs = []
    for r in l2_results:
        for sec in r.get('sections', []):
            all_secs.append({**sec, 'chapter': r['chapter']})
    log.info(f"  -> {len(all_secs)} 大题")
    
    # L3
    log.info(f"  Ans L3: 切答案段落 (并发={concurrency})...")
    sem3 = asyncio.Semaphore(concurrency)
    
    async def l3_ans_one(sec):
        ch_title = sec['chapter']
        sec_type = sec.get('type', '')
        s, e = sec['line_start'], sec['line_end']
        sec_lines = lines[s-1:e]
        numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(sec_lines, start=s))
        async with sem3:
            content, elapsed = await call_ds([
                {'role': 'system', 'content': '''你是一个答案拆分专家。将大题板块答案拆为逐题段落。
选择题以「解析:」分隔。非选择题以编号分隔。提取 answer_letter。
输出 JSON: {"answers": [{"number": N, "answer_text": "...", "answer_letter": null}]}'''},
                {'role': 'user', 'content': f'## {ch_title} — {sec_type}\n\n{numbered}'}
            ], thinking=False)
            ans = extract_json(content)
            log.info(f"    Ans/{sec_type[:5]}: {len(ans)} 段 ({elapsed:.0f}s)")
            return {'chapter': ch_title, 'section_type': sec_type, 'answers': ans}
    
    l3_results = await asyncio.gather(*[l3_ans_one(sec) for sec in all_secs])
    all_ans = []
    for r in l3_results:
        for a in r.get('answers', []):
            all_ans.append({**a, 'chapter': r['chapter'], 'section_type': r['section_type']})
    log.info(f"  -> {len(all_ans)} 答案段落")
    
    return all_ans


# ── 对齐 ─────────────────────────────────────────────

def align(questions, answer_entries):
    aligned = 0
    for q in questions:
        ch = q.get('chapter', '')
        sec = q.get('section_type', '')
        num = q.get('number', 0)
        for a in answer_entries:
            if a.get('chapter') == ch and a.get('section_type') == sec and a.get('number') == num:
                q['answer'] = a.get('answer_letter') or ''
                q['answer_text'] = a.get('answer_text', '')[:500]
                aligned += 1
                break
    return aligned


# ── 主循环 ──────────────────────────────────────────

async def main():
    total_start = time.time()
    results = {}
    
    for label, paper_md, answer_md, conc in PAPERS:
        if label == '化学必修一':
            continue
        
        out_dir = os.path.join(OUT_BASE, label)
        os.makedirs(out_dir, exist_ok=True)
        final = os.path.join(out_dir, 'final_aligned_questions.json')
        
        if os.path.exists(final):
            with open(final) as f:
                d = json.load(f)
            nq = len(d.get('questions', []))
            na = sum(1 for q in d.get('questions', []) if q.get('answer_text'))
            log.info(f"[{label}] ✅ 已完成, {nq}题/{na}有答案, 跳过")
            results[label] = {'questions': nq, 'with_answer': na}
            continue
        
        if not os.path.exists(paper_md):
            log.warning(f"[{label}] ❌ 试卷文件不存在: {paper_md[:60]}")
            continue
        
        # Resolve answer file
        resolved_ans = answer_md
        if not resolved_ans or not os.path.exists(resolved_ans):
            # Check if answers embedded in paper file
            with open(paper_md) as f:
                pmd = f.read()
            if '解析' in pmd or '答案' in pmd:
                resolved_ans = paper_md
                log.info(f"[{label}] 答案嵌入试卷文件")
            else:
                log.warning(f"[{label}] ❌ 无答案，跳过")
                continue
        
        t0 = time.time()
        log.info(f"\n{'='*60}")
        log.info(f"📝 [{label}] 开始 (64线程)")
        
        # Phase 1: Split paper
        chapters, questions, paper_secs = await split_paper(paper_md, out_dir, conc)
        if not questions:
            log.error(f"[{label}] ❌ 切分失败")
            continue
        
        log.info(f"[{label}] Phase 1 ✅: {len(questions)} 题 ({time.time()-t0:.0f}s)")
        
        # Save interim
        interim = {
            'label': label,
            'chapters': chapters,
            'sections': paper_secs,
            'questions': questions,
            'stats': {'questions': len(questions), 'paper_lines': len(open(paper_md).read().split('\\n'))}
        }
        with open(os.path.join(out_dir, 'final_questions.json'), 'w', encoding='utf-8') as f:
            json.dump(interim, f, ensure_ascii=False, indent=2)
        
        # Phase 2: Split answers
        t1 = time.time()
        answer_entries = await split_answers(resolved_ans, conc, len(questions))
        if not answer_entries:
            log.warning(f"[{label}] ⚠️ 无答案段落")
        
        log.info(f"[{label}] Phase 2 ✅: {len(answer_entries)} 段 ({time.time()-t1:.0f}s)")
        
        # Phase 3: Align
        aligned = align(questions, answer_entries)
        log.info(f"[{label}] Phase 3: 对齐 {aligned}/{len(questions)}")
        
        # Save final
        final_data = {
            'label': label,
            'paper_chapters': chapters,
            'paper_sections': paper_secs,
            'answer_entries': answer_entries,
            'questions': questions,
            'stats': {
                'total_questions': len(questions),
                'with_answer_text': sum(1 for q in questions if q.get('answer_text')),
                'with_answer_letter': sum(1 for q in questions if q.get('answer')),
                'answer_paragraphs': len(answer_entries),
                'aligned': aligned,
                'total_time_s': round(time.time() - t0, 1),
            }
        }
        with open(final, 'w', encoding='utf-8') as f:
            json.dump(final_data, f, ensure_ascii=False, indent=2)
        
        elapsed = time.time() - t0
        log.info(f"[{label}] ✅ 完成! {len(questions)}题/{aligned}对齐, 耗时{elapsed:.0f}s")
        
        results[label] = {
            'questions': len(questions),
            'with_answer': sum(1 for q in questions if q.get('answer_text')),
            'time_s': round(elapsed, 1),
        }
    
    # Summary
    log.info(f"\n{'='*60}")
    log.info(f"📊 全部完成! 总耗时 {time.time()-total_start:.0f}s")
    log.info(f"{'='*60}")
    for label, r in results.items():
        log.info(f"  {label:12s}: {r['questions']:3d} 题, {r['with_answer']:3d} 有答案, {r['time_s']:5.0f}s")
    log.info(f"{'='*60}")


if __name__ == '__main__':
    asyncio.run(main())
