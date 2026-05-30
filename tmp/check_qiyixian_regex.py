#!/usr/bin/env python3
import re, os, glob

dir = '/home/lch/data/kaoxiang/qiyixian'
for fp in sorted(glob.glob(os.path.join(dir, '*.md'))):
    with open(fp, encoding='utf-8') as f:
        text = f.read()
    name = os.path.basename(fp)
    has_table = bool(re.search(r'考情.*清.*单', text))
    m = re.search(r'##\s*考情\s*清\s*单(.*?)(?=##)', text, re.DOTALL)
    m2 = re.search(r'##\s*命题\s*形式\s*(.*?)(?=##)', text, re.DOTALL)
    print(f"{'T' if m else '-'}{'P' if m2 else '-'} {name}")