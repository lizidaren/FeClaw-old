#!/usr/bin/env python3
"""
MinerU 轮询下载：68教参 + 曲一线
"""
import os, sys, json, time, logging, zipfile, io
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))
import httpx

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
logger = logging.getLogger('mineru_poll')

MINERU_TOKEN = os.environ.get('MINERU_TOKEN', '')
OUT_DIRS = {'53': '/tmp/53_mineru_results', 'qiyixian': '/tmp/qiyixian_results'}
TASK_FILES = {'53': '/tmp/53_pdf_tasks_v2.json', 'qiyixian': '/tmp/qiyixian_tasks.json'}

for d in OUT_DIRS.values():
    os.makedirs(d, exist_ok=True)

def download_result(task_id, name, out_dir):
    try:
        resp = httpx.get(f'https://mineru.net/api/v4/extract/task/{task_id}',
            headers={'Authorization': f'Bearer {MINERU_TOKEN}'}, timeout=30)
        data = resp.json()
        state = data.get('data', {}).get('state', 'unknown')
        
        if state == 'done':
            zip_url = data.get('data', {}).get('full_zip_url', '')
            if not zip_url:
                return state, None
            zip_resp = httpx.get(zip_url, timeout=120)
            zf = zipfile.ZipFile(io.BytesIO(zip_resp.content))
            md_text = ''
            for fn in zf.namelist():
                if 'full.md' in fn.lower() or fn.endswith('.md'):
                    md_text = zf.read(fn).decode('utf-8', errors='replace')
            save_name = name.replace('.pdf', '.md').replace('/', '_').replace(' ', '_')
            with open(os.path.join(out_dir, save_name), 'w', encoding='utf-8') as f:
                f.write(md_text)
            logger.info(f'  DONE: {name}')
            return state, save_name
        elif state == 'failed':
            logger.warning(f'  FAILED: {name}')
            return state, None
        else:
            return state, None
    except Exception as e:
        logger.warning(f'  ERROR {name}: {e}')
        return 'error', None

def poll_all(label, task_file, out_dir):
    with open(task_file) as f:
        tasks = json.load(f)
    
    done_count = sum(1 for t in tasks if t.get('state') == 'done')
    if done_count == len(tasks):
        logger.info(f'{label}: All {len(tasks)} tasks already done')
        return
    
    logger.info(f'{label}: {len(tasks)} tasks ({done_count} done), polling...')
    
    for i, t in enumerate(tasks):
        if t.get('state') == 'done':
            continue
        
        state, save_name = download_result(t['task_id'], t['name'], out_dir)
        t['state'] = state
        if save_name:
            t['md_file'] = save_name
        
        # Save progress after each task
        with open(task_file, 'w') as f:
            json.dump(tasks, f, ensure_ascii=False, indent=2)
        
        # Stagger
        if i < len(tasks) - 1:
            time.sleep(1.5)
    
    done = sum(1 for t in tasks if t.get('state') == 'done')
    failed = sum(1 for t in tasks if t.get('state') == 'failed')
    pending = sum(1 for t in tasks if t.get('state') not in ('done', 'failed'))
    logger.info(f'{label}: {done} done, {failed} failed, {pending} pending')

if __name__ == '__main__':
    poll_all('5·3 \u6559\u53c2', TASK_FILES['53'], OUT_DIRS['53'])
    poll_all('\u66f2\u4e00\u7ebf', TASK_FILES['qiyixian'], OUT_DIRS['qiyixian'])
    
    # Check if any remaining
    remaining = 0
    for label, tf in TASK_FILES.items():
        with open(tf) as f:
            tasks = json.load(f)
        pend = sum(1 for t in tasks if t.get('state') != 'done')
        remaining += pend
        logger.info(f'{label}: {pend} remaining')
    
    if remaining:
        logger.info(f'{remaining} tasks still pending, add a cron or re-run')
    else:
        logger.info('All done!')