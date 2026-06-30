#!/usr/bin/env python3
"""
批量抓取人民日报，从指定起始日期到今天。
用法: python3 batch.py [起始日期YYYYMMDD]
默认起始: 20260101
"""

import sys
import subprocess
import time
from datetime import date, timedelta
from pathlib import Path

START  = sys.argv[1] if len(sys.argv) > 1 else "20260101"
TODAY  = date.today()
OUT    = Path(__file__).parent / "output"
SCRIPT = Path(__file__).parent / "scraper.py"

start_date = date(int(START[:4]), int(START[4:6]), int(START[6:]))

total = (TODAY - start_date).days + 1
print(f"计划抓取 {start_date} ~ {TODAY}，共 {total} 天\n{'='*50}")

ok = skip = fail = 0

d = start_date
while d <= TODAY:
    ds      = d.strftime("%Y%m%d")
    label   = f"{ds[:4]}年{ds[4:6]}月{ds[6:]}日"
    text_f  = OUT / f"人民日报_{label}_文字版.pdf"
    scan_f  = OUT / f"人民日报_{label}_报纸版.pdf"

    # 已存在则跳过
    if text_f.exists() and scan_f.exists():
        print(f"[跳过] {label} 已存在")
        skip += 1
        d += timedelta(days=1)
        continue

    print(f"\n[{ok+fail+skip+1}/{total}] 抓取 {label} …")
    ret = subprocess.run(
        ["python3", str(SCRIPT), ds],
        capture_output=False,
    )

    if ret.returncode == 0 and text_f.exists():
        ok += 1
    else:
        print(f"  ✗ {label} 失败（可能当天无报纸）")
        fail += 1

    time.sleep(2)   # 批次间稍作停顿
    d += timedelta(days=1)

print(f"\n{'='*50}")
print(f"完成：成功 {ok} 天，跳过 {skip} 天，失败 {fail} 天")
print(f"输出目录: {OUT}")
