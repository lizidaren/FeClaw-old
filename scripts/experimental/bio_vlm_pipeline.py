#!/usr/bin/env python3
"""
生产级全量管道 — 生物必修一
MinerU切题 → PDF答案提取 → 语义聚合 → 入库
64线程, deep thinking, 原始响应落盘, 自动降重重试
"""
import asyncio, json, os, sys, time, logging, re, zipfile, tempfile, shutil

sys.path.insert(0, '/home/lch/Projects/FeClaw')
from dotenv import load_dotenv
load_dotenv('/home/lch/Projects/FeClaw/.env')
import httpx, fitz

# ── 配置 ──
DS_KEY = os.environ.get('DEEPSEEK_API_KEY', 'sk-5dd402c6e74a4bedb1f866c23807de1e')
DS_API = 'https://api.deepseek.com/chat/completions'
MODEL = 'deepseek-v4-flash'
CONCURRENCY = 64
RETRY = 3
TIMEOUT = 300

PAPER_MD  = '/home/lch/data/test_papers_mineru/vlm_compare/生物_试卷.md'
ANSWER_MD = '/home/lch/data/test_papers_mineru/vlm_compare/生物_答案.md'
PDF_ZIP   = None
PDF_PAPER_INTERNAL = '╜≡░µ╤º░╕╔·╬∩╤º▒╪╨▐1╛φ╫╙╝░┤≡░╕/╛φ╫╙.pdf'
PDF_ANS_INTERNAL   = '╜≡░µ╤º░╕╔·╬∩╤º▒╪╨▐1╛φ╫╙╝░┤≡░╕/╛φ╫╙┤≡░╕.pdf'
LABEL = '生物必修1_VLM'

OUT_DIR = f'/home/lch/data/test_papers_mineru/parsed/{LABEL}'
os.makedirs(OUT_DIR, exist_ok=True)
RAW_DIR = os.path.join(OUT_DIR, 'raw_responses')
os.makedirs(RAW_DIR, exist_ok=True)
LOG = os.path.join(OUT_DIR, 'pipeline.log')

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s',
                    handlers=[logging.FileHandler(LOG, encoding='utf-8'), logging.StreamHandler()])
log = logging.getLogger(LABEL)

LLM_COUNTER = 0

# ── LLM 调用（增强重试：空内容自动降级）─────────────

async def call_ds(messages, tag='api', thinking=True):
    global LLM_COUNTER
    for attempt in range(1, RETRY + 2):
        try:
            body = {'model': MODEL, 'messages': messages, 'max_tokens': 32768, 'temperature': 0.2}
            if thinking:
                body['thinking'] = {'type': 'enabled'}
            async with httpx.AsyncClient(timeout=TIMEOUT) as cli:
                t0 = time.time()
                r = await cli.post(DS_API, json=body,
                    headers={'Authorization': f'Bearer {DS_KEY}', 'Content-Type': 'application/json'})
                elapsed = time.time() - t0
            result = r.json()
            if 'error' in result:
                raise Exception(f"API error: {result['error']}")

            content = result['choices'][0]['message']['content']

            # 原始响应落盘
            LLM_COUNTER += 1
            with open(os.path.join(RAW_DIR, f'{LLM_COUNTER:04d}_{tag}.json'), 'w', encoding='utf-8') as f:
                json.dump({'tag': tag, 'attempt': attempt, 'elapsed_s': round(elapsed, 1),
                           'thinking': thinking, 'content_len': len(content)}, f, ensure_ascii=False, indent=2)

            # 增强：thinking返回空 → 降级无思考重试
            if thinking and (not content or not content.strip()):
                log.warning(f"  [{tag}] 思考返回空, 降级无思考重试 (attempt {attempt})")
                thinking = False
                continue

            log.info(f"  [{tag}] {'思考' if thinking else '直答'} {elapsed:.0f}s, {len(content)}字")
            return content, elapsed

        except Exception as e:
            log.warning(f"  [{tag}] attempt {attempt}: {e}")
            if attempt < RETRY:
                await asyncio.sleep(3 * attempt)
            elif thinking:
                log.warning(f"  [{tag}] 异常后降级无思考")
                thinking = False
    return '', 0


def extract_json(text):
    """从LLM响应提取JSON（处理LaTeX反斜杠）"""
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
    # 转义LaTeX反斜杠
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
                except:
                    san.append('\\\\' + nxt); i += 2
            else:
                san.append('\\\\' + nxt); i += 2
        else:
            san.append(ch); i += 1
    text = ''.join(san)
    try:
        data = json.loads(text)
        for key in ('chapters', 'sections', 'questions', 'answers'):
            if key in data:
                return data[key]
        if isinstance(data, list): return data
        return [data]
    except:
        return []


# ── ④ Prompt集 ─────────────────────────────────────

L1_PROMPT = '''你是一个试卷结构分析专家。对试卷Markdown按「章质量评估」拆分。
可识别: 第X章质量评估 / 期末质量评估 / 模块综合检测
输出: {"chapters": [{"title":"...","line_start":N,"line_end":N}]}
行号格式 L00001:'''

L2_PROMPT = '''你是一个题目类型分析专家。对某章质量评估按大题拆分。
可识别: 一、选择题 / 二、非选择题 / 填空题 / 解答题
输出: {"sections": [{"type":"...","line_start":N,"line_end":N,"question_count":N}]}'''

L3_PROMPT = '''你是一个题目拆分专家。将大题板块精确拆为单题。
每道题含题干+选项（选择题）、图片引用。按题号(1．/2．)判断边界。子题(1)(2)属上一题。
输出: {"questions": [{"number":N,"text":"...","options":[...],"answer":null,"has_table":bool,"images":[]}]}'''

MERGE_PROMPT = '''你是一个试卷内容聚合专家。下面是三个源的同一道题，合并为高质量版本。

源A(MinerU): LaTeX公式($\\mathrm{...}$), 图片(![](...)), 连续文本
源B(试卷PDF): A．B．C．D．标记完整, 题号完整, 无LaTeX
源C(答案PDF): 含"1．B"格式的答案字母

任务:
1. 合并题干-保留源A的LaTeX, 源B的标号
2. 选项: 源B的A．B．C．D．+ 源A的LaTeX内容
3. 保留源A图片引用![](...)
4. 源C有"数字.字母"则提取答案
5. 输出JSON {"number":N,"question_text":"","options":["A.","B.","C.","D."],"image_refs":[],"has_table":false,"answer":"A"}'''


# ── Step 1: L1+L2+L3 切分题目 ──────────────────────

async def split_questions():
    log.info("="*50)
    log.info("Step 1: 题目切分 (L1+L2+L3)")
    log.info("="*50)

    with open(PAPER_MD, encoding='utf-8') as f:
        lines = f.read().split('\n')
    log.info(f"试卷: {len(lines)}行")

    # L1
    numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(lines))
    content, _ = await call_ds([
        {'role': 'system', 'content': L1_PROMPT},
        {'role': 'user', 'content': numbered}
    ], 'L1')
    chapters = extract_json(content)
    log.info(f"  {len(chapters)}章")

    # L2
    sem2 = asyncio.Semaphore(CONCURRENCY)
    async def l2_one(ch):
        s, e = ch['line_start'], ch['line_end']
        ch_lines = lines[s-1:e]
        numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(ch_lines))
        async with sem2:
            c, _ = await call_ds([
                {'role': 'system', 'content': L2_PROMPT},
                {'role': 'user', 'content': f"## {ch['title']}\n\n{numbered}"}
            ], f'L2_{ch["title"][:6]}')
            secs = extract_json(c)
            for sec in secs:
                if 'line_start' in sec: sec['line_start'] += s - 1
                if 'line_end' in sec: sec['line_end'] += s - 1
            return {'chapter': ch['title'], 'sections': secs}
    
    l2_results = await asyncio.gather(*[l2_one(ch) for ch in chapters])
    all_secs = []
    for r in l2_results:
        for sec in r.get('sections', []):
            all_secs.append({**sec, 'chapter': r['chapter']})
    log.info(f"  {len(all_secs)}大题")

    # L3
    sem3 = asyncio.Semaphore(CONCURRENCY)
    async def l3_one(sec):
        s, e = sec['line_start'], sec['line_end']
        sec_lines = lines[s-1:e]
        numbered = '\n'.join(f'L{i+1:05d}:{line}' for i, line in enumerate(sec_lines, start=s))
        async with sem3:
            c, elapsed = await call_ds([
                {'role': 'system', 'content': L3_PROMPT},
                {'role': 'user', 'content': f"## {sec['chapter']} — {sec.get('type','')}\n\n{numbered}"}
            ], f'L3_{sec.get("type","")[:4]}')
            qs = extract_json(c)
            log.info(f"    {sec['chapter'][:8]}/{sec.get('type','')[:5]}: {len(qs)}题 ({elapsed:.0f}s)")
            return {'chapter': sec['chapter'], 'section_type': sec.get('type',''), 'questions': qs}
    
    l3_results = await asyncio.gather(*[l3_one(sec) for sec in all_secs])
    all_qs = []
    for r in l3_results:
        for q in r.get('questions', []):
            all_qs.append({**q, 'chapter': r['chapter'], 'section_type': r['section_type']})
    log.info(f"  ✅ {len(all_qs)}题")
    
    return chapters, all_secs, all_qs


# ── Step 2: PDF答案字母提取 ─────────────────────────

def extract_answers():
    """从答案源提取 {章: {题号: 字母}} 映射
    优先 PDF 直读（有文字层），回退 MinerU 答案文件"""
    log.info("="*50)
    log.info("Step 2: 答案字母提取")
    log.info("="*50)
    
    # Try PDF first (skip if no PDF_ZIP)
    if PDF_ZIP:
        tmp = tempfile.mkdtemp()
        try:
            with zipfile.ZipFile(PDF_ZIP) as z:
                z.extract(PDF_ANS_INTERNAL, tmp)
            doc = fitz.open(os.path.join(tmp, PDF_ANS_INTERNAL))
            pdf_text = ''.join(doc[i].get_text() for i in range(doc.page_count))
            doc.close()
            
            if len(pdf_text.strip()) > 100:
                log.info(f"  PDF直读: {len(pdf_text)}字")
                return _parse_answer_text(pdf_text, 'pdf')
            
            log.info(f"  PDF直读: 0字(扫描件), 回退MinerU")
        except Exception as e:
            log.warning(f"  PDF读取失败: {e}, 回退MinerU")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    else:
        log.info(f"  PDF_ZIP=None, 直接回退MinerU")
    
    # Fallback: MinerU answer file
    with open(ANSWER_MD, encoding='utf-8') as f:
        mineru_text = f.read()
    log.info(f"  MinerU: {len(mineru_text)}字")
    return _parse_answer_text(mineru_text, 'mineru')


def _parse_answer_text(text, source):
    """从文本中解析 章→{题号: 字母} 映射"""
    ch_pat = r'(第\s*\d\s*章质量评估|综合质量评估|期末质量评估|模块综合检测)'
    matches = list(re.finditer(ch_pat, text))
    result = {}
    
    for idx, m in enumerate(matches):
        ch_name = m.group(1)
        start = m.end()
        end = matches[idx+1].start() if idx+1 < len(matches) else len(text)
        ch_text = text[start:end].replace('\n', '')
        
        # Try both . and ． as separators
        pairs = re.findall(r'(\d+)[．\.]([A-E])', ch_text)
        
        ans = {}
        for n_str, letter in pairs:
            n = int(n_str.translate(str.maketrans('１２３４５６７８９０','1234567890')))
            ans[n] = letter
        if ans:
            result[ch_name] = ans
            log.info(f"  {ch_name}: {len(ans)}答案 ({min(ans.keys())}-{max(ans.keys())})")
    
    return result


def align_answers(questions, answer_map):
    """对齐答案字母到题目"""
    from collections import defaultdict
    by_ch = defaultdict(list)
    for i, q in enumerate(questions):
        by_ch[q['chapter']].append((i, q))
    
    matched = 0
    for ch_name, qs in by_ch.items():
        ans = next((m for k, m in answer_map.items() if ch_name in k or k in ch_name), None)
        if not ans:
            continue
        choices_count = sum(1 for _, q in qs if '选择' in q.get('section_type',''))
        for idx, q in qs:
            n = q['number']
            ans_n = n if '选择' in q.get('section_type','') else choices_count + n
            if ans_n in ans:
                questions[idx]['answer'] = ans[ans_n]
                questions[idx]['answer_source'] = 'pdf'
                matched += 1
    log.info(f"  对齐: {matched}/{len(questions)}")
    return matched


# ── Step 3: 语义聚合 ────────────────────────────────

async def semantic_merge(questions, pdf_q_text, pdf_a_text):
    """逐题三源聚合"""
    log.info("="*50)
    log.info("Step 3: 语义聚合")
    log.info("="*50)
    
    def find_ctx(text, qnum):
        for p in [f'{qnum}．', f'{qnum}.', f'{qnum}　']:
            idx = text.find(p)
            if idx >= 0:
                return text[max(0,idx-5):min(len(text),idx+500)]
        return ''
    
    sem = asyncio.Semaphore(CONCURRENCY)
    merged = 0
    
    async def merge_one(idx, q):
        nonlocal merged
        if not q.get('text'):
            return
        pdf_ctx = find_ctx(pdf_q_text, q['number'])
        ans_ctx = find_ctx(pdf_a_text, q['number'])
        if not pdf_ctx:
            return
        
        mineru = q['text']
        if q.get('options'):
            mineru += '\n' + '\n'.join(q['options'])
        if q.get('images'):
            mineru += '\n[img:' + ','.join(q['images']) + ']'
        
        user = f"## 源A(MinerU)\n```\n{mineru[:600]}\n```\n\n## 源B(试卷PDF)\n```\n{pdf_ctx[:600]}\n```\n\n## 源C(答案PDF)\n```\n{ans_ctx[:300] if ans_ctx else '(无)'}\n```"
        
        async with sem:
            c, elapsed = await call_ds([
                {'role': 'system', 'content': MERGE_PROMPT},
                {'role': 'user', 'content': user}
            ], f'merge_Q{q["number"]:03d}')
            
            m = extract_json(c)
            if isinstance(m, dict):
                q['merged_text'] = m.get('question_text', '')
                q['merged_options'] = m.get('options', [])
                q['merged_images'] = m.get('image_refs', [])
                q['has_table'] = m.get('has_table', False)
                if m.get('answer') and not q.get('answer'):
                    q['answer'] = m['answer']
                merged += 1
                
                log.info(f"    Q{q['number']:2d}: ans={q.get('answer','?'):4s} opts={len(m.get('options',[]))} ({elapsed:.0f}s)")
    
    tasks = [merge_one(i, q) for i, q in enumerate(questions)]
    await asyncio.gather(*tasks)
    log.info(f"  聚合: {merged}/{len(questions)}")
    return merged


# ── 主流程 ──────────────────────────────────────────

async def main():
    t0 = time.time()
    log.info(f"\n{'='*60}")
    log.info(f"🚀 {LABEL} 全量管道 (64线程)")
    log.info(f"{'='*60}\n")
    
    # Step 1: 切题
    final = os.path.join(OUT_DIR, 'final_aligned_questions.json')
    if not os.path.exists(os.path.join(OUT_DIR, 'final_questions.json')):
        chapters, secs, questions = await split_questions()
        interim = {'label': LABEL, 'chapters': chapters, 'sections': secs,
                    'questions': questions, 'stats': {'questions': len(questions)}}
        with open(os.path.join(OUT_DIR, 'final_questions.json'), 'w', encoding='utf-8') as f:
            json.dump(interim, f, ensure_ascii=False, indent=2)
    else:
        with open(os.path.join(OUT_DIR, 'final_questions.json')) as f:
            interim = json.load(f)
        questions = interim['questions']
        log.info(f"Step 1 缓存: {len(questions)}题")
    
    # Step 2: 答案提取
    if not any(q.get('answer_source') == 'pdf' for q in questions):
        ans_map = extract_answers()
        align_answers(questions, ans_map)
        with open(os.path.join(OUT_DIR, 'final_questions.json'), 'w', encoding='utf-8') as f:
            json.dump(interim, f, ensure_ascii=False, indent=2)
        log.info(f"  answer: {sum(1 for q in questions if q.get('answer'))}/{len(questions)}")
    else:
        log.info(f"Step 2 缓存: 已有答案")
    
    # Step 3: 语义聚合
    if not any(q.get('merged_text') for q in questions) and PDF_ZIP:
        # 读PDF文本
        tmp = tempfile.mkdtemp()
        try:
            with zipfile.ZipFile(PDF_ZIP) as z:
                z.extract(PDF_PAPER_INTERNAL, tmp)
                z.extract(PDF_ANS_INTERNAL, tmp)
            doc1 = fitz.open(os.path.join(tmp, PDF_PAPER_INTERNAL))
            pdf_q = ''.join(doc1[i].get_text() for i in range(doc1.page_count))
            doc1.close()
            doc2 = fitz.open(os.path.join(tmp, PDF_ANS_INTERNAL))
            pdf_a = ''.join(doc2[i].get_text() for i in range(doc2.page_count))
            doc2.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        
        await semantic_merge(questions, pdf_q, pdf_a)
    else:
        log.info("Step 3 缓存: 已聚合")
    
    # 保存最终
    final_data = {
        'label': LABEL,
        'questions': questions,
        'stats': {
            'total': len(questions),
            'with_answer': sum(1 for q in questions if q.get('answer')),
            'with_merged': sum(1 for q in questions if q.get('merged_text')),
            'with_images': sum(1 for q in questions if q.get('merged_images') or q.get('images')),
            'total_time_s': round(time.time() - t0, 1),
            'api_calls': LLM_COUNTER,
        }
    }
    with open(final, 'w', encoding='utf-8') as f:
        json.dump(final_data, f, ensure_ascii=False, indent=2)
    
    total = time.time() - t0
    log.info(f"\n{'='*60}")
    log.info(f"✅ {LABEL} 完成! {total:.0f}s")
    log.info(f"  总题数: {final_data['stats']['total']}")
    log.info(f"  有答案: {final_data['stats']['with_answer']}")
    log.info(f"  已聚合: {final_data['stats']['with_merged']}")
    log.info(f"  API调用: {LLM_COUNTER}次")
    log.info(f"  输出: {final}")
    log.info(f"{'='*60}")
    
    for q in questions[:5]:
        log.info(f"  Q{q.get('number','?')}: ans={str(q.get('answer','?')):4s} merged={'✅' if q.get('merged_text') else '❌'} | {q.get('text','')[:40]}")

if __name__ == '__main__':
    asyncio.run(main())
