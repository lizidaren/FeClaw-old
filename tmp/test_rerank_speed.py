#!/usr/bin/env python3
"""
实测 search_public_with_quality 能否在 3s 内完成并行检索 + Rerank
"""
import asyncio
import sys
import os
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

from services.vector_search_service import VectorSearchService


async def test_one(query: str, label: str):
    vs = VectorSearchService(agent_hash=None)
    
    t0 = time.time()
    results = await vs.search_public_with_quality(query, top_k=5, min_score=0.0)
    elapsed = time.time() - t0
    
    print(f"\n{'='*60}")
    print(f'  [{label}] "{query}"')
    print(f'  Time: {elapsed:.2f}s  |  Results: {len(results)}')
    print(f'  {"✅ UNDER 3s" if elapsed < 3.0 else "❌ OVER 3s"}')
    if results:
        for i, r in enumerate(results[:3], 1):
            score = r.get('rerank_score', r.get('score', 0))
            src = r.get('source', '?')
            text = (r.get('text') or r.get('metadata', {}).get('text', ''))[:80]
            print(f'    #{i} score={score:.3f} src={src}  {text}...')
    return elapsed


async def main():
    queries = [
        ("什么是氧化还原反应", "化学"),
        ("牛顿第二定律公式", "物理"),
        ("集合的并集和交集", "数学"),
        ("DNA复制的过程", "生物"),
        ("今天天气怎么样", "闲聊(无匹配)"),
        ("完形填空解题技巧", "英语/考试"),
    ]
    
    print('='*60)
    print('  search_public_with_quality 速度实测')
    print(f'  Time: {time.strftime("%H:%M:%S")}')
    print('='*60)
    
    times = []
    for query, label in queries:
        t = await test_one(query, label)
        times.append(t)
        await asyncio.sleep(0.5)  # 间隔避免限流
    
    print(f"\n{'='*60}")
    print(f'  平均: {sum(times)/len(times):.2f}s')
    print(f'  最慢: {max(times):.2f}s')
    print(f'  最快: {min(times):.2f}s')
    print(f'  3s内完成: {sum(1 for t in times if t < 3.0)}/{len(times)}')
    print(f"{'='*60}")


if __name__ == '__main__':
    asyncio.run(main())
