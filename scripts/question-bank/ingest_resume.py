#!/usr/bin/env python3
"""
补跑入库：化学/数学/物理剩余题目 COS 上传 + 全科向量化索引
跳过生物（已138题全部完成）
"""
import sys, os, json, re, asyncio, logging
sys.path.insert(0, '/home/lch/Projects/FeClaw')
from dotenv import load_dotenv
load_dotenv('/home/lch/Projects/FeClaw/.env')
from services.storage_service import StorageService
from services.vector_search_service import VectorSearchService

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
log = logging.getLogger('resume')

SUBJECT_SLUG = {'生物': 'biology', '化学': 'chemistry', '数学': 'math', '物理': 'physics'}
CN_MAP = {'一':'1','二':'2','三':'3','四':'4','五':'5','六':'6'}
SOURCE = 'jinban'

def extract_ch(ch_name):
    clean = ch_name.replace(' ', '')
    for cn, d in CN_MAP.items():
        if cn in clean:
            return d.zfill(2)
    m = re.search(r'(\d+)', clean)
    return m.group(1).zfill(2) if m else '00'

def make_slug(q):
    ch = extract_ch(q.get('chapter', ''))
    qn = str(q.get('number', 0)).zfill(2)
    return "B1_ch{}_q{}_{}".format(ch, qn, SOURCE)

def build_path(slug, subject_slug):
    return "feclaw/public/kb/{}/questions/{}.json".format(subject_slug, slug)

def build_ref_id(slug, subject_slug):
    return "{}_{}".format(subject_slug, slug)

async def main():
    t0 = time.time()
    ss = StorageService()
    vs = VectorSearchService()
    
    # Define subjects to process
    subjects_data = [
        ('化学', '/home/lch/data/test_papers_mineru/chem_b1_parsed/final_questions_with_answers.json'),
        ('数学', '/home/lch/data/mineru_math_phys/parsed/数学必修1/final.json'),
        ('物理', '/home/lch/data/mineru_math_phys/parsed/物理必修1/final.json'),
    ]
    
    all_items = []  # (ref_id, q, subject_slug) for vector indexing
    
    for subject, path in subjects_data:
        slug = SUBJECT_SLUG[subject]
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        qs = data['questions']
        
        # Fix physics answers
        if subject == '物理':
            with open('/home/lch/data/mineru_math_phys/物理_试卷.md') as f:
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
                    amap = {}
                    for n_str, letter in pairs:
                        amap[int(n_str)] = letter
                    if amap:
                        ans_map[m.group(1)] = amap
                from collections import defaultdict
                by_ch = defaultdict(list)
                for i, q in enumerate(qs):
                    by_ch[q['chapter']].append((i, q))
                for ch_name, ch_qs in by_ch.items():
                    ans = next((m for k, m in ans_map.items() if ch_name in k or k in ch_name), None)
                    if not ans: continue
                    for idx, q in ch_qs:
                        n = q['number']
                        if n in ans:
                            qs[idx]['answer'] = ans[n]
        
        log.info("\n--- {} ({}题) ---".format(subject, len(qs)))
        
        # Check which files already exist on COS
        existing = set()
        try:
            from qcloud_cos import CosConfig, CosS3Client
            import logging as l2
            l2.getLogger('qcloud_cos').setLevel(l2.CRITICAL)
            config = CosConfig(Region="ap-guangzhou", SecretId=os.environ["TENCENT_COS_SECRET_ID"], SecretKey=os.environ["TENCENT_COS_SECRET_KEY"])
            cli = CosS3Client(config)
            resp = cli.list_objects(Bucket="firstentrance-gz01-1257148458", Prefix="feclaw/public/kb/{}/questions/".format(slug))
            for obj in resp.get("Contents", []):
                existing.add(obj["Key"].split("/")[-1])
        except:
            pass
        
        uploaded = 0
        for q in qs:
            file_slug = make_slug(q)
            fname = file_slug + ".json"
            if fname in existing:
                continue
            
            cos_path = build_path(file_slug, slug)
            ref_id = build_ref_id(file_slug, slug)
            
            q_text = q.get('text', '')
            opts = q.get('options', [])
            embed_text = q_text
            if opts:
                embed_text += '\n' + '\n'.join(opts)
            
            cos_data = {
                'text': embed_text,
                'subject': subject,
                'book': 'B1',
                'chapter': q.get('chapter', ''),
                'question_type': q.get('section_type', ''),
                'options': opts,
                'answer': q.get('answer', None),
                'images': q.get('images', []),
                'has_table': q.get('has_table', False),
                'ref_id': ref_id,
                'source': SOURCE,
            }
            
            ss.upload_file(json.dumps(cos_data, ensure_ascii=False).encode('utf-8'), cos_path)
            uploaded += 1
            
            # Add to vector batch list
            meta = {
                'text': q_text[:200],
                'ref_id': ref_id,
                'subject': subject,
                'book': 'B1',
                'chapter': q.get('chapter', ''),
                'question_type': q.get('section_type', ''),
                'has_answer': str(bool(q.get('answer'))).lower(),
                'source': SOURCE,
            }
            all_items.append({
                'key': ref_id,
                'text': embed_text,
                'metadata': meta,
            })
        
        log.info("  上传: {} 新题 (跳过 {} 已存在)".format(uploaded, len(existing)))
    
    # Vector indexing
    log.info("\n{}向量化索引 {}".format("="*20, "="*20))
    
    # Group by subject
    from collections import defaultdict
    by_slug = defaultdict(list)
    for item in all_items:
        subj = item['metadata']['subject']
        subj_slug = SUBJECT_SLUG[subj]
        by_slug[subj_slug].append(item)
    
    for subj_slug, items in by_slug.items():
        index_name = "idx-public-{}-questions".format(subj_slug)
        log.info("\n{} ({}条)".format(index_name, len(items)))
        
        # Ensure index
        try:
            vs._ensure_index(index_name)
        except Exception as e:
            log.warning("  Index检查: {}".format(e))
        
        BATCH = 50
        for i in range(0, len(items), BATCH):
            chunk = items[i:i+BATCH]
            try:
                await vs.index_batch(chunk, index_name)
                log.info("  索引: {}/{}".format(min(i+BATCH, len(items)), len(items)))
            except Exception as e:
                log.error("  索引失败: {}".format(e))
    
    log.info("\n{} 完成! {}s, {}条向量索引 {}".format("="*20, round(time.time()-t0, 1), len(all_items), "="*20))

import time
asyncio.run(main())
