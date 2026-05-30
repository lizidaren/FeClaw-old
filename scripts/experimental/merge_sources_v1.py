#!/usr/bin/env python3
"""
双源聚合验证器 — 对已切分题目，用 DeepSeek V4 Flash (深度思考)
取 MinerU 输出 + 原版 PDF 直读的"语义并集"。

输入: final_aligned_questions.json (MinerU 切分结果)
   +  原版试卷 PDF (PyMuPDF 直读)
输出: merged_questions.json (每个 question含 MinerU文本 / PDF文本 / 聚合后最终文本)
"""
import asyncio, json, os, sys, time, logging, re, zipfile, tempfile, shutil

sys.path.insert(0, '/home/lch/Projects/FeClaw')
from dotenv import load_dotenv
load_dotenv('/home/lch/Projects/FeClaw/.env')
import httpx
import fitz  # PyMuPDF

# ── 配置 ──
DS_KEY = os.environ.get('DEEPSEEK_API_KEY', 'sk-5dd402c6e74a4bedb1f866c23807de1e')
DS_API = 'https://api.deepseek.com/chat/completions'
MODEL = 'deepseek-v4-flash'

QUESTIONS_PATH = '/home/lch/data/test_papers_mineru/chem_b1_parsed/final_questions.json'
PDF_ZIP = '/home/lch/data/化学/必修 第一册/化学_必修 第一册_试卷.zip'
PDF_INTERNAL = '2025秋金版学案化学必修一试卷+试卷答案/试卷.pdf'
OUT_DIR = '/home/lch/data/test_papers_mineru/chem_b1_parsed'
os.makedirs(OUT_DIR, exist_ok=True)
RAW_DIR = os.path.join(OUT_DIR, 'raw_merge')
os.makedirs(RAW_DIR, exist_ok=True)
LOG = os.path.join(OUT_DIR, 'merge_v1.log')

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s',
                    handlers=[logging.FileHandler(LOG, encoding='utf-8'), logging.StreamHandler()])
log = logging.getLogger('merge')

MAX_WORKERS = 16  # 并发数
RETRY_LIMIT = 3
API_TIMEOUT = 300

LLM_COUNTER = 0

# ── 加载 PDF（双PDF：试卷+答案）─────────────────────

_pdf_q = None
_pdf_a = None

def get_pdf_texts():
    """从 ZIP 中提取试卷PDF和答案PDF的全文"""
    global _pdf_q, _pdf_a
    if _pdf_q is not None:
        return _pdf_q, _pdf_a
    
    tmp = tempfile.mkdtemp()
    try:
        # 试卷
        with zipfile.ZipFile(PDF_ZIP) as z:
            z.extract(PDF_INTERNAL, tmp)
        pdf_path = os.path.join(tmp, PDF_INTERNAL)
        doc = fitz.open(pdf_path)
        _pdf_q = ''.join(doc[i].get_text() for i in range(doc.page_count))
        doc.close()
        
        # 答案
        ans_internal = '2025秋金版学案化学必修一试卷+试卷答案/试卷答案.pdf'
        with zipfile.ZipFile(PDF_ZIP) as z:
            z.extract(ans_internal, tmp)
        ans_path = os.path.join(tmp, ans_internal)
        doc2 = fitz.open(ans_path)
        _pdf_a = ''.join(doc2[i].get_text() for i in range(doc2.page_count))
        doc2.close()
        
        log.info(f"[PDF] 试卷: {len(_pdf_q)} 字符, 答案: {len(_pdf_a)} 字符")
        return _pdf_q, _pdf_a
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def find_pdf_match(question_text, pdf_text, q_number):
    """在 PDF 文本中找匹配题目的范围 — 按题号定位更准确"""
    # 方案1：直接搜题号 "数字．" 或 "数字."
    patterns = [
        f'{q_number}．',
        f'{q_number}.',
        f'{q_number}\u2006．',  # 窄空格+。
    ]
    
    for p in patterns:
        idx = pdf_text.find(p)
        if idx >= 0:
            start = max(0, idx - 5)
            end = min(len(pdf_text), idx + 500)
            return pdf_text[start:end]
    
    # 方案2：搜前20字（去掉空格和LaTeX）
    # 先取MinerU题目的汉字+字母部分
    clean = re.sub(r'\$.*?\$|\\\\mathrm\s*\{[^}]*\}|\\\\[a-z]+|[_\{\}]', '', question_text)
    clean = clean.strip()[:25]
    if clean:
        idx = pdf_text.find(clean)
        if idx >= 0:
            start = max(0, idx - 5)
            end = min(len(pdf_text), idx + 500)
            return pdf_text[start:end]
    
    return ''


# ── LLM 调用 ─────────────────────────────────────────

async def call_ds(messages, tag='merge', save=True):
    global LLM_COUNTER
    for attempt in range(1, RETRY_LIMIT + 1):
        try:
            body = {
                'model': MODEL,
                'messages': messages,
                'max_tokens': 32768,
                'temperature': 0.2,
                'thinking': {'type': 'enabled'},
            }
            async with httpx.AsyncClient(timeout=API_TIMEOUT) as cli:
                t0 = time.time()
                r = await cli.post(DS_API, json=body,
                    headers={'Authorization': f'Bearer {DS_KEY}', 'Content-Type': 'application/json'})
                elapsed = time.time() - t0
            
            result = r.json()
            if 'error' in result:
                raise Exception(f"API error: {result['error']}")
            
            content = result['choices'][0]['message']['content']
            # 原始响应落盘
            if save:
                LLM_COUNTER += 1
                fname = f'{LLM_COUNTER:04d}_{tag}.json'
                with open(os.path.join(RAW_DIR, fname), 'w', encoding='utf-8') as f:
                    # 保存完整请求+响应，不含messages本身（太大）
                    save_obj = {
                        'tag': tag, 'attempt': attempt, 'elapsed_s': round(elapsed, 1),
                        'response_content': content,
                        'response_full': result
                    }
                    json.dump(save_obj, f, ensure_ascii=False, indent=2)
            
            log.debug(f"[{tag}] attempt={attempt} {elapsed:.1f}s")
            return content, elapsed
        
        except Exception as e:
            log.warning(f"[{tag}] attempt {attempt}: {e}")
            if attempt < RETRY_LIMIT:
                await asyncio.sleep(3 * attempt)
    
    return '', 0


# ── 聚合 Prompt ──────────────────────────────────────

MERGE_PROMPT = '''你是一个试卷内容聚合专家。下面是来自三个源的同一道题目，请合并为一份高质量版本。

## 源 A (MinerU 解析)
- 化学式/公式用 LaTeX($\\mathrm{...}$) 渲染，下标保留
- 图片用 `![](images/xxx.jpg)` 标记
- 文本连续无断裂
- 但选项字母和题号可能丢失

## 源 B (试卷 PDF 直读)
- 选项字母（A．/B．/C．/D．）和题号完整
- 文本真实但有物理换行断裂
- 无 LaTeX，化学式显示为数字文本（FeCl３）
- 无图片引用

## 源 C (答案 PDF 直读)
- 包含答案和解析
- 格式如 "1．A　解析:..." 或 "1. A　解析:..."
- 解析中可能有 "A 项正确" 等选项指引

## 任务
1. 合并题干——从源B获取完整题干，保留源A的LaTeX公式
2. 合并选项——源B的A．B．C．D．标记 + 源A的LaTeX公式内容
3. 保留源A的图片引用 `![](...)` 和表格标记
4. 源C有答案格式(1．A)则提取答案字母
5. 输出 JSON

```json
{
  "number": N,
  "question_text": "合并后题干",
  "options": ["A. ...", "B. ...", "C. ...", "D. ..."],
  "image_refs": ["images/xxx.jpg"],
  "has_table": false,
  "answer": "A"
}
```'''


# ── 逐题聚合 ─────────────────────────────────────────

async def merge_one(q_idx, question, pdf_q, pdf_a, sem):
    """对单道题进行三源聚合"""
    ch = question.get('chapter', '?')[:10]
    sec = question.get('section_type', '?')[:5]
    num = question.get('number', 0)
    q_text = question.get('text', '')
    
    # 在试卷PDF中找题目
    pdf_q_ctx = find_pdf_match(q_text, pdf_q, num)
    # 在答案PDF中找对应答案
    pdf_a_ctx = ''
    if pdf_a:
        # 搜 "数字．A　解析:" 模式
        for p in [f'{num}．', f'{num}.', f'{num}　', f'^{num}']:
            idx = pdf_a.find(p)
            if idx >= 0:
                pdf_a_ctx = pdf_a[max(0,idx-2):min(len(pdf_a),idx+300)]
                break
        if not pdf_a_ctx:
            # 搜 数字+字母 如 "1．A"
            import re as _re2
            m = _re2.search(rf'{_re2.escape(str(num))}[．\.][\s]*[A-E]', pdf_a)
            if m:
                pdf_a_ctx = pdf_a[max(0,m.start()-2):min(len(pdf_a),m.start()+350)]
    
    if not pdf_q_ctx:
        log.debug(f"  Q{num:2d}: 试卷PDF未匹配")
        return None
    
    # 构造请求 — 三个源
    mineru_text = q_text
    if question.get('options'):
        mineru_text += '\n' + '\n'.join(question['options'])
    if question.get('images'):
        mineru_text += '\n[图片: ' + ', '.join(question['images']) + ']'
    
    user_msg = f"""## 源 A (MinerU)
```
{mineru_text[:600]}
```

## 源 B (试卷 PDF)
```
{pdf_q_ctx[:600]}
```

## 源 C (答案 PDF)
```
{pdf_a_ctx[:600] if pdf_a_ctx else '(无对应答案文本)'}
```"""
    
    async with sem:
        content, elapsed = await call_ds([
            {'role': 'system', 'content': MERGE_PROMPT},
            {'role': 'user', 'content': user_msg}
        ], tag=f'merge_Q{num:03d}')
        
        if not content:
            log.warning(f"  ❌ Q{num:2d}: API 返回空")
            return None
        
        # 解析 JSON
        merged = None
        for marker in ['```json', '```']:
            s = content.find(marker)
            if s >= 0:
                s = content.find('\n', s) + 1
                e = content.rfind('```')
                if e > s:
                    try:
                        merged = json.loads(content[s:e].strip())
                    except:
                        pass
                    break
        if not merged:
            try:
                s = content.find('{')
                e = content.rfind('}') + 1
                if e > s:
                    merged = json.loads(content[s:e])
            except:
                pass
        
        if not merged:
            log.warning(f"  ❌ Q{num:2d}: 无法解析 JSON")
            return None
        
        log.info(f"  ✅ Q{num:2d}: 聚合完成 "
                 f"ans={merged.get('answer','?')} "
                 f"opts={len(merged.get('options',[]))} "
                 f"imgs={len(merged.get('image_refs',[]))} "
                 f"({elapsed:.1f}s)")
        
        return {
            'question_idx': q_idx,
            'question_number': num,
            'chapter': ch,
            'section_type': sec,
            'mineru_text': mineru_text[:300],
            'pdf_context': pdf_q_ctx[:300],
            'pdf_answer_context': pdf_a_ctx[:300] if pdf_a_ctx else '',
            'merged': merged,
            'elapsed_s': round(elapsed, 1),
        }


# ── 主流程 ───────────────────────────────────────────

async def main():
    t0 = time.time()
    log.info("=" * 60)
    log.info("双源聚合验证器 — MinerU + PDF 直读")
    log.info(f"问题文件: {QUESTIONS_PATH}")
    log.info(f"PDF源码: {PDF_ZIP}")
    log.info(f"并发数: {MAX_WORKERS}")
    log.info(f"模型: {MODEL}+deep thinking")
    log.info("=" * 60)
    
    # 1. 加载题目
    with open(QUESTIONS_PATH, encoding='utf-8') as f:
        data = json.load(f)
    questions = data['questions']
    log.info(f"题目数: {len(questions)}")
    
    # 2. 加载 PDF（双PDF）
    pdf_q, pdf_a = get_pdf_texts()
    
    # 3. 批量聚合
    sem = asyncio.Semaphore(MAX_WORKERS)
    tasks = [merge_one(i, q, pdf_q, pdf_a, sem) for i, q in enumerate(questions)]
    
    merge_t0 = time.time()
    results = await asyncio.gather(*tasks)
    merge_time = time.time() - merge_t0
    
    # 4. 收集结果
    succeeded = [r for r in results if r is not None]
    failed = len(results) - len(succeeded)
    
    # 5. 统计
    with_answer = sum(1 for r in succeeded if r['merged'].get('answer'))
    with_options = sum(1 for r in succeeded if len(r['merged'].get('options', [])) > 0)
    with_images = sum(1 for r in succeeded if len(r['merged'].get('image_refs', [])) > 0)
    
    log.info(f"\n{'='*60}")
    log.info(f"📊 聚合结果")
    log.info(f"  总题目: {len(questions)}")
    log.info(f"  PDF匹配成功: {len(succeeded)}")
    log.info(f"  PDF匹配失败: {failed}")
    log.info(f"  聚合后有答案字母: {with_answer}")
    log.info(f"  聚合后有选项: {with_options}")
    log.info(f"  保留图片引用: {with_images}")
    log.info(f"  聚合耗时: {merge_time:.1f}s")
    log.info(f"  平均: {merge_time/max(1,len(succeeded)):.2f}s/题")
    
    # 6. 写回最终结果
    merged_questions = []
    for i, q in enumerate(questions):
        q_copy = dict(q)
        # Find merge result for this question
        for r in results:
            if r and r['question_idx'] == i:
                m = r['merged']
                q_copy['merged_text'] = m.get('question_text', '')
                q_copy['merged_options'] = m.get('options', [])
                q_copy['merged_answer'] = m.get('answer', '')
                q_copy['merged_image_refs'] = m.get('image_refs', [])
                q_copy['has_table'] = m.get('has_table', False)
                q_copy['pdf_context'] = r['pdf_context']
                break
        merged_questions.append(q_copy)
    
    # Update stats
    data['questions'] = merged_questions
    data['stats'] = {
        'total': len(merged_questions),
        'pdf_matched': len(succeeded),
        'pdf_failed': failed,
        'with_merged_answer': with_answer,
        'with_merged_options': with_options,
        'with_images': with_images,
        'merge_time_s': round(merge_time, 1),
        'api_calls': LLM_COUNTER,
    }
    
    out_path = os.path.join(OUT_DIR, 'merged_questions.json')
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    log.info(f"  输出: {out_path}")
    
    # 7. 预览
    log.info(f"\n前5题聚合结果:")
    for r in succeeded[:5]:
        m = r['merged']
        log.info(f"  Q{m.get('number','?')}: ans={str(m.get('answer','?')):4s} "
                 f"text={m.get('question_text','')[:40]}...")
        if m.get('options'):
            for opt in m['options'][:2]:
                log.info(f"      {opt[:40]}...")
        if m.get('image_refs'):
            log.info(f"      imgs: {m['image_refs']}")
    
    elapsed = time.time() - t0
    log.info(f"总耗时: {elapsed:.1f}s")
    log.info(f"{'='*60}")


if __name__ == '__main__':
    asyncio.run(main())
