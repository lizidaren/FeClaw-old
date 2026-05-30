#!/usr/bin/env python3
"""
PDF答案字母提取 — 直接正则从答案PDF抓取 题号→字母 映射，写入已切分好的题目
"""
import zipfile, fitz, re, json, os, sys, tempfile, shutil, logging
from pathlib import Path

# ── 配置 ──
QUESTIONS_PATH = '/home/lch/data/test_papers_mineru/chem_b1_parsed/final_questions.json'
ZIP_PATH = '/home/lch/data/化学/必修 第一册/化学_必修 第一册_试卷.zip'
INTERNAL_PDF = '2025秋金版学案化学必修一试卷+试卷答案/试卷答案.pdf'
OUT_PATH = '/home/lch/data/test_papers_mineru/chem_b1_parsed/final_questions_with_answers.json'

logging.basicConfig(level=logging.INFO, format='%(asctime)s [%(levelname)s] %(message)s')
log = logging.getLogger('ans_pdf')

# ── Step 1: 从答案PDF提取 题号→字母 映射 ──

def extract_answer_map(pdf_path):
    """从答案PDF提取 {chapter: {qnum: letter}} 映射"""
    doc = fitz.open(pdf_path)
    full = ''.join(doc[i].get_text() for i in range(doc.page_count))
    doc.close()
    
    # 直接扫描全文，不按章节分割
    # 找所有章节标题的位置，然后按位置分割
    ch_pattern = r'(第[一二三四五六]章质量评估|期末质量评估)'
    matches = list(re.finditer(ch_pattern, full))
    
    result = {}
    for idx, m in enumerate(matches):
        ch_name = m.group(1)
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(full)
        ch_text = full[start:end]
        
        # 在该章文本中提取所有 数字．字母 对
        # Strip newlines to handle "1．\nC" format
        clean = ch_text.replace('\n', '')
        pairs = re.findall(r'(\d+)\s*[．\.]\s*([A-E])(?:\s*(?:解析|[:：]|　))?', clean)
        
        ans_map = {}
        for num_str, letter in pairs:
            num = int(num_str.translate(str.maketrans('１２３４５６７８９０', '1234567890')))
            ans_map[num] = letter
        
        if ans_map:
            result[ch_name] = ans_map
            log.info(f"  {ch_name}: {len(ans_map)} 个答案 (编号 {min(ans_map.keys())}-{max(ans_map.keys())})")
    
    return result


# ── Step 2: 对齐 ──

def align(questions, answer_map):
    """将答案PDF的题号→字母 映射到已切分的题目"""
    # 按章节分组
    from collections import defaultdict
    by_chapter = defaultdict(list)
    for i, q in enumerate(questions):
        by_chapter[q['chapter']].append((i, q))
    
    matched = 0
    for ch_name, qs in by_chapter.items():
        # 找这章对应的答案映射
        ans = None
        for map_ch, map_data in answer_map.items():
            if ch_name in map_ch or map_ch in ch_name:
                ans = map_data
                break
        if not ans:
            log.warning(f"  {ch_name}: 无答案映射")
            continue
        
        # 统计这章选择题数量
        choices = [q for _, q in qs if '选择' in q.get('section_type', '')]
        choices_count = len(choices)
        
        for idx, q in qs:
            sec_type = q.get('section_type', '')
            qnum = q.get('number', 0)
            
            if '选择' in sec_type:
                # 选择题：直接对位
                answer_num = qnum
            else:
                # 非选择题：偏移选择题数
                answer_num = choices_count + qnum
            
            if answer_num in ans:
                questions[idx]['answer'] = ans[answer_num]
                questions[idx]['answer_source'] = 'pdf_答案原文'
                matched += 1
            else:
                log.debug(f"  {ch_name}/Q{qnum} (ans_num={answer_num}): 无对应答案")
    
    return matched


# ── 主流程 ──

def main():
    log.info("=" * 50)
    log.info("📝 PDF答案字母提取")
    log.info("=" * 50)
    
    # 1. 读已切分的题目
    with open(QUESTIONS_PATH, encoding='utf-8') as f:
        data = json.load(f)
    questions = data['questions']
    log.info(f"已切分题目: {len(questions)} 题")
    
    # 统计各章
    from collections import Counter
    ch_stats = Counter()
    for q in questions:
        ch_stats[q.get('chapter', '?')] += 1
    for ch, cnt in ch_stats.most_common():
        log.info(f"  {ch}: {cnt}题")
    
    # 2. 从ZIP取答案PDF
    tmp = tempfile.mkdtemp()
    try:
        with zipfile.ZipFile(ZIP_PATH) as z:
            z.extract(INTERNAL_PDF, tmp)
        pdf_path = os.path.join(tmp, INTERNAL_PDF)
        
        # 3. 提取答案映射
        log.info(f"\n📖 从答案PDF提取题号→字母映射...")
        answer_map = extract_answer_map(pdf_path)
        
        # 4. 对齐
        log.info(f"\n🔗 对齐到已切分题目...")
        matched = align(questions, answer_map)
        
        # 5. 统计
        total = len(questions)
        with_ans = sum(1 for q in questions if q.get('answer'))
        log.info(f"\n📊 结果:")
        log.info(f"  总题目: {total}")
        log.info(f"  有答案字母: {with_ans}/{total} ({with_ans/total*100:.0f}%)")
        log.info(f"  匹配方式: PDF答案原文正则提取")
        
        # 按章节统计
        log.info(f"\n📋 按章节:")
        for ch, cnt in ch_stats.most_common():
            with_ch = sum(1 for q in questions if q.get('chapter') == ch and q.get('answer'))
            log.info(f"  {ch}: {with_ch}/{cnt} 有答案")
        
        # 6. 写回
        data['stats']['answers_matched'] = with_ans
        with open(OUT_PATH, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        log.info(f"\n✅ 输出: {OUT_PATH}")
        
        # 预览
        log.info(f"\n前10题答案:")
        for q in questions[:10]:
            ans = q.get('answer', '?')
            log.info(f"  Q{q['number']:2d}: {str(ans):4s} | {q['text'][:35]}")
        
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    main()
