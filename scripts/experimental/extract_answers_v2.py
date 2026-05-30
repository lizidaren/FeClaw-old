#!/usr/bin/env python3
"""
答案提取 v2: 使用答案文件上下文 + DeepSeek V4 Flash (无深度思考)
为已拆分的87道化学试题提取正确答案。
"""
import asyncio, json, os, sys, time, logging, re
sys.path.insert(0, '/home/lch/Projects/FeClaw')
from dotenv import load_dotenv
load_dotenv('/home/lch/Projects/FeClaw/.env')
import httpx

DS_KEY = os.environ.get('DEEPSEEK_API_KEY', '')
DS_API = 'https://api.deepseek.com/chat/completions'
MODEL = 'deepseek-v4-flash'
MAX_CONCURRENT = 32
RETRY_LIMIT = 3
API_TIMEOUT = 60

INPUT = '/home/lch/data/test_papers_mineru/chem_b1_parsed/final_questions.json'
ANSWER_MD = '/home/lch/data/test_papers_mineru/化学_必修_第一册_化学_必修_第一册_试卷.zip_试卷答案/full.md'
OUT_DIR = '/home/lch/data/test_papers_mineru/chem_b1_parsed'
LOG = os.path.join(OUT_DIR, 'extract_v2.log')
RAW = os.path.join(OUT_DIR, 'raw_answers_v2')
os.makedirs(RAW, exist_ok=True)

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s',
                    handlers=[logging.FileHandler(LOG, encoding='utf-8'), logging.StreamHandler()])
log = logging.getLogger('ans_v2')

# ── Load answer file ─────────────────────────────────
with open(ANSWER_MD, encoding='utf-8') as f:
    ans_raw = f.read()

# Parse into dict: chapter_name -> list of answer paragraphs
ans_paras = ans_raw.split('\n## ')
ANSWER_CONTEXT = {}
for block in ans_paras:
    lines = block.split('\n')
    ch_name = lines[0].strip().lstrip('# ')
    if not ch_name:
        continue
    # Group into answer paragraphs (each "解析:" starts a new paragraph)
    groups = []
    cur = []
    for l in lines[1:]:
        s = l.strip()
        if not s:
            continue
        if (s.startswith('解析') or s.startswith('答案')) and cur:
            groups.append('\n'.join(cur))
            cur = [s]
        else:
            cur.append(s)
    if cur:
        groups.append('\n'.join(cur))
    ANSWER_CONTEXT[ch_name] = groups

log.info(f"答案加载: {len(ANSWER_CONTEXT)} 章, 共 {sum(len(v) for v in ANSWER_CONTEXT.values())} 个答案段落")

# ── Load questions ──────────────────────────────────
with open(INPUT, encoding='utf-8') as f:
    data = json.load(f)
questions = data['questions']

need = [(i, q) for i, q in enumerate(questions) if not q.get('answer') and not q.get('answer_error')]
log.info(f"总{len(questions)}题, 已有答案/错误: {len(questions)-len(need)}, 待提取: {len(need)}")

# ── Answer extraction ────────────────────────────────

def get_answer_context(question):
    ch = question.get('chapter', '')
    qn = question.get('number', 0)
    # Find matching chapter
    for ch_name, groups in ANSWER_CONTEXT.items():
        if ch in ch_name or ch_name in ch:
            if qn > 0 and qn <= len(groups):
                return groups[qn - 1][:1000]
            # Fallback: return whole section
            return '\n'.join(groups)[:2000]
    return ''

sem = asyncio.Semaphore(MAX_CONCURRENT)
counter = 0

async def extract_one(idx, q):
    global counter
    if q.get('answer'):
        return
    
    ctx = get_answer_context(q)
    is_mcq = '选择' in q.get('section_type', '')
    
    if is_mcq and q.get('options'):
        text = q['text'][:200]
        opts = '\n'.join(q['options'])
        prompt = f"""试卷答案解析:
{ctx}

题目:
{text}

选项:
{opts}

根据试卷答案解析，判断这道题的正确答案是哪个选项。只输出选项字母(A/B/C/D)。"""
        sys_msg = '你是一个答案提取专家。根据试卷答案解析找出正确选项，只输出字母。'
    else:
        text = q['text'][:500]
        prompt = f"""试卷答案解析:
{ctx}

题目:
{text}

根据试卷答案解析，提取这道题的正确答案。只输出答案本身，不要多余内容。"""
        sys_msg = '你是一个答案提取专家。根据试卷答案解析提取答案。'
    
    async with sem:
        for attempt in range(1, RETRY_LIMIT + 1):
            try:
                body = {
                    'model': MODEL,
                    'messages': [{'role': 'system', 'content': sys_msg},
                                 {'role': 'user', 'content': prompt}],
                    'max_tokens': 256, 'temperature': 0.1,
                }
                async with httpx.AsyncClient(timeout=API_TIMEOUT) as cli:
                    t0 = time.time()
                    r = await cli.post(DS_API, json=body,
                        headers={'Authorization': f'Bearer {DS_KEY}', 'Content-Type': 'application/json'})
                    elapsed = time.time() - t0
                result = r.json()
                if 'error' in result:
                    raise Exception(f"API error: {result['error']}")
                
                content = result['choices'][0]['message']['content'].strip()
                
                counter += 1
                safe = re.sub(r'[^\w\u4e00-\u9fff]', '_', q.get('chapter','')[:10])
                fname = f'{counter:04d}_Q{idx+1:03d}_{safe}.json'
                with open(os.path.join(RAW, fname), 'w', encoding='utf-8') as f:
                    json.dump({'idx': idx, 'prompt': prompt, 'response': content, 'elapsed': round(elapsed, 1)}, f, ensure_ascii=False, indent=2)
                
                # Parse answer
                if is_mcq:
                    clean = content.upper().strip().rstrip('.。!? ')
                    for letter in ['A','B','C','D','E','F']:
                        if clean.startswith(letter) or f' {letter} ' in clean or clean == letter:
                            q['answer'] = letter
                            log.info(f"  ✅ Q{idx+1:3d} {q['text'][:25]}... → {letter}")
                            return
                    # regex fallback
                    found = re.search(r'[A-D]', clean)
                    if found:
                        q['answer'] = found.group(0)
                        log.info(f"  ⚠️ Q{idx+1:3d} {q['text'][:25]}... → {found.group(0)} (regex)")
                        return
                    log.warning(f"  ❌ Q{idx+1:3d} 无法提取: '{content[:50]}'")
                    q['answer_error'] = f"no_letter: {content[:50]}"
                else:
                    q['answer'] = content[:300]
                    log.info(f"  ✅ Q{idx+1:3d} {q['text'][:25]}... → {content[:40]}")
                    return
                    
            except Exception as e:
                log.warning(f"  🔄 Q{idx+1:3d} attempt {attempt}: {e}")
                if attempt < RETRY_LIMIT:
                    await asyncio.sleep(3 * attempt)
        
        q['answer_error'] = f"all_failed"
        log.error(f"  ❌ Q{idx+1:3d}: 全部重试失败")


async def main():
    t0 = time.time()
    tasks = [extract_one(i, q) for i, q in need]
    await asyncio.gather(*tasks)
    elapsed = time.time() - t0
    
    success = sum(1 for q in questions if q.get('answer'))
    log.info(f"\n{'='*60}")
    log.info(f"✅ 完成! 耗时 {elapsed:.1f}s")
    log.info(f"  总计有答案: {success}/{len(questions)}")
    log.info(f"  新增: {success - (len(questions) - len(need))}")
    
    data['stats']['answers_matched'] = success
    data['stats']['answer_extract_v2_time'] = round(elapsed, 1)
    
    out = os.path.join(OUT_DIR, 'final_questions_with_answers.json')
    with open(out, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    log.info(f"  输出: {out}")
    
    # Preview
    log.info("\n前10题答案:")
    for q in questions[:10]:
        log.info(f"  Q{q['number']:2d}: {str(q.get('answer','?')):6s} | {q['text'][:40]}")
    log.info(f"{'='*60}")

if __name__ == '__main__':
    asyncio.run(main())
