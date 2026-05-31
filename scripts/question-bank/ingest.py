#!/usr/bin/env python3
"""
后处理：批量管道完成后，将新 final.json 入库到 COS + 向量索引
"""
import sys, os, json, re, asyncio, logging, time
sys.path.insert(0, '/home/lch/Projects/FeClaw')
from dotenv import load_dotenv
load_dotenv('/home/lch/Projects/FeClaw/.env')
from services.storage_service import StorageService
from services.vector_search_service import VectorSearchService

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
log = logging.getLogger('post_ingest')

CN_MAP = {'一':'1','二':'2','三':'3','四':'4','五':'5','六':'6'}
ALLOWED_EXTRA = {'综合质量评估','期末质量评估','模块综合检测'}

def strip_opt(text):
    if not text: return text
    m = re.match(r'^([A-D])[．\.\s]\s*(.*)', text)
    return m.group(2).strip() if m else text

def extract_ch(ch_name):
    clean = ch_name.replace(' ', '')
    for cn, d in CN_MAP.items():
        if cn in clean: return d.zfill(2)
    m = re.search(r'(\d+)', clean)
    return m.group(1).zfill(2) if m else '00'

# Parser dir + subject/type mapping
PAPERS_CONFIG = {
    '化学必修二': {'subject': 'chemistry', 'book': 'B2', 'cn': '化学'},
    '数学必修二': {'subject': 'math', 'book': 'B2', 'cn': '数学'},
    '数学选必一': {'subject': 'math', 'book': 'XB1', 'cn': '数学'},
    '数学选必三': {'subject': 'math', 'book': 'XB3', 'cn': '数学'},
    '物理必修二': {'subject': 'physics', 'book': 'B2', 'cn': '物理'},
    '物理必修三': {'subject': 'physics', 'book': 'B3', 'cn': '物理'},
    '生物必修2': {'subject': 'biology', 'book': 'B2', 'cn': '生物'},
    '生物选必2': {'subject': 'biology', 'book': 'XB2', 'cn': '生物'},
}

async def main():
    ss = StorageService()
    vs = VectorSearchService()
    total = 0
    
    parsed_dir = '/home/lch/data/test_papers_mineru/parsed'
    
    for paper_name, cfg in PAPERS_CONFIG.items():
        # Check for final.json
        paper_dir = os.path.join(parsed_dir, paper_name)
        final_path = os.path.join(paper_dir, 'final_aligned_questions.json')
        if not os.path.exists(final_path):
            log.info(f"  ⏳ {paper_name}: 尚未处理完毕（final.json 不存在）")
            continue
        
        with open(final_path, encoding='utf-8') as f:
            data = json.load(f)
        qs = data['questions']
        if not qs:
            log.info(f"  ⏳ {paper_name}: 0 题, 跳过")
            continue
        
        log.info(f"\n--- {paper_name} ({cfg['cn']}) -> {cfg['subject']}/{cfg['book']}: {len(qs)}题 ---")
        
        subject_slug = cfg['subject']
        book = cfg['book']
        cn = cfg['cn']
        
        # Build COS items + vector items
        cos_uploaded = 0
        vec_items = []
        
        for q in qs:
            text = q.get('text', '') or ''
            raw_opts = q.get('options', []) or []
            opts = [strip_opt(o) for o in raw_opts]
            
            # Build embed text
            embed_text = text
            if opts:
                embed_text += '\n' + '\n'.join(f"{chr(65+i)}. {o}" for i, o in enumerate(opts))
            
            ch_num = extract_ch(q.get('chapter', ''))
            qnum = str(q.get('number', 0)).zfill(2)
            key = f"{subject_slug}_{book}_ch{ch_num}_q{qnum}_jinban"
            fname = f"{book}_ch{ch_num}_q{qnum}_jinban.json"
            cos_path = f"feclaw/public/kb/{subject_slug}/questions/{fname}"
            
            # COS data
            cos_data = {
                'text': embed_text,
                'subject': cn,
                'book': book,
                'chapter': q.get('chapter', ''),
                'question_type': q.get('section_type', ''),
                'options': opts,
                'answer': q.get('answer', None),
                'images': q.get('images', []),
                'has_table': q.get('has_table', False),
                'ref_id': key,
                'source': 'jinban',
            }
            cos_json = json.dumps(cos_data, ensure_ascii=False, default=str)
            
            try:
                ss.upload_file(cos_json.encode('utf-8'), cos_path)
                cos_uploaded += 1
            except Exception as e:
                log.error(f"  上传失败 {fname}: {str(e)[:60]}")
            
            vec_items.append({
                'key': key,
                'text': embed_text,
                'metadata': {
                    'text': text[:200],
                    'ref_id': key,
                    'subject': cn,
                    'book': book,
                    'chapter': q.get('chapter', ''),
                    'question_type': q.get('section_type', ''),
                    'has_answer': str(bool(q.get('answer'))).lower(),
                    'source': 'jinban',
                }
            })
        
        # Vector indexing
        index_name = f"idx-public-{subject_slug}-questions"
        BATCH = 50
        
        # Delete old vectors for this book first
        keys_to_del = [v['key'] for v in vec_items]
        try:
            if keys_to_del:
                await vs.delete(keys_to_del, index_name)
                log.info(f"  删除 {len(keys_to_del)} 旧向量")
        except:
            pass
        
        for i in range(0, len(vec_items), BATCH):
            chunk = vec_items[i:i+BATCH]
            try:
                await vs.index_batch(chunk, index_name)
                log.info(f"  索引: {min(i+BATCH, len(vec_items))}/{len(vec_items)}")
            except Exception as e:
                log.error(f"  索引失败: {str(e)[:100]}")
        
        log.info(f"  ✅ {paper_name}: COS {cos_uploaded}, 向量 {len(vec_items)}")
        total += len(vec_items)
    
    log.info(f"\n{'='*60}")
    log.info(f"后处理完成! 共 {total} 题入库")
    log.info(f"{'='*60}")

asyncio.run(main())
