#!/usr/bin/env python3
"""
v2: 10并发 + 断点续跑 + 失败重试 + 实时落盘
"""
import os, sys, json, base64, logging, time, hashlib, asyncio
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))
from config import settings
from qcloud_cos import CosConfig, CosS3Client
import httpx
from PIL import Image
from io import BytesIO

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger('extract_53_v2')

OUT_DIR = '/tmp/53_extracted_images'
COS_PREFIX = settings.TENCENT_COS_PREFIX or 'feclaw/'
COS_DOMAIN = 'https://firstentrance-gz01-1257148458.cos.ap-guangzhou.myqcloud.com'

config_cos = CosConfig(Region=settings.TENCENT_COS_REGION, SecretId=settings.TENCENT_COS_SECRET_ID, SecretKey=settings.TENCENT_COS_SECRET_KEY)
cos_client = CosS3Client(config_cos)

ZHIPU_API_KEY = os.environ.get('ZHIPU_API_KEY', '')
DEEPSEEK_API_KEY = os.environ.get('DEEPSEEK_API_KEY', '')

sem = asyncio.Semaphore(5)
results_path = os.path.join(OUT_DIR, 'results.json')

# ── Load existing results for resume ──
def load_existing():
    if os.path.exists(results_path):
        with open(results_path) as f:
            return json.load(f)
    return []

# ── Collect all images (skip if already extracted) ──
def collect_all():
    items = []
    for f in sorted(os.listdir(OUT_DIR)):
        if not f.endswith(('.png', '.jpg', '.jpeg', '.gif', '.webp')):
            continue
        if f == 'results.json' or f == 'suspicious.json':
            continue
        local_path = os.path.join(OUT_DIR, f)
        if os.path.getsize(local_path) < 100:
            continue
        # Parse topic/subtopic from filename
        parts = f.split('_p')[0] if '_p' in f else f
        topic = parts
        items.append({'local_path': local_path, 'filename': f, 'topic': topic,
                       'ext': f.split('.')[-1], 'cos_url': '',
                       'description': '', 'relevant': False, 'check_reason': ''})
    return items

# ── Upload single image to COS (if not already) ──
def upload_cos(local_path, cos_key):
    with open(local_path, 'rb') as f:
        cos_client.put_object(Bucket=settings.TENCENT_COS_BUCKET, Key=cos_key, Body=f, ACL='public-read')
    return f'{COS_DOMAIN}/{quote(cos_key, safe="/")}'

# ── VLM describe with retry ──
async def describe(img_path, retries=3):
    with open(img_path, 'rb') as f:
        b64 = base64.b64encode(f.read()).decode()
    ext = img_path.split('.')[-1]
    mime = f'image/{ext}' if ext != 'jpg' else 'image/jpeg'
    data_url = f'data:{mime};base64,{b64}'
    
    for attempt in range(retries):
        try:
            async with sem:
                async with httpx.AsyncClient(timeout=180) as cli:
                    r = await cli.post('https://open.bigmodel.cn/api/paas/v4/chat/completions',
                        headers={'Authorization': f'Bearer {ZHIPU_API_KEY}', 'Content-Type': 'application/json'},
                        json={'model': 'glm-4.6v', 'thinking': {'type': 'deep_thinking'}, 'messages': [{
                            'role': 'user',
                            'content': [
                                {'type': 'text', 'text': '详细描述这张数学图片。包含所有数学符号、几何图形、函数图像、坐标轴、标注文字等。客观准确，不需要评价。'},
                                {'type': 'image_url', 'image_url': {'url': data_url}},
                            ]}]})
                    d = r.json()
                    content = d.get('choices', [{}])[0].get('message', {}).get('content', '')
                    if content:
                        return content
                    err = d.get('error', {}).get('message', 'empty response')
                    logger.warning(f'  Retry {attempt+1}: {err}')
        except Exception as e:
            logger.warning(f'  Retry {attempt+1}: {e}')
        await asyncio.sleep(2 * (attempt + 1))
    return ''

# ── Relevance check with retry ──
async def check_rel(desc, fname, retries=3):
    for attempt in range(retries):
        try:
            async with httpx.AsyncClient(timeout=60) as cli:
                r = await cli.post('https://api.deepseek.com/chat/completions',
                    headers={'Authorization': f'Bearer {DEEPSEEK_API_KEY}', 'Content-Type': 'application/json'},
                    json={'model': 'deepseek-chat', 'messages': [
                        {'role': 'system', 'content': '你审核数学图片描述的准确性。'},
                        {'role': 'user', 'content': f'判断以下数学试卷配图的描述是否有效描述了数学内容。只返回JSON: {{"relevant": true/false, "reason": "..."}}\n文件名: {fname}\n描述: {desc}'}
                    ]})
                d = r.json()
                c = d.get('choices', [{}])[0].get('message', {}).get('content', '{}')
                return json.loads(c)
        except:
            await asyncio.sleep(2 * (attempt + 1))
    return {'relevant': False, 'reason': 'retry_exhausted'}

# ── Process one image ──
async def process_one(item):
    lp = item['local_path']
    fname = item['filename']
    
    # COS URL (already uploaded)
    cos_key = f'{COS_PREFIX}public/53-images/{fname}'
    item['cos_url'] = f'{COS_DOMAIN}/{quote(cos_key, safe="/")}'
    
    # Describe
    desc = await describe(lp)
    item['description'] = desc
    
    if desc:
        check = await check_rel(desc, fname)
        item['relevant'] = check.get('relevant', False)
        item['check_reason'] = check.get('reason', '')
    else:
        item['relevant'] = False
        item['check_reason'] = 'desc_failed'
    
    return item

async def main():
    existing = load_existing()
    done_filenames = {e['filename'] for e in existing if e.get('description')}
    logger.info(f'Existing results: {len(existing)}, with descriptions: {len(done_filenames)}')
    
    all_items = collect_all()
    logger.info(f'Total images on disk: {len(all_items)}')
    
    # Filter out already-processed
    pending = [item for item in all_items if item['filename'] not in done_filenames]
    logger.info(f'Pending: {len(pending)}, Already done: {len(all_items) - len(pending)}')
    
    # Start with existing results
    results = existing[:]
    
    # Process in batches, save periodically
    batch_size = 10
    for i in range(0, len(pending), batch_size):
        batch = pending[i:i+batch_size]
        tasks = []
        for item in batch:
            tasks.append(process_one(item))
            await asyncio.sleep(0.3)  # stagger to avoid burst
        done = await asyncio.gather(*tasks)
        results.extend(done)
        
        # Save after each batch
        with open(results_path, 'w', encoding='utf-8') as f:
            json.dump(results, f, ensure_ascii=False, indent=2)
        
        processed = len(existing) + i + len(batch)
        logger.info(f'Progress: {processed}/{len(all_items)} (saved)')
    
    # Final save
    good = [x for x in results if x.get('relevant')]
    bad = [x for x in results if not x.get('relevant')]
    with open(results_path, 'w', encoding='utf-8') as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    if bad:
        with open(os.path.join(OUT_DIR, 'suspicious.json'), 'w', encoding='utf-8') as f:
            json.dump(bad, f, ensure_ascii=False, indent=2)
    logger.info(f'Done! Total: {len(results)}, Good: {len(good)}, Suspicious: {len(bad)}')

if __name__ == '__main__':
    asyncio.run(main())
