#!/usr/bin/env python3
"""
曲一线·考点考法清单 PDF → COS → MinerU
"""
import os, sys, json, time, logging
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))
from config import settings
from qcloud_cos import CosConfig, CosS3Client
import httpx

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger('qiyixian')

COS_PREFIX = settings.TENCENT_COS_PREFIX or 'feclaw/'
COS_DOMAIN = 'https://firstentrance-gz01-1257148458.cos.ap-guangzhou.myqcloud.com'
MINERU_TOKEN = os.environ.get('MINERU_TOKEN', '')

config = CosConfig(Region=settings.TENCENT_COS_REGION,
                    SecretId=settings.TENCENT_COS_SECRET_ID,
                    SecretKey=settings.TENCENT_COS_SECRET_KEY)
client = CosS3Client(config)

PDF_DIR = '/home/lch/data/2025版新高考版《曲一线·考点考法清单》数学考点清单+题型清单/'

def collect_pdfs():
    pdfs = sorted(Path(PDF_DIR).rglob('*.pdf'))
    return pdfs

def submit_to_mineru(url, name):
    resp = httpx.post('https://mineru.net/api/v4/extract/task',
        headers={'Authorization': f'Bearer {MINERU_TOKEN}', 'Content-Type': 'application/json'},
        json={'url': url}, timeout=30)
    data = resp.json()
    if resp.status_code == 200:
        tid = data.get('data', {}).get('task_id')
        logger.info(f'  {name} -> {tid}')
        return tid
    else:
        logger.warning(f'  FAILED {name}: {resp.status_code} {str(data)[:150]}')
        return None

if __name__ == '__main__':
    pdfs = collect_pdfs()
    logger.info(f'Found {len(pdfs)} PDFs')
    
    tasks = []
    for i, pdf in enumerate(pdfs, 1):
        name = pdf.name
        rel = str(pdf.relative_to(PDF_DIR))
        cos_key = f'{COS_PREFIX}public/qiyixian-pdf/{rel}'
        
        # Upload with public-read ACL
        with open(str(pdf), 'rb') as f:
            client.put_object(Bucket=settings.TENCENT_COS_BUCKET, Key=cos_key, Body=f, ACL='public-read')
        
        # Submit with URL encoding
        url = f'{COS_DOMAIN}/{quote(cos_key, safe="/")}'
        tid = submit_to_mineru(url, name)
        if tid:
            tasks.append({'name': name, 'task_id': tid})
        
        if i < len(pdfs):
            time.sleep(2)  # 50 files/min limit → safe at 2s interval
    
    with open('/tmp/qiyixian_tasks.json', 'w') as f:
        json.dump(tasks, f, ensure_ascii=False, indent=2)
    logger.info(f'Done! {len(tasks)} tasks submitted')
