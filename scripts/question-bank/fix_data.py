#!/usr/bin/env python3
"""
修复4科COS JSON + 重向量化:
1. 选项前缀去重 (A.A. -> A.)
2. JSON 转义修复 (LaTeX反斜杠)
3. 覆盖 COS 文件
4. 删除旧向量 + 重新 embedding + 索引
"""
import sys, os, json, re, asyncio, logging
sys.path.insert(0, '/home/lch/Projects/FeClaw')
from dotenv import load_dotenv
load_dotenv('/home/lch/Projects/FeClaw/.env')
from services.storage_service import StorageService
from services.vector_search_service import VectorSearchService

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
log = logging.getLogger('fix')

SUBJECTS = {
    'biology': {'dir': '生物必修1_VLM', 'file': 'final_aligned_questions.json', 'cn': '生物'},
    'chemistry': {'dir': 'chem_b1_parsed', 'file': 'final_questions_with_answers.json', 'cn': '化学'},
    'math': {'dir': '数学必修1', 'file': 'final.json', 'cn': '数学'},
    'physics': {'dir': '物理必修1', 'file': 'final.json', 'cn': '物理'},
}

PARSED_DIR = '/home/lch/data/mineru_math_phys/parsed'
BIO_PARSED = '/home/lch/data/test_papers_mineru/parsed/生物必修1_VLM'
CHEM_PARSED = '/home/lch/data/test_papers_mineru/chem_b1_parsed'

CN_MAP = {'一':'1','二':'2','三':'3','四':'4','五':'5','六':'6'}

def strip_option_prefix(text):
    """Strip A. B. C. D. prefix from option text if it's duplicated"""
    if not text:
        return text
    m = re.match(r'^([A-D])[．\.\s]\s*(.*)', text)
    if m:
        return m.group(2).strip()
    return text

def extract_ch(ch_name):
    clean = ch_name.replace(' ', '')
    for cn, d in CN_MAP.items():
        if cn in clean:
            return d.zfill(2)
    m = re.search(r'(\d+)', clean)
    return m.group(1).zfill(2) if m else '00'

async def fix_subject(subject_slug, cfg):
    ss = StorageService()
    vs = VectorSearchService()
    
    # Read source data
    if subject_slug == 'biology':
        path = os.path.join(BIO_PARSED, cfg['file'])
    elif subject_slug == 'chemistry':
        path = os.path.join(CHEM_PARSED, cfg['file'])
    else:
        path = os.path.join(PARSED_DIR, cfg['dir'], cfg['file'])
    
    if not os.path.exists(path):
        log.error(f"  Source not found: {path}")
        return 0, 0
    
    with open(path, encoding='utf-8') as f:
        data = json.load(f)
    qs = data['questions']
    
    # Physics answer fix
    if subject_slug == 'physics':
        ans_path = '/home/lch/data/mineru_math_phys/物理_试卷.md'
        if os.path.exists(ans_path):
            with open(ans_path) as f:
                text = f.read()
            idx = text.find('参考答案')
            if idx >= 0:
                ans_text = text[idx:]
                ch_pat = r'(第[一二三四五六\d]章质量评估|综合质量评估|模块综合检测)'
                matches = list(re.finditer(ch_pat, ans_text))
                ans_map = {}
                for i, m in enumerate(matches):
                    start = m.end()
                    end = matches[i+1].start() if i+1 < len(matches) else len(ans_text)
                    sec = ans_text[start:end].replace('\n', '').replace(' ', '')
                    pairs = re.findall(r'(\d+)[．\.]\s*([A-E]+)', sec)
                    amap = {int(n): l for n, l in pairs}
                    if amap:
                        ans_map[m.group(1)] = amap
                from collections import defaultdict
                by_ch = defaultdict(list)
                for i, q in enumerate(qs):
                    by_ch[q['chapter']].append((i, q))
                for ch_name, ch_qs in by_ch.items():
                    ans = next((m for k, m in ans_map.items() if ch_name in k or k in ch_name), None)
                    if not ans:
                        continue
                    for idx, q in ch_qs:
                        n = q['number']
                        if n in ans:
                            qs[idx]['answer'] = ans[n]
    
    # Delete old vectors from index
    index_name = f"idx-public-{subject_slug}-questions"
    keys_to_delete = []
    
    for q in qs:
        ch_num = extract_ch(q.get('chapter', ''))
        qnum = str(q.get('number', 0)).zfill(2)
        key = f"{subject_slug}_B1_ch{ch_num}_q{qnum}_jinban"
        keys_to_delete.append(key)
    
    try:
        if hasattr(vs, 'delete') and callable(vs.delete):
            await vs.delete(keys_to_delete, index_name)
            log.info(f"  删除了 {len(keys_to_delete)} 条旧向量")
    except Exception as e:
        # COS Vectors might not support delete; just log and continue
        log.warning(f"  删除旧向量失败（可能不支持）: {str(e)[:80]}")
    
    # Build fixed data
    cos_items = []
    vec_items = []
    fixed = 0
    
    for q in qs:
        text = q.get('text', '') or ''
        opts = q.get('options', [])
        
        # Fix: strip option prefixes
        fixed_opts = [strip_option_prefix(o) for o in (opts or [])]
        
        embed_text = text
        if fixed_opts:
            embed_text += '\n' + '\n'.join(f"{chr(65+i)}. {o}" for i, o in enumerate(fixed_opts))
        
        ch_num = extract_ch(q.get('chapter', ''))
        qnum = str(q.get('number', 0)).zfill(2)
        key = f"{subject_slug}_B1_ch{ch_num}_q{qnum}_jinban"
        fname = f"B1_ch{ch_num}_q{qnum}_jinban.json"
        cos_path = f"feclaw/public/kb/{subject_slug}/questions/{fname}"
        
        # COS data (use json.dumps with ensure_ascii=False for LaTeX safety)
        cos_data = {
            'text': embed_text,
            'subject': cfg['cn'],
            'book': 'B1',
            'chapter': q.get('chapter', ''),
            'question_type': q.get('section_type', ''),
            'options': fixed_opts,
            'answer': q.get('answer', None),
            'images': q.get('images', []),
            'has_table': q.get('has_table', False),
            'ref_id': key,
            'source': 'jinban',
        }
        
        # Use json.dumps with strict escaping
        cos_json = json.dumps(cos_data, ensure_ascii=False, default=str)
        cos_items.append((cos_json, cos_path))
        
        vec_items.append({
            'key': key,
            'text': embed_text,
            'metadata': {
                'text': text[:200],
                'ref_id': key,
                'subject': cfg['cn'],
                'book': 'B1',
                'chapter': q.get('chapter', ''),
                'question_type': q.get('section_type', ''),
                'has_answer': str(bool(q.get('answer'))).lower(),
                'source': 'jinban',
            }
        })
        
        # Check if anything changed
        old_opts = opts or []
        if old_opts != fixed_opts:
            fixed += 1
    
    # Upload COS files (overwrite)
    up_ok = 0
    for cos_json, cos_path in cos_items:
        try:
            ss.upload_file(cos_json.encode('utf-8'), cos_path)
            up_ok += 1
        except Exception as e:
            log.error(f"  上传失败 {cos_path}: {str(e)[:80]}")
    log.info(f"  COS 覆写: {up_ok}/{len(cos_items)}")
    
    # Vector index
    BATCH = 50
    for i in range(0, len(vec_items), BATCH):
        chunk = vec_items[i:i+BATCH]
        try:
            await vs.index_batch(chunk, index_name)
            log.info(f"  索引: {min(i+BATCH, len(vec_items))}/{len(vec_items)}")
        except Exception as e:
            log.error(f"  索引失败: {str(e)[:150]}")
    
    return len(vec_items), fixed

async def main():
    log.info("=" * 60)
    log.info("修复 4 科 COS JSON + 重向量索引")
    log.info("=" * 60)
    
    total_fixed = 0
    for slug, cfg in SUBJECTS.items():
        log.info(f"\n--- {cfg['cn']} ({slug}) ---")
        count, fixed = await fix_subject(slug, cfg)
        total_fixed += fixed
        log.info(f"  => {count} 题索引完成, {fixed} 条选项修复")
    
    log.info(f"\n{'='*60}")
    log.info(f"全部完成! 共修复 {total_fixed} 条选项前缀")
    log.info(f"{'='*60}")

asyncio.run(main())
