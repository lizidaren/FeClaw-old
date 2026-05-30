import os, sys, httpx, time, json
sys.path.insert(0, '.')
from dotenv import load_dotenv
load_dotenv('.env')

token = os.environ.get('MINERU_TOKEN', '')

with open('/tmp/53_pdf_tasks.json') as f:
    tasks = json.load(f)

print(f'Total saved tasks: {len(tasks)}')

count_done = 0
count_failed = 0
count_running = 0

for t in tasks:
    task_id = t['task_id']
    resp = httpx.get(f'https://mineru.net/api/v4/extract/task/{task_id}',
        headers={'Authorization': f'Bearer {token}'},
        timeout=30)
    data = resp.json()
    state = data.get('data', {}).get('state', 'unknown')
    if state == 'done':
        count_done += 1
    elif state == 'failed':
        count_failed += 1
        print(f'  FAILED: {t["name"]}')
    else:
        count_running += 1

print(f'Done: {count_done}, Failed: {count_failed}, Running: {count_running}')
