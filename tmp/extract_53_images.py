#!/usr/bin/env python3
"""
从 5·3 十年高考真题 .docx 提取图片 → VLM 描述 → 相关性校验
"""
import os, sys, json, base64, logging, time, hashlib
from pathlib import Path
from urllib.parse import quote
from io import BytesIO

from PIL import Image

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))
from config import settings
from qcloud_cos import CosConfig, CosS3Client
import httpx
import docx
from docx.oxml.ns import qn

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger('extract_53_images')

DOCX_BASE = '/tmp/2025版.新高考版.高考总复习.数学.5·3A版/图书拓展资源/10年高考真题专题分类汇编'
OUT_DIR = '/tmp/53_extracted_images'
os.makedirs(OUT_DIR, exist_ok=True)

COS_PREFIX = settings.TENCENT_COS_PREFIX or 'feclaw/'
COS_DOMAIN = 'https://firstentrance-gz01-1257148458.cos.ap-guangzhou.myqcloud.com'

config_cos = CosConfig(Region=settings.TENCENT_COS_REGION, SecretId=settings.TENCENT_COS_SECRET_ID, SecretKey=settings.TENCENT_COS_SECRET_KEY)
cos_client = CosS3Client(config_cos)

ZHIPU_API_KEY = os.environ.get('ZHIPU_API_KEY', '')
DEEPSEEK_API_KEY = os.environ.get('DEEPSEEK_API_KEY', '')


def extract_images(filepath):
    doc = docx.Document(filepath)
    images = []
    for para_idx, para in enumerate(doc.paragraphs):
        for rel_id, rel in doc.part.rels.items():
            if 'image' not in rel.reltype:
                continue
            for run in para.runs:
                r_embed = run._element.find('.//' + qn('a:blip'))
                if r_embed is not None:
                    rid = r_embed.get(qn('r:embed')) or r_embed.get(qn('r:link'))
                    if rid == rel_id:
                        img = rel.target_part
                        raw_bytes = img.blob
                        ct = img.content_type  # e.g. image/tiff, image/png
                        ext = ct.split('/')[-1]
                        if ext == 'jpeg':
                            ext = 'jpg'
                        # Convert TIFF to PNG for VLM compatibility
                        if ext == 'tiff':
                            pil_img = Image.open(BytesIO(raw_bytes))
                            buf = BytesIO()
                            pil_img.save(buf, format='PNG')
                            raw_bytes = buf.getvalue()
                            ext = 'png'
                        h = hashlib.md5(raw_bytes).hexdigest()[:12]
                        images.append({'bytes': raw_bytes, 'ext': ext, 'para_idx': para_idx, 'hash': h})
    # Dedup by hash
    seen = set()
    deduped = []
    for img in images:
        if img['hash'] not in seen:
            seen.add(img['hash'])
            deduped.append(img)
    return deduped


def collect_all():
    all_data = []
    for root, _, files in os.walk(DOCX_BASE):
        for f in files:
            if not f.endswith('.docx'):
                continue
            fp = os.path.join(root, f)
            rel = os.path.relpath(root, DOCX_BASE)
            topic = rel.split(os.sep)[0]
            subtopic = f.replace('.docx', '')
            if '_' in subtopic:
                subtopic = subtopic.split('_', 1)[1]
            images = extract_images(fp)
            for img in images:
                fname = f'{topic}_{subtopic}_p{img["para_idx"]}_{img["hash"]}.{img["ext"]}'
                fname = fname.replace(' ', '_').replace('　', '_')[:200]
                local_path = os.path.join(OUT_DIR, fname)
                with open(local_path, 'wb') as fw:
                    fw.write(img['bytes'])
                all_data.append({
                    'local_path': local_path, 'filename': fname,
                    'topic': topic, 'subtopic': subtopic,
                    'docx_file': f, 'para_idx': img['para_idx'],
                    'hash': img['hash'], 'ext': img['ext'],
                })
            logger.info(f'  {topic}/{subtopic}: {len(images)} images')
    logger.info(f'Total images: {len(all_data)}')
    return all_data


def upload_cos(local_path, cos_key):
    with open(local_path, 'rb') as f:
        cos_client.put_object(Bucket=settings.TENCENT_COS_BUCKET, Key=cos_key, Body=f, ACL='public-read')
    return f'{COS_DOMAIN}/{quote(cos_key, safe="/")}'


async def describe(img_path):
    with open(img_path, 'rb') as f:
        b64 = base64.b64encode(f.read()).decode()
    ext = img_path.split('.')[-1]
    mime = f'image/{ext}' if ext != 'jpg' else 'image/jpeg'
    data_url = f'data:{mime};base64,{b64}'
    async with httpx.AsyncClient(timeout=120) as cli:
        r = await cli.post('https://open.bigmodel.cn/api/paas/v4/chat/completions',
            headers={'Authorization': f'Bearer {ZHIPU_API_KEY}', 'Content-Type': 'application/json'},
            json={'model': 'glm-4.6v', 'thinking': {'type': 'deep_thinking'}, 'messages': [{
                'role': 'user',
                'content': [
                    {'type': 'text', 'text': '详细描述这张数学图片。包含所有数学符号、几何图形、函数图像、坐标轴、标注文字等。客观准确，不需要评价。'},
                    {'type': 'image_url', 'image_url': {'url': data_url}},
                ]}]})
        d = r.json()
        return d.get('choices', [{}])[0].get('message', {}).get('content', '')


async def check_rel(desc, fname):
    async with httpx.AsyncClient(timeout=60) as cli:
        r = await cli.post('https://api.deepseek.com/chat/completions',
            headers={'Authorization': f'Bearer {DEEPSEEK_API_KEY}', 'Content-Type': 'application/json'},
            json={'model': 'deepseek-chat', 'messages': [
                {'role': 'system', 'content': '你审核数学图片描述的准确性。'},
                {'role': 'user', 'content': f'判断以下数学试卷配图的描述是否有效描述了数学内容。只返回JSON: {{"relevant": true/false, "reason": "..."}}\n文件名: {fname}\n描述: {desc}'}
            ]})
        d = r.json()
        c = d.get('choices', [{}])[0].get('message', {}).get('content', '{}')
        try:
            return json.loads(c)
        except:
            return {'relevant': False, 'reason': 'parse_failed'}


async def main():
    logger.info('Step 1: Extract images...')
    items = collect_all()
    if not items:
        logger.warning('No images found!')
        return
    logger.info(f'Step 2: Upload to COS...')
    for i, item in enumerate(items, 1):
        cos_key = f'{COS_PREFIX}public/53-images/{item["filename"]}'
        item['cos_url'] = upload_cos(item['local_path'], cos_key)
        logger.info(f'  [{i}/{len(items)}] Uploaded: {item["filename"]}')
    logger.info(f'Step 3: Describe via VLM + check relevance...')
    for i, item in enumerate(items, 1):
        desc = await describe(item['local_path'])
        item['description'] = desc
        check = await check_rel(desc, item['filename'])
        item['relevant'] = check.get('relevant', False)
        item['check_reason'] = check.get('reason', '')
        status = 'OK' if item['relevant'] else 'SUSPICIOUS'
        logger.info(f'  [{i}/{len(items)}] {status}: {item["filename"]}')
        time.sleep(2)
    good = [x for x in items if x.get('relevant')]
    bad = [x for x in items if not x.get('relevant')]
    with open(os.path.join(OUT_DIR, 'results.json'), 'w', encoding='utf-8') as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    if bad:
        with open(os.path.join(OUT_DIR, 'suspicious.json'), 'w', encoding='utf-8') as f:
            json.dump(bad, f, ensure_ascii=False, indent=2)
    logger.info(f'Done! Total: {len(items)}, Good: {len(good)}, Suspicious: {len(bad)}')


if __name__ == '__main__':
    import asyncio
    asyncio.run(main())
