#!/usr/bin/env python3
"""
DeepSeek V4 Pro 考向分析 v2 - 改进提示词
关键改进：强制 5 类考查方式分类（单考/结合/拼盘/一题多解/情境嵌入）
"""
import os, sys, json, time, asyncio, datetime
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))
import httpx

DEEPSEEK_API_KEY = os.environ.get('DEEPSEEK_API_KEY', '')
DEEPSEEK_URL = 'https://api.deepseek.com/chat/completions'

QUESTIONS = [
    '【2023•高考数学•新课标Ⅱ卷】第2题（5分）设集合A={0,-a},B={1,a-2,2a-2},若A⊆B,则a=( ) A.2 B.1 C. D.-1',
    '【2013•高考数学•山东卷（理）】第2题（5分）已知集合A={0,1,2},则集合B={x-y|x∈A,y∈A}中元素的个数是( ) A.1 B.3 C.5 D.9',
    '【2013•高考数学•江西卷（文）】第2题（5分）若集合A={x∈R|ax²+ax+1=0}中只有一个元素,则a=( ) A.4 B.2 C.0 D.0或4',
    '【2012•高考数学•课标卷（理）】第1题（5分）已知集合A={1,2,3,4,5},B={(x,y)|x∈A,y∈A,x-y∈A},则B中所含元素的个数为( ) A.3 B.6 C.8 D.10',
    '【2011•高考数学•福建卷（理）】第1题（5分）i是虚数单位,若集合S={-1,0,1},则( ) A.i∈S B.i²∈S C.i³∈S D.∈S',
    '【2015•高考数学•重庆卷（理）】第1题（5分）已知集合A={1,2,3},B={2,3},则( ) A.A=B B.A∩B=∅ C.A⫋B D.B⫋A',
    '【2013•高考数学•课标Ⅰ卷（理）】第1题（5分）已知集合A={x|x²-2x>0},B={x|-√5<x<√5},则( ) A.A∩B=∅ B.A∪B=R C.B⊆A D.A⊆B',
    '【2012•高考数学•课标卷（文）】第1题（5分）已知集合A={x|x²-x-2<0},B={x|-1<x<1},则( ) A.A⫋B B.B⫋A C.A=B D.A∩B=∅',
]

questions_text = '\n---\n'.join(QUESTIONS)

USER_PROMPT = '''请分析以下高考数学专题「集合的概念及运算」的考情考向。

题目列表：
''' + questions_text + '''

在分析中引用题目时，请使用以下格式：【年份•高考数学•卷别】第X题（分值）

请从以下四个维度分析：

维度一、细分考点
将本专题拆解为具体的子考点，每道题对应哪个子考点？

维度二、考查方式（严格按以下5类分类）
每道题分别属于以下哪类：
- 单考：只考查本知识点，不涉及其他模块知识
- 结合：在本知识模块内综合多个子考点
- 拼盘：跨知识模块（如集合+复数、集合+不等式）
- 一题多解：可以用多种不同的数学方法解决
- 情境嵌入：设置了实际情境或应用题背景
对每道题明确标注所属类别，并简要说明理由。

维度三、易错点
列出该知识点常见易错点，每点对应到具体题号。

维度四、趋势分析
从频率、分值、题型变化、考查内容重心等方面分析近年趋势。
无可用数据请明确说明，不要强加因果。
输出格式为清晰的 Markdown。'''

SYSTEM_PROMPT = '你是一位专业的数学教师，擅长分析高考数学考情考向。直接输出分析内容，不要以问候语开头。'

async def test():
    start = time.time()
    async with httpx.AsyncClient(timeout=180) as cli:
        r = await cli.post(DEEPSEEK_URL,
            headers={'Authorization': f'Bearer {DEEPSEEK_API_KEY}', 'Content-Type': 'application/json'},
            json={
                'model': 'deepseek-v4-pro',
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
    usage = d.get('usage', {})
    print(f'⏱️ {round(elapsed,1)}s | 📊 {usage.get("total_tokens", 0)} tokens | 📝 {len(content)} chars')
    print('='*60)
    print(content)
    out = {'model': 'deepseek-v4-pro', 'prompt_v2': True, 'elapsed': round(elapsed,1), 'tokens': usage.get('total_tokens',0), 'content': content, 'time': datetime.datetime.now().isoformat()}
    with open('/tmp/deepseek_kaoxiang_v2.json', 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f'\n✅ 已保存到 /tmp/deepseek_kaoxiang_v2.json')

if __name__ == '__main__':
    asyncio.run(test())
