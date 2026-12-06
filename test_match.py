#!/usr/bin/env python3
"""
Interactive live matcher benchmark on /dev/focaltech_fp.
Enrolls N touches of Finger A, then tests verifying Finger A (genuine)
and Finger B (impostor) so we can verify real-world accuracy & thresholds.
"""
import argparse
import sys
import time
import numpy as np

from focalfp_hw import FocalFPDevice
from focalfp_matcher import enhance_image, match_against_templates


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stages", type=int, default=8, help="Number of enroll touches")
    ap.add_argument("--tests", type=int, default=4, help="Number of verify tests")
    args = ap.parse_args()

    with FocalFPDevice() as dev:
        templates = []
        print(f"=== 录入阶段：请用【同一根手指】轻触指纹键 {args.stages} 次（略微移动位置覆盖指腹）===")
        while len(templates) < args.stages:
            idx = len(templates) + 1
            print(f"  [{idx}/{args.stages}] 请轻触手指...", end="", flush=True)
            raw = dev.wait_and_capture(timeout_s=20.0)
            if raw is None:
                print(" 超时，退出。")
                sys.exit(1)
            norm, u8, q = enhance_image(raw)
            if not q["good"]:
                print(f" 图像质量不足 (span={q['span']:.1f}, cov={q['coverage']:.2f})，请重按！")
                continue
            templates.append(norm)
            print(f" OK! (span={q['span']:.1f}, cov={q['coverage']:.2f})")
            # Small debounce so lifting finger doesn't immediately retrigger
            time.sleep(0.35)

        print(f"\n=== 验证阶段（共 {args.tests} 次：建议前 2 次用同一根手指，后 2 次换一根【不同手指】测试防误认）===")
        for t in range(1, args.tests + 1):
            print(f"  [Test {t}/{args.tests}] 请轻触手指...", end="", flush=True)
            raw = dev.wait_and_capture(timeout_s=20.0)
            if raw is None:
                print(" 超时，结束。")
                break
            t0 = time.monotonic()
            norm, u8, q = enhance_image(raw)
            res = match_against_templates(norm, templates, allow_flip180=False)
            dt = (time.monotonic() - t0) * 1000.0
            verdict = "MATCH ✅" if (res["score"] >= 0.42 and res["ncc"] >= 0.38) else "NO MATCH ❌"
            print(
                f" {verdict} | score={res['score']:.3f} ncc={res['ncc']:.3f} "
                f"pmed={res['patch_med']:.3f} orient={res['orient']:.3f} "
                f"ang={res['angle']}° shift={res['shift']} ({dt:.0f} ms)"
            )
            time.sleep(0.35)


if __name__ == "__main__":
    main()
