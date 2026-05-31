#!/usr/bin/env python3
"""
四科题库入库脚本：固定答案 → 传 COS JSON → 向量化索引
科目: 生物学(B1), 化学(B1), 数学(B1), 物理(B1)
依赖: FeClaw VectorSearchService, StorageService
"""
import sys, os, json, re, time, asyncio, logging, tempfile, shutil, zipfile, fitz
sys.path.insert(0, '/home/lch/Projects/FeClaw')
from dotenv import load_dotenv
load_dotenv('/home/lch/Projects/FeClaw/.env')
from config import settings
from services.storage_service import StorageService
from services.vector_search_service import VectorSearchService

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
log = logging.getLogger('ingest')

# ── Slug helpers ──
SUBJECT_SLUG = {
    '生物': 'biology', '化学': 'chemistry', '数学': 'math', '物理': 'physics',
}
BOOK_SLUG = {
    '必修1': 'B1', '必修 第一册': 'B1', '必修 第一册': 'B1',
    '必修 第一册': 'B1',
}
CHAPTER_SLUG = {
    '质量评估': 'ch',
}
SOURCE = 'jinban'

def make_slug(q):
    """生成文件路径: B1_ch01_q17_jinban.json"""
    ch_raw = q.get('chapter', '')
    # Extract chapter number
    m = re.search(r'(\d+)', ch_raw)
    ch_num = m.group(1).zfill(2) if m else '00'
    qnum = str(q.get('number', '0')).zfill(2)
    return f"B1_ch{ch_num}_q{qnum}_{SOURCE}"

def build_cos_path(subject_slug, slug):
    return f"feclaw/public/kb/{subject_slug}/questions/{slug}.json"

def build_ref_id(subject_slug, slug):
    return f"{subject_slug}_B1_{slug}"

# ── Fix physics answers ──
def fix_physics_answers(questions):
    """从 VLM 答案部分合并答案"""
    vlm_path = '/home/lch/data/mineru_math_phys/物理_试卷.md'
    with open(vlm_path, encoding='utf-8') as f:
        text = f.read()
    
    # Find answer section
    idx = text.find('参考答案')
    if idx < 0:
        log.warning("物理无参考答案部分")
        return 0
    
    ans_text = text[idx:]
    log.info(f"物理答案部分: {len(ans_text)}字")
    
    # Split by chapters
    ch_pat = r'(#\s*第[一二三四五六\d]\s*章质量评估|#\s*综合质量评估|#\s*模块综合检测)'
    matches = list(re.finditer(ch_pat, ans_text))
    
    ans_map = {}
    for i, m in enumerate(matches):
        ch_name = m.group(1).replace('#', '').strip()
        start = m.end()
        end = matches[i+1].start() if i+1 < len(matches) else len(ans_text)
        sec = ans_text[start:end].replace('\n', '').replace(' ', '')
        
        # Extract number+letter pairs: 1.A 2.B 3.C
        pairs = re.findall(r'(\d+)[．\.]\s*([A-E]+)', sec)
        amap = {}
        for n_str, letter in pairs:
            amap[int(n_str)] = letter
        if amap:
            ans_map[ch_name] = amap
            log.info(f"  {ch_name}: {len(amap)}答案")
    
    matched = 0
    from collections import defaultdict
    by_ch = defaultdict(list)
    for i, q in enumerate(questions):
        by_ch[q['chapter']].append((i, q))
    
    for ch_name, qs in by_ch.items():
        ans = next((m for k, m in ans_map.items() if ch_name in k or k in ch_name), None)
        if not ans:
            # Try with/without #
            for k, m in ans_map.items():
                if ch_name.replace('#','').strip() in k.replace('#','').strip():
                    ans = m
                    break
        if not ans:
            continue
        for idx, q in qs:
            n = q['number']
            if n in ans:
                questions[idx]['answer'] = ans[n]
                questions[idx]['answer_source'] = 'vlm_ans'
                matched += 1
    
    log.info(f"  补充答案: {matched}题")
    return matched

def load_subject(label, path, ans_fixer=None):
    with open(path, encoding='utf-8') as f:
        data = json.load(f)
    qs = data['questions']
    
    # Determine subject from label
    subject = None
    for s in ['生物', '化学', '数学', '物理']:
        if s in label:
            subject = s
            break
    
    log.info(f"\n{'='*50}")
    log.info(f"📦 {label}: {len(qs)}题")
    log.info(f"{'='*50}")
    
    # Fix physics answers
    if ans_fixer:
        ans_fixer(qs)
    
    # Stats
    choices = [q for q in qs if '选择' in q.get('section_type', '')]
    nonc = [q for q in qs if '选择' not in q.get('section_type', '')]
    with_ans = sum(1 for q in qs if q.get('answer'))
    
    log.info(f"  选择题: {len(choices)}, 非选择题: {len(nonc)}")
    log.info(f"  有答案: {with_ans}/{len(qs)} ({with_ans/len(qs)*100:.0f}%)")
    
    return qs, subject

async def upload_to_cos(qs, subject, ss):
    """上传每题的 JSON 到 COS feclaw/public/kb/{subject}/questions/"""
    subject_slug = SUBJECT_SLUG.get(subject, subject)
    uploaded = 0
    
    for q in qs:
        slug = make_slug(q)
        cos_path = build_cos_path(subject_slug, slug)
        ref_id = build_ref_id(subject_slug, slug)
        
        # Build question text for embedding
        q_text = q.get('text', '')
        opts = q.get('options', [])
        embed_text = q_text
        if opts:
            embed_text += '\n' + '\n'.join(opts)
        
        # Build metadata
        meta = {
            'text': q_text[:200],  # Summary for quick skim
            'ref_id': ref_id,
            'subject': subject,
            'book': 'B1',
            'chapter': q.get('chapter', ''),
            'question_type': q.get('section_type', ''),
            'has_answer': bool(q.get('answer')),
            'has_table': q.get('has_table', False),
            'source': SOURCE,
        }
        
        # Build COS JSON content
        cos_data = {
            'text': embed_text,
            'subject': subject,
            'book': 'B1',
            'chapter': q.get('chapter', ''),
            'question_type': q.get('section_type', ''),
            'options': opts,
            'answer': q.get('answer', None),
            'answer_source': q.get('answer_source', None),
            'images': q.get('images', []),
            'has_table': q.get('has_table', False),
            'ref_id': ref_id,
            'source': SOURCE,
        }
        
        ss.upload_file(json.dumps(cos_data, ensure_ascii=False).encode('utf-8'), cos_path)
        uploaded += 1
    
    log.info(f"  上传COS: {uploaded}条")
    return [(build_ref_id(subject_slug, make_slug(q)), q, subject_slug) for q in qs]

async def index_to_vector(items, subject_slug, vs):
    """批量向量化并写入索引"""
    index_name = f"idx-public-{subject_slug}-questions"
    log.info(f"\n  向量索引: {index_name}")
    
    # Build batch
    batch = []
    for ref_id, q, _ in items:
        q_text = q.get('text', '')
        opts = q.get('options', [])
        embed_text = q_text
        if opts:
            embed_text += '\n' + '\n'.join(opts)
        
        meta = {
            'text': q_text[:200],
            'ref_id': ref_id,
            'subject': q.get('subject') or next(s for s in SUBJECT_SLUG if s in str(q)),
            'book': 'B1',
            'chapter': q.get('chapter', ''),
            'question_type': q.get('section_type', ''),
            'has_answer': str(bool(q.get('answer'))).lower(),
            'source': SOURCE,
        }
        
        batch.append({
            'key': ref_id,
            'text': embed_text,
            'metadata': meta,
        })
    
    # Ensure index exists
    try:
        # Use VectorSearchService internal method to create index
        vs._ensure_index(index_name)
    except Exception as e:
        log.warning(f"  Index检查: {e}")
    
    # Batch index
    BATCH_SIZE = 50
    for i in range(0, len(batch), BATCH_SIZE):
        chunk = batch[i:i+BATCH_SIZE]
        await vs.index_batch(chunk, index_name)
        log.info(f"  索引: {i+len(chunk)}/{len(batch)}")
    
    log.info(f"  完成: {len(batch)}条")

async def main():
    t0 = time.time()
    log.info(f"\n{'='*60}")
    log.info(f"🏗️  题库入库管道")
    log.info(f"{'='*60}")
    
    # Init services
    ss = StorageService()
    vs = VectorSearchService()
    
    SUBJECTS = [
        ('生物必修1_VLM', '/home/lch/data/test_papers_mineru/parsed/生物必修1_VLM/final_aligned_questions.json', None),
        ('化学必修一', '/home/lch/data/test_papers_mineru/chem_b1_parsed/final_questions_with_answers.json', None),
        ('数学必修1', '/home/lch/data/mineru_math_phys/parsed/数学必修1/final.json', None),
        ('物理必修1', '/home/lch/data/mineru_math_phys/parsed/物理必修1/final.json', fix_physics_answers),
    ]
    
    all_items = []  # [(ref_id, q, subject_slug)]
    
    for label, path, fixer in SUBJECTS:
        qs, subject = load_subject(label, path, fixer)
        items = await upload_to_cos(qs, subject, ss)
        all_items.extend(items)
    
    # Index to vector
    log.info(f"\n{'='*60}")
    log.info(f"🧠 向量化索引")
    log.info(f"{'='*60}")
    
    from collections import defaultdict
    by_subject = defaultdict(list)
    for ref_id, q, slug in all_items:
        by_subject[slug].append((ref_id, q, slug))
    
    for slug, items in by_subject.items():
        log.info(f"\n--- {slug} ({len(items)}条) ---")
        await index_to_vector(items, slug, vs)
    
    total = time.time() - t0
    log.info(f"\n{'='*60}")
    log.info(f"✅ 全部完成! {total:.0f}s, 共{len(all_items)}题")
    log.info(f"{'='*60}")

if __name__ == '__main__':
    asyncio.run(main())
