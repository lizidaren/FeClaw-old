#!/usr/bin/env python3
"""
数学必修一（PyMuPDF直读） + 物理必修一（VLM）
全量批次：MinerU切题 → 答案提取 → 本地缓存
"""
import asyncio, json, os, sys, time, logging, re, zipfile, tempfile, shutil, fitz
sys.path.insert(0, '/home/lch/Projects/FeClaw')
from dotenv import load_dotenv
load_dotenv('/home/lch/Projects/FeClaw/.env')
import httpx

DS_KEY = os.environ.get('DEEPSEEK_API_KEY', '')
DS_API = 'https://api.deepseek.com/chat/completions'
MODEL = 'deepseek-v4-flash'
CONCURRENCY = 64
RETRY = 3
TIMEOUT = 300
OUT_BASE = '/home/lch/data/mineru_math_phys/parsed'

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
log = logging.getLogger('batch')

LLM_COUNTER = 0

async def call_ds(messages, tag='api', thinking=True):
    global LLM_COUNTER
    for attempt in range(1, RETRY + 2):
        try:
            body = {'model': MODEL, 'messages': messages, 'max_tokens': 32768, 'temperature': 0.2}
            if thinking: body['thinking'] = {'type': 'enabled'}
            async with httpx.AsyncClient(timeout=TIMEOUT) as cli:
                t0 = time.time()
                r = await cli.post(DS_API, json=body, headers={'Authorization': f'Bearer {DS_KEY}', 'Content-Type': 'application/json'})
                elapsed = time.time() - t0
            result = r.json()
            if 'error' in result: raise Exception(f"API error: {result['error']}")
            content = result['choices'][0]['message']['content']
            LLM_COUNTER += 1
            if thinking and (not content or not content.strip()):
                log.warning(f"  [{tag}] 思考空,降级无思考 (att{attempt})")
                thinking = False
                continue
            log.info(f"  [{tag}] {'思考' if thinking else '直答'} {elapsed:.0f}s {len(content)}字")
            return content, elapsed
        except Exception as e:
            log.warning(f"  [{tag}] att{attempt}: {e}")
            if attempt < RETRY: await asyncio.sleep(3 * attempt)
            elif thinking:
                log.warning(f"  [{tag}] 异常降级无思考")
                thinking = False
    return '', 0

def extract_json(text):
    for marker in ['```json', '```']:
        s = text.find(marker)
        if s >= 0:
            s = text.find('\n', s) + 1
            e = text.rfind('```')
            if e > s: text = text[s:e].strip()
            break
    s = text.find('{')
    e = text.rfind('}') + 1
    if e > s: text = text[s:e]
    san = []; i = 0
    while i < len(text):
        ch = text[i]
        if ch == '\\' and i+1 < len(text):
            nxt = text[i+1]
            if nxt in '\\"': san += [ch, nxt]; i += 2
            elif nxt == 'u' and i+5 < len(text):
                try: int(text[i+2:i+6], 16); san.append(text[i:i+6]); i += 6
                except: san.append('\\\\' + nxt); i += 2
            else: san.append('\\\\' + nxt); i += 2
        else: san.append(ch); i += 1
    try:
        data = json.loads(''.join(san))
        for k in ('chapters', 'sections', 'questions', 'answers'):
            if k in data: return data[k]
        if isinstance(data, list): return data
        return [data]
    except: return []

L1_PROMPT = '''你是一个试卷结构分析专家。对试卷文本按「章质量评估」拆分。
可识别: 第一章质量评估 / 第1章质量评估 / 期末质量评估 / 模块综合检测
输出: {"chapters": [{"title":"...","line_start":N,"line_end":N}]}
行号格式 L00001:'''

L2_PROMPT = '''你是一个题目类型分析专家。对某章质量评估按大题拆分。
可识别: 一、选择题 / 二、非选择题 / 三、填空题 / 四、解答题
输出: {"sections": [{"type":"...","line_start":N,"line_end":N,"question_count":N}]}'''

L3_PROMPT = '''你是一个题目拆分专家。将大题板块精确拆为单题。
每道题含题干+选项。子题(1)(2)属上一题。
输出: {"questions": [{"number":N,"text":"...","options":[],"answer":null,"has_table":bool,"images":[]}]}'''

async def process_one(label, paper_text, ans_text, out_dir):
    log.info(f"\n{'='*60}")
    log.info(f"🚀 {label}")
    log.info(f"{'='*60}")
    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(f'{out_dir}/raw_responses', exist_ok=True)
    
    lines = paper_text.split('\n')
    log.info(f"试卷: {len(lines)}行")
    
    # L1
    numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(lines))
    content, _ = await call_ds([{'role': 'system', 'content': L1_PROMPT}, {'role': 'user', 'content': numbered}], f'{label}_L1')
    chapters = extract_json(content)
    log.info(f"  {len(chapters)}章")
    
    # L2 (concurrent)
    sem2 = asyncio.Semaphore(CONCURRENCY)
    async def l2_one(ch):
        s, e = ch['line_start'], ch['line_end']
        numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(lines[s-1:e]))
        async with sem2:
            c, _ = await call_ds([{'role': 'system', 'content': L2_PROMPT}, {'role': 'user', 'content': f"## {ch['title']}\n\n{numbered}"}], f'{label}_L2_{ch["title"][:8]}')
            secs = extract_json(c)
            for sec in secs:
                if 'line_start' in sec: sec['line_start'] += s-1
                if 'line_end' in sec: sec['line_end'] += s-1
            return {'chapter': ch['title'], 'sections': secs}
    
    l2_results = await asyncio.gather(*[l2_one(ch) for ch in chapters])
    all_secs = []
    for r in l2_results:
        for sec in r.get('sections', []):
            all_secs.append({**sec, 'chapter': r['chapter']})
    log.info(f"  {len(all_secs)}大题")
    
    # L3 (concurrent)
    sem3 = asyncio.Semaphore(CONCURRENCY)
    async def l3_one(sec):
        s, e = sec['line_start'], sec['line_end']
        numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(lines[s-1:e], start=s))
        async with sem3:
            c, elapsed = await call_ds([{'role': 'system', 'content': L3_PROMPT}, {'role': 'user', 'content': f"## {sec['chapter']} — {sec.get('type','')}\n\n{numbered}"}], f'{label}_L3_{sec["chapter"][:6]}_{sec.get("type","")[:4]}')
            qs = extract_json(c)
            log.info(f"    {sec['chapter'][:10]}/{sec.get('type','')[:7]}: {len(qs)}题 ({elapsed:.0f}s)")
            return {'chapter': sec['chapter'], 'section_type': sec.get('type',''), 'questions': qs}
    
    l3_results = await asyncio.gather(*[l3_one(sec) for sec in all_secs])
    questions = []
    for r in l3_results:
        for q in r.get('questions', []):
            questions.append({**q, 'chapter': r['chapter'], 'section_type': r['section_type']})
    log.info(f"  ✅ {len(questions)}题")
    
    # 答案提取（from ans_text）
    log.info("\n答案提取...")
    ans_map = {}
    ch_pat = r'(第[一二三四五六\d]章质量评估|综合质量评估|期末质量评估)'
    matches = list(re.finditer(ch_pat, ans_text))
    for idx, m in enumerate(matches):
        start = m.end()
        end = matches[idx+1].start() if idx+1 < len(matches) else len(ans_text)
        sec = ans_text[start:end]
        # Normalize full-width numbers
        t = str.maketrans('１２３４５６７８９０', '1234567890')
        pairs = re.findall(r'(\d+)[．\.]\s*([A-E]+)', sec)
        amap = {}
        for n_str, letter in pairs:
            n = int(n_str.translate(t))
            amap[n] = letter
        if amap:
            ans_map[m.group(1)] = amap
    
    from collections import defaultdict
    by_ch = defaultdict(list)
    for i, q in enumerate(questions):
        by_ch[q['chapter']].append((i, q))
    
    matched = 0
    for ch_name, qs in by_ch.items():
        ans = next((m for k, m in ans_map.items() if ch_name in k or k in ch_name), None)
        if not ans: continue
        choices_count = sum(1 for _, q in qs if '选择' in q.get('section_type',''))
        for idx, q in qs:
            n = q['number']
            an = n if '选择' in q.get('section_type','') else choices_count + n
            if an in ans:
                questions[idx]['answer'] = ans[an]
                matched += 1
    log.info(f"  答案: {matched}/{len(questions)}")
    
    # 保存
    final = {'label': label, 'questions': questions, 'stats': {'total': len(questions), 'with_answer': matched}}
    with open(f'{out_dir}/final.json', 'w', encoding='utf-8') as f:
        json.dump(final, f, ensure_ascii=False, indent=2)
    
    log.info(f"✅ {label}: {len(questions)}题, {matched}有答案\n")
    for q in questions[:3]:
        log.info(f"  Q{q.get('number','?')}: ans={str(q.get('answer','?')):4s} | {q.get('text','')[:40]}")

async def main():
    t0 = time.time()
    
    # ─── 数学（PyMuPDF直读） ───
    math_zip = '/home/lch/data/数学/必修 第一册/数学_必修 第一册_试卷.zip'
    tmp = tempfile.mkdtemp()
    try:
        with zipfile.ZipFile(math_zip) as z:
            pdfs = [n for n in z.namelist() if n.endswith('.pdf')]
            paper_pdf = min(pdfs, key=len)
            ans_pdf = max(pdfs, key=len)
            z.extract(paper_pdf, tmp)
            z.extract(ans_pdf, tmp)
        
        doc = fitz.open(f'{tmp}/{paper_pdf}')
        math_paper = ''.join(doc[i].get_text() for i in range(doc.page_count))
        doc.close()
        doc = fitz.open(f'{tmp}/{ans_pdf}')
        math_ans = ''.join(doc[i].get_text() for i in range(doc.page_count))
        doc.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    
    await process_one('数学必修1', math_paper, math_ans, f'{OUT_BASE}/数学必修1')
    
    # ─── 物理（VLM） ───
    phys_md = '/home/lch/data/mineru_math_phys/物理_试卷.md'
    with open(phys_md, encoding='utf-8') as f:
        phys_paper = f.read()
    # Physics has combined PDF (answer embedded), use VLM answer text
    with open('/home/lch/data/mineru_math_phys/物理_试卷.md', encoding='utf-8') as f:
        phys_ans = f.read()  # Answers are at the end
    
    await process_one('物理必修1', phys_paper, phys_ans, f'{OUT_BASE}/物理必修1')
    
    total = time.time() - t0
    log.info(f"\n{'='*60}")
    log.info(f"🏁 全部完成! {total:.0f}s, API: {LLM_COUNTER}次")

if __name__ == '__main__':
    asyncio.run(main())
