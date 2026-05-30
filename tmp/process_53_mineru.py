#!/usr/bin/env python3
"""
5·3 MinerU: 补提失败的 PDF + 下载已完成的结果
"""
import os, sys, json, time, logging, zipfile, io
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))
from config import settings
from qcloud_cos import CosConfig, CosS3Client
import httpx

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger('53_mineru')

COS_PREFIX = settings.TENCENT_COS_PREFIX or 'feclaw/'
COS_DOMAIN = 'https://firstentrance-gz01-1257148458.cos.ap-guangzhou.myqcloud.com'
MINERU_TOKEN = os.environ.get('MINERU_TOKEN', '')

config = CosConfig(Region=settings.TENCENT_COS_REGION,
                    SecretId=settings.TENCENT_COS_SECRET_ID,
                    SecretKey=settings.TENCENT_COS_SECRET_KEY)
client = CosS3Client(config)

PDF_DIR = '/tmp/2025版.新高考版.高考总复习.数学.5·3A版/图书电子教参'
OUT_DIR = '/tmp/53_mineru_results'
os.makedirs(OUT_DIR, exist_ok=True)

# --- Step 1: Download completed tasks ---
def download_result(task_id, name):
    resp = httpx.get(f'https://mineru.net/api/v4/extract/task/{task_id}',
        headers={'Authorization': f'Bearer {MINERU_TOKEN}'}, timeout=30)
    data = resp.json()
    if data.get('data', {}).get('state') != 'done':
        return None
    zip_url = data.get('data', {}).get('full_zip_url', '')
    if not zip_url:
        return None
    zip_resp = httpx.get(zip_url, timeout=120)
    zip_file = zipfile.ZipFile(io.BytesIO(zip_resp.content))
    md_text = ''
    for fname in zip_file.namelist():
        if 'full.md' in fname.lower() or fname.endswith('.md'):
            md_text = zip_file.read(fname).decode('utf-8', errors='replace')
    save_name = name.replace('.pdf', '.md').replace('/', '_').replace(' ', '_')
    with open(os.path.join(OUT_DIR, save_name), 'w', encoding='utf-8') as f:
        f.write(md_text)
    return save_name

# Download existing completed tasks
with open('/tmp/53_pdf_tasks.json') as f:
    old_tasks = json.load(f)

downloaded = 0
for t in old_tasks:
    save_name = download_result(t['task_id'], t['name'])
    if save_name:
        downloaded += 1
        logger.info(f'Downloaded: {save_name}')
logger.info(f'Downloaded {downloaded}/{len(old_tasks)} existing results')

# --- Step 2: Collect all PDFs and submit remaining ---
def collect_pdfs():
    pdfs = []
    for root, _, files in os.walk(PDF_DIR):
        for f in files:
            if f.endswith('.pdf'):
                pdfs.append(os.path.join(root, f))
    return sorted(pdfs)

all_pdfs = collect_pdfs()
logger.info(f'Total PDFs: {len(all_pdfs)}')

# Already submitted filenames
submitted = set(t['name'] for t in old_tasks)

new_tasks = []
for i, pdf in enumerate(all_pdfs, 1):
    name = os.path.basename(pdf)
    if name in submitted:
        logger.info(f'[{i}/{len(all_pdfs)}] Already submitted: {name}')
        continue
    
    # Build COS key and URL-encoded URL
    rel = os.path.relpath(pdf, start=os.path.dirname(PDF_DIR))
    cos_key = f'{COS_PREFIX}public/53-pdf/{rel}'
    url = f'{COS_DOMAIN}/{quote(cos_key, safe="/")}'
    
    # Submit to MinerU
    try:
        resp = httpx.post('https://mineru.net/api/v4/extract/task',
            headers={'Authorization': f'Bearer {MINERU_TOKEN}', 'Content-Type': 'application/json'},
            json={'url': url}, timeout=30)
        data = resp.json()
        tid = data.get('data', {}).get('task_id')
        if tid:
            new_tasks.append({'name': name, 'task_id': tid})
            logger.info(f'[{i}/{len(all_pdfs)}] Submitted: {name} -> {tid}')
        else:
            logger.warning(f'[{i}/{len(all_pdfs)}] FAILED {name}: {str(data)[:150]}')
    except Exception as e:
        logger.warning(f'[{i}/{len(all_pdfs)}] ERROR {name}: {e}')
    
    if i < len(all_pdfs):
        time.sleep(12)

logger.info(f'New submissions: {len(new_tasks)}')

# Save combined tasks
all_tasks = old_tasks + new_tasks
with open('/tmp/53_pdf_tasks_v2.json', 'w') as f:
    json.dump(all_tasks, f, ensure_ascii=False, indent=2)
logger.info(f'Saved {len(all_tasks)} tasks to /tmp/53_pdf_tasks_v2.json')

# Print summary
remaining = sum(1 for _ in all_tasks) - downloaded
logger.info(f'Summary: {downloaded} downloaded, {len(new_tasks)} new submitted')
