#!/usr/bin/env python3
"""
DeepSeek V4 Flash vs V4 Pro 考向考情分析对比测试
专题：1.1 集合的概念及运算（十年高考）
"""
import os, sys, json, time, asyncio, datetime
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))
import httpx

DEEPSEEK_API_KEY = os.environ.get('DEEPSEEK_API_KEY', '')
DEEPSEEK_URL = 'https://api.deepseek.com/chat/completions'

# ── 专题数据 ──
QUESTIONS = [
    """1.(2023新课标Ⅱ,2,5分)设集合A={0,-a},B={1,a-2,2a-2},若A⊆B,则a=( )
A.2    B.1    C.    D.-1""",
    """2.(2013山东理,2,5分)已知集合A={0,1,2},则集合B={x-y|x∈A,y∈A}中元素的个数是( )
A.1    B.3    C.5    D.9""",
    """3.(2013江西文,2,5分)若集合A={x∈R|ax²+ax+1=0}中只有一个元素,则a=( )
A.4    B.2    C.0    D.0或4""",
    """4.(2012课标理,1,5分)已知集合A={1,2,3,4,5},B={(x,y)|x∈A,y∈A,x-y∈A},则B中所含元素的个数为( )
A.3    B.6    C.8    D.10""",
    """5.(2011福建理,1,5分)i是虚数单位,若集合S={-1,0,1},则( )
A.i∈S    B.i²∈S    C.i³∈S    D.∈S""",
    """6.(2015重庆理,1,5分)已知集合A={1,2,3},B={2,3},则( )
A.A=B    B.A∩B=∅    C.A⫋B    D.B⫋A""",
    """7.(2013课标Ⅰ理,1,5分)已知集合A={x|x²-2x>0},B={x|-√5<x<√5},则( )
A.A∩B=∅    B.A∪B=R    C.B⊆A    D.A⊆B""",
    """8.(2012课标文,1,5分)已知集合A={x|x²-x-2<0},B={x|-1<x<1},则( )
A.A⫋B    B.B⫋A    C.A=B    D.A∩B=∅""",
]

IMAGE_DESCRIPTIONS = """
以下为试卷配图的 VLM 描述（供参考）：
1. 集合的韦恩图/数轴表示：描述了数轴上全集U、子集A的区间表示
2. 集合运算图解：展示了交并补的图形表示
3. 包含关系图：展示了子集关系的文氏图
"""

USER_PROMPT = f"""请分析以下高考数学专题「集合的概念及运算」的考情考向。

题目列表：
{"\n---\n".join(QUESTIONS)}

{IMAGE_DESCRIPTIONS}

请从以下四个维度分析：
1. **细分考点**：这个知识点可以拆解为哪些具体的子考点？每道题对应哪个子考点？
2. **考查方式**：每道题是如何结合其他知识点考查的？是单考还是结合/拼盘/一题多解/情境嵌入？
3. **易错点**：该知识点的常见易错点有哪些？每道题分别考查了哪个易错点？
4. **趋势分析**：从这些题目看，近年考查有什么变化趋势？（频率、分值、题型变化等）

要求：
- 以专业数学老师的视角分析
- 无可用数据请说明，不要強加因果
- 输出格式为清晰的 Markdown"""

SYSTEM_PROMPT = "你是一位专业的数学教师，擅长分析高考数学考情考向。"

async def test_model(model_name, label):
    start = time.time()
    
    async with httpx.AsyncClient(timeout=180) as cli:
        r = await cli.post(DEEPSEEK_URL,
            headers={'Authorization': f'Bearer {DEEPSEEK_API_KEY}', 'Content-Type': 'application/json'},
            json={
                'model': model_name,
                'messages': [
                    {'role': 'system', 'content': SYSTEM_PROMPT},
                    {'role': 'user', 'content': USER_PROMPT}
                ],
                'thinking': {'type': 'enabled'}
            })
        d = r.json()
        
    elapsed = time.time() - start
    msg = d.get('choices', [{}])[0].get('message', {})
    content = msg.get('content', '(empty)')
    thinking = msg.get('thinking', '')
    usage = d.get('usage', {})
    
    result = {
        'model': label,
        'model_api': model_name,
        'elapsed_seconds': round(elapsed, 1),
        'content_length': len(content),
        'thinking_length': len(thinking) if thinking else 0,
        'input_tokens': usage.get('prompt_tokens', 0),
        'output_tokens': usage.get('completion_tokens', 0),
        'total_tokens': usage.get('total_tokens', 0),
        'content': content,
        'thinking': thinking if thinking else '(none)',
        'finished_at': datetime.datetime.now().isoformat(),
    }
    return result

async def main():
    print('=' * 60)
    print('DeepSeek V4 Flash vs V4 Pro 考向分析对比测试')
    print(f'专题：1.1 集合的概念及运算')
    print(f'时间：{datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}')
    print('=' * 60)
    
    # 并行跑两个模型
    tasks = [
        test_model('deepseek-v4-flash', 'DeepSeek V4 Flash'),
        test_model('deepseek-v4-pro', 'DeepSeek V4 Pro'),
    ]
    results = await asyncio.gather(*tasks)
    
    # 输出结果
    for r in results:
        print(f'\n{"─"*60}')
        print(f'🆚 {r["model"]}')
        print(f'⏱️ {r["elapsed_seconds"]}s | 📝 {r["content_length"]}字符 | 📊 {r["total_tokens"]} tokens')
        print(f'🧠 深度思考: {"有 " + str(r["thinking_length"]) + " 字符" if r["thinking_length"] else "未返回可见内容"}')
        print(f'{"─"*60}')
        print(r["content"][:500])
        print('...' if len(r["content"]) > 500 else '')
    
    # 对比摘要
    f, p = results
    print(f'\n{"="*60}')
    print('📊 对比摘要')
    print(f'{"="*60}')
    print(f'{"指标":<20} {"V4 Flash":<30} {"V4 Pro":<30}')
    print(f'{"-"*80}')
    print(f'{"耗时":<20} {f["elapsed_seconds"]:<30}s {p["elapsed_seconds"]:<30}s')
    print(f'{"输出长度":<20} {f["content_length"]:<30} {p["content_length"]:<30} 字符')
    print(f'{"总Token":<20} {f["total_tokens"]:<30} {p["total_tokens"]:<30}')
    print(f'{"深度思考":<20} {f["thinking_length"]:<30} {p["thinking_length"]:<30}')
    
    # 保存
    out = {
        'test_time': datetime.datetime.now().isoformat(),
        'topic': '1.1 集合的概念及运算（十年高考）',
        'results': results,
    }
    out_path = '/tmp/deepseek_kaoxiang_comparison.json'
    with open(out_path, 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f'\n✅ 结果已保存到 {out_path}')

if __name__ == '__main__':
    asyncio.run(main())
