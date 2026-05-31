#!/usr/bin/env python3
"""Vector index for biology questions (missed from first run)"""
import sys, os, json, re, asyncio, logging
sys.path.insert(0, '/home/lch/Projects/FeClaw')
from dotenv import load_dotenv
load_dotenv()
from services.vector_search_service import VectorSearchService

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
log = logging.getLogger('bio_vec')

async def main():
    vs = VectorSearchService()
    index = 'idx-public-biology-questions'
    
    with open('/home/lch/data/test_papers_mineru/parsed/生物必修1_VLM/final_aligned_questions.json') as f:
        data = json.load(f)
    qs = data['questions']
    
    log.info(f"生物: {len(qs)}题, 向量索引 {index}")
    vs._ensure_index(index)
    
    BATCH = 50
    for i in range(0, len(qs), BATCH):
        chunk = qs[i:i+BATCH]
        items = []
        for q in chunk:
            ch_name = q.get('chapter') or ''
            m = re.search(r'(\d+)', ch_name)
            ch_num = m.group(1).zfill(2) if m else '00'
            qnum = str(q.get('number', 0)).zfill(2)
            
            embed = q.get('text', '')
            opts = q.get('options', [])
            if opts:
                embed += '\n' + '\n'.join(opts)
            key = f'biology_B1_ch{ch_num}_q{qnum}_jinban'
            
            items.append({
                'key': key,
                'text': embed,
                'metadata': {
                    'text': (q.get('text', '') or '')[:200],
                    'ref_id': f'biology_B1_ch{ch_num}_q{qnum}_jinban',
                    'subject': '生物',
                    'book': 'B1',
                    'chapter': ch_name,
                    'question_type': q.get('section_type', ''),
                    'has_answer': str(bool(q.get('answer'))).lower(),
                    'source': 'jinban',
                }
            })
        
        try:
            await vs.index_batch(items, index)
            log.info(f"  索引: {min(i+BATCH, len(qs))}/{len(qs)}")
        except Exception as e:
            log.error(f"  Batch {i}: {str(e)[:200]}")
    
    log.info("✅ 生物向量索引完成!")

asyncio.run(main())
