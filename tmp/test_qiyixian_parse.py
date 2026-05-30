#!/usr/bin/env python3
"""
DeepSeek V4 Flash 解析曲一线考情表 - 测试
从 3 个 .md 文件中提取考情表，用 LLM 解析为结构化 JSON。
"""
import sys, json, asyncio, re, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from dotenv import load_dotenv
load_dotenv()
import httpx

URL = 'https://api.deepseek.com/chat/completions'
API_KEY = os.environ.get('DEEPSEEK_API_KEY', '')

# 3 个有考情表的文件
FILES = [
    '/tmp/qiyixian_results/01_1.1__集合讲解册.md',
    '/tmp/qiyixian_results/1_3.1__函数的概念及表示讲解册.md',
    '/tmp/qiyixian_results/1_10.1__计数原理排列与组合讲解册.md',
]

# 解析文件名提取信息
def parse_filename(fp):
    name = os.path.basename(fp)
    parts = name.split('__', 1)
    prefix = parts[0] if len(parts) > 1 else ''
    content_name = parts[1].replace('讲解册.md', '') if len(parts) > 1 else name.replace('.md', '')
    topic_num = prefix.split('_')[0] if '_' in prefix else ''
    section_num = prefix.split('_')[-1] if '_' in prefix else ''
    return {'topic_num': topic_num, 'section_num': section_num, 'name': content_name}

# 提取考情表（从 ## 考情 清 单 到第一个非表格内容）
def extract_table_text(fp):
    with open(fp, encoding='utf-8') as f:
        text = f.read()
    # 找考情清单元
    m = re.search(r'##\s*考情\s*清\s*单(.*?)(?=##|$)', text, re.DOTALL)
    if not m:
        return None
    return m.group(1).strip()


PROMPT_TEMPLATE = '''从以下 HTML 表格中提取高考数学考情数据。

表格说明：
- 这是一个行合并（rowspan）表格
- 有些单元格跨多行，表示该考点/考向/考频/素养在多行中相同
- 每行至少包含一个真题示例，其他列可能继承自上一行

要求输出 JSON 数组，每个元素代表一个唯一考点：
{{
  "kaodian": "考点名称",
  "exam_examples": ["真题1", "真题2"],
  "exam_trend": "考向描述",
  "exam_frequency": "4年考频",
  "core_competency": "核心素养"
}}

注意：
- 一个考点可能对应多个真题示例，全部列出
- 如果同考点下有不同的考向，保留不同的考向
- 只输出 JSON 数组，不要其他文字

表格内容：
{table_text}'''


async def parse_one(fp):
    info = parse_filename(fp)
    table_text = extract_table_text(fp)
    if not table_text:
        print(f'⏭️ {info["name"]}: 没有考情表')
        return None
    
    prompt = PROMPT_TEMPLATE.format(table_text=table_text[:3000])
    
    async with httpx.AsyncClient(timeout=60) as cli:
        r = await cli.post(URL,
            headers={'Authorization': f'Bearer {API_KEY}', 'Content-Type': 'application/json'},
            json={
                'model': 'deepseek-v4-flash',
                'messages': [
                    {'role': 'system', 'content': '你是一个精确的数据提取工具，只输出JSON。'},
                    {'role': 'user', 'content': prompt}
                ]
            })
        d = r.json()
    content = d.get('choices', [{}])[0].get('message', {}).get('content', '')
    print(f'✅ {info["name"]}: ({len(table_text)} chars input → {len(content)} chars output)')
    return {'file': os.path.basename(fp), **info, 'raw_table': table_text, 'parsed': content}


async def main():
    results = []
    for fp in FILES:
        r = await parse_one(fp)
        if r:
            results.append(r)
    
    # 打印结果
    for r in results:
        print(f'\n=== {r["name"]} ===', '='*40)
        try:
            parsed = json.loads(re.sub(r'```json|```|\\n', '', r['parsed']).strip())
            print(json.dumps(parsed, ensure_ascii=False, indent=2))
        except:
            print(r['parsed'][:800])
    
    with open('/tmp/qiyixian_parse_test.json', 'w', encoding='utf-8') as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f'\n✅ 结果保存到 /tmp/qiyixian_parse_test.json')


if __name__ == '__main__':
    asyncio.run(main())
