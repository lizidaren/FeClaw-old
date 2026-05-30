#!/usr/bin/env python3
"""
答案提取脚本：对已拆分的题目，调用 DeepSeek V4 Flash（无深度思考）提取答案

用法:
  python3 extract_answers.py
  python3 extract_answers.py --input /path/to/questions.json
"""
import asyncio, json, os, sys, time, logging, re
from datetime import datetime
from pathlib import Path

sys.path.insert(0, '/home/lch/Projects/FeClaw')
from dotenv import load_dotenv
load_dotenv('/home/lch/Projects/FeClaw/.env')
import httpx

# ── 配置 ──
DS_KEY = os.environ.get('DEEPSEEK_API_KEY', '')
DS_API = 'https://api.deepseek.com/chat/completions'
MODEL = 'deepseek-v4-flash'
MAX_CONCURRENT = 32
RETRY_LIMIT = 3
API_TIMEOUT = 120

INPUT_PATH = '/home/lch/data/test_papers_mineru/chem_b1_parsed/final_questions.json'
ANSWER_MD = '/home/lch/data/test_papers_mineru/\u5316\u5b66_\u5fc5\u4fee_\u7b2c\u4e00\u518c_\u5316\u5b66_\u5fc5\u4fee_\u7b2c\u4e00\u518c_\u8bd5\u5377.zip_\u8bd5\u5377\u7b54\u6848/full.md'

# Load answer file by chapter
with open(ANSWER_MD, encoding='utf-8') as _f:
    _ans_paras = _f.read().split('\n## ')
ANSWER_CONTEXT = {}
for _p in _ans_paras:
    _lines = _p.split('\n')
    _ch = _lines[0].strip().lstrip('# ')
    # Group into answer paragraphs (each starts with '\u89e3\u6790' or '\u7b54\u6848')
    _groups = []
    _cur = []
    for _l in _lines[1:]:
        _s = _l.strip()
        if _s and (_s.startswith('\u89e3\u6790') or _s.startswith('\u7b54\u6848')) and _cur:
            _groups.append('\n'.join(_cur))
            _cur = [_s]
        elif _s:
            _cur.append(_s)
    if _cur:
        _groups.append('\n'.join(_cur))
    if _ch:
        ANSWER_CONTEXT[_ch] = _groups
OUTPUT_DIR = '/home/lch/data/test_papers_mineru/chem_b1_parsed'
LOG_PATH = os.path.join(OUTPUT_DIR, 'extract_answers.log')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[logging.FileHandler(LOG_PATH, encoding='utf-8'), logging.StreamHandler()]
)
log = logging.getLogger('answer_extract')

RAW_DIR = os.path.join(OUTPUT_DIR, 'raw_answers')
os.makedirs(RAW_DIR, exist_ok=True)
LLM_COUNTER = 0

# ── Prompts ──

MCQ_PROMPT = '''你是一个答题专家。请根据题目内容判断正确答案。

题目: {text}

选项:
{options}

请只输出正确选项的字母（A、B、C、D 等），不要输出其他内容。如果你不确定，输出你最确定的答案。'''

OPEN_PROMPT = '''你是一个答题专家。请根据题目内容给出答案。

题目: {text}

请提取或推断这道题的正确答案。如果题目中有填空（如"____" 或 "______"），答案就是应填入空白的内容。如果题目是简答题/问答题，答案是一段简短的文字描述。

请只输出答案本身，不要输出多余内容。如果题目包含多个小问，用分号分隔各问答案。'''


async def extract_answer(sem, question, q_idx):
    """为单道题提取答案"""
    global LLM_COUNTER
    
    if question.get('answer'):
        log.debug(f"  [skip] Q{q_idx+1}: 已有答案")
        return question
    
    is_mcq = '选择' in question.get('section_type', '')
    
    if is_mcq and question.get('options'):
        text = question['text'][:200]
        options_str = '\n'.join(question['options'])
        prompt = MCQ_PROMPT.format(text=text, options=options_str)
        sys_msg = '你是一个答题专家。只输出选项字母(A/B/C/D)。'
    else:
        text = question['text'][:500]
        prompt = OPEN_PROMPT.format(text=text)
        sys_msg = '你是一个答题专家。只输出答案内容，不要多余文字。'
    
    async with sem:
        for attempt in range(1, RETRY_LIMIT + 1):
            try:
                body = {
                    'model': MODEL,
                    'messages': [
                        {'role': 'system', 'content': sys_msg},
                        {'role': 'user', 'content': prompt}
                    ],
                    'max_tokens': 256,
                    'temperature': 0.1,
                    # No thinking for faster/cheaper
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
                
                # Save raw response
                LLM_COUNTER += 1
                safe = re.sub(r'[^\w\u4e00-\u9fff]', '_', question.get('chapter', '')[:10])
                fname = f'{LLM_COUNTER:04d}_Q{q_idx+1:03d}_{safe}.json'
                with open(os.path.join(RAW_DIR, fname), 'w', encoding='utf-8') as f:
                    json.dump({'prompt': prompt, 'response': content, 'elapsed': round(elapsed, 1)}, f, ensure_ascii=False, indent=2)
                
                # Parse answer
                if is_mcq:
                    # Extract letter from response
                    clean = content.upper().strip().rstrip('.。！?？ ')
                    # Keep only first A/B/C/D letter
                    for letter in ['A', 'B', 'C', 'D', 'E', 'F']:
                        if clean.startswith(letter):
                            question['answer'] = letter
                            log.info(f"  ✅ Q{q_idx+1:3d} {question['chapter'][:8]} : {question['text'][:30]}... → {letter} ({elapsed:.1f}s)")
                            break
                    else:
                        # Try to find any letter
                        found = re.search(r'[A-D]', clean)
                        if found:
                            question['answer'] = found.group(0)
                            log.info(f"  ⚠️ Q{q_idx+1:3d} {question['chapter'][:8]} : {question['text'][:30]}... → {found.group(0)} (regex fallback, {elapsed:.1f}s)")
                        else:
                            log.warning(f"  ❌ Q{q_idx+1:3d} {question['chapter'][:8]} : 无法提取答案字母: '{content}'")
                else:
                    question['answer'] = content[:300]
                    log.info(f"  ✅ Q{q_idx+1:3d} {question['chapter'][:8]} : {question['text'][:25]}... → {content[:40]} ({elapsed:.1f}s)")
                
                return question
                
            except Exception as e:
                log.warning(f"  🔄 Q{q_idx+1:3d} attempt {attempt}/{RETRY_LIMIT}: {e}")
                if attempt < RETRY_LIMIT:
                    await asyncio.sleep(3 * attempt)
                else:
                    log.error(f"  ❌ Q{q_idx+1:3d}: 全部重试失败")
                    question['answer_error'] = str(e)[:100]
    
    return question


async def main():
    log.info("=" * 60)
    log.info("📝 答案提取 Pipeline")
    log.info(f"输入: {INPUT_PATH}")
    log.info(f"线程: {MAX_CONCURRENT}")
    log.info(f"模型: {MODEL}")
    log.info("=" * 60)
    
    # 读取题目
    with open(INPUT_PATH) as f:
        data = json.load(f)
    
    questions = data['questions']
    need_extract = [i for i, q in enumerate(questions) if not q.get('answer')]
    total = len(questions)
    to_do = len(need_extract)
    
    log.info(f"总题目: {total}, 已有答案: {total - to_do}, 待提取: {to_do}")
    
    if to_do == 0:
        log.info("所有题目已有答案，无需提取")
        return
    
    # 并行提取
    sem = asyncio.Semaphore(MAX_CONCURRENT)
    tasks = [extract_answer(sem, questions[i], i) for i in need_extract]
    
    t0 = time.time()
    results = await asyncio.gather(*tasks)
    elapsed = time.time() - t0
    
    # 统计
    success = sum(1 for q in questions if q.get('answer'))
    failed = sum(1 for q in questions if not q.get('answer') and q.get('answer_error'))
    
    log.info("=" * 60)
    log.info(f"✅ 答案提取完成!")
    log.info(f"  新提取: {success - (total - to_do)} / {to_do}")
    log.info(f"  总计有答案: {success}/{total}")
    log.info(f"  总耗时: {elapsed:.1f}s")
    log.info(f"  QPS: {to_do / elapsed:.1f}")
    
    # 写回
    data['stats']['answers_matched'] = success
    data['stats']['answer_extraction_time'] = round(elapsed, 1)
    
    out_path = os.path.join(OUTPUT_DIR, 'final_questions_with_answers.json')
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    log.info(f"  输出: {out_path}")
    
    # 预览
    log.info(f"\n前5题答案:")
    for q in questions[:5]:
        log.info(f"  Q{q['number']}: {q.get('answer', '?')} | {q['text'][:45]}")
    
    log.info("=" * 60)


if __name__ == '__main__':
    asyncio.run(main())
