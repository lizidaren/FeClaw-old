#!/usr/bin/env python3
"""
测试考向库检索效果：SQLite + 向量索引
"""
import sys, json, sqlite3, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from dotenv import load_dotenv
load_dotenv()

print('=== ① SQLite 结构化数据测试 ===')
kdb = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'data', 'kaoxiang.db')
conn = sqlite3.connect(kdb)

queries = ['集合', '导数', '三角函数', '数列']
for q in queries:
    like = f'%{q}%'
    cur = conn.execute(
        'SELECT kaodian, exam_frequency, core_competency FROM kaoxiang_kaodian WHERE kaodian LIKE ? OR exam_trend LIKE ? LIMIT 3',
        (like, like))
    rows = cur.fetchall()
    print(f'\n 查询 "{q}": {len(rows)} 条')
    for r in rows:
        print(f'   - {r[0]}: {r[1]}, {r[2]}')
conn.close()

print('\n\n=== ② 向量索引 idx-public-math-trends 测试 ===')
import asyncio
from services.vector_search_service import VectorSearchService

async def test():
    vs = VectorSearchService()
    queries = ['集合运算 考情', '函数单调性 趋势', '立体几何 考向']
    for q in queries:
        results = await vs.search(q, index='idx-public-math-trends', top_k=3)
        print(f'\n 查询 "{q}": {len(results)} 条')
        for r in results:
            meta = r.get('metadata', {})
            level = meta.get('level', '')
            key = r.get('key', '')[:50]
            score = r.get('score', 0)
            print(f'   [{score:.3f}] {level} | {key}')

asyncio.run(test())
