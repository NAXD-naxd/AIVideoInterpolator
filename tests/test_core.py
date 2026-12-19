"""AI插帧工具 纯逻辑测试

不跑 RIFE、不调用 FFmpeg、不需要 Vulkan 显卡。
用法：python tests/test_core.py
"""

import os
import sys
import shutil
import tempfile

PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJ)

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import AIVideoInterpolator as M

failures = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + ("" if cond else "  -> " + str(extra)))
    if not cond:
        failures.append(name)


print("== 1. parse_fps_text ==")
check("60 -> 60/1", M.parse_fps_text("60") == (60.0, "60/1"))
check("59.94 -> 2997/50", M.parse_fps_text("59.94") == (59.94, "2997/50"))
v, rate = M.parse_fps_text("60000/1001")
check("60000/1001 保留分数", rate == "60000/1001" and abs(v - 60000 / 1001) < 1e-9)
check("带空格也能解析", M.parse_fps_text(" 60 ")[0] == 60.0)
for bad in ("", "abc", "0", "-5", "1/0"):
    try:
        M.parse_fps_text(bad)
        check("拒绝 %r" % bad, False)
    except ValueError:
        check("拒绝 %r" % bad, True)

print("== 2. parse_slow_factor ==")
check("空 -> 1.0", M.parse_slow_factor("") == 1.0)
check("2.0 -> 2.0", M.parse_slow_factor("2.0") == 2.0)
check("1.5 -> 1.5", M.parse_slow_factor("1.5") == 1.5)
for bad in ("0.5", "0", "-1", "abc", "17"):
    try:
        M.parse_slow_factor(bad)
        check("拒绝 %r" % bad, False)
    except ValueError:
        check("拒绝 %r" % bad, True)

print("== 3. build_atempo_chain ==")
check("slow=1 无滤镜", M.build_atempo_chain(1.0) == "")
check("slow=2 -> 0.5", M.build_atempo_chain(2.0) == "atempo=0.5")
check("slow=4 -> 0.5,0.5", M.build_atempo_chain(4.0) == "atempo=0.5,atempo=0.5")
check("slow=3 链条", M.build_atempo_chain(3.0) == "atempo=0.5,atempo=0.666667",
      M.build_atempo_chain(3.0))
for sf in (1.5, 2.0, 2.5, 3.0, 4.0, 8.0, 16.0):
    chain = M.build_atempo_chain(sf)
    vals = [float(x.split("=")[1]) for x in chain.split(",") if x]
    prod = 1.0
    for x in vals:
        prod *= x
    ok = vals and min(vals) >= 0.5 - 1e-6 and max(vals) <= 2.0 + 1e-6
    check("slow=%g 每段在 0.5~2.0 且乘积≈1/%g" % (sf, sf),
          ok and abs(prod - 1.0 / sf) < 1e-4, chain)

print("== 4. multiply_rate ==")
check("24000/1001 × 2", M.multiply_rate("24000/1001", 2) == "48000/1001")
check("30000/1001 × 4", M.multiply_rate("30000/1001", 4) == "120000/1001")
check("25/1 × 2", M.multiply_rate("25/1", 2) == "50/1")

print("== 5. fmt_num ==")
check("2.0 -> 2", M.fmt_num(2.0) == "2")
check("1.5 -> 1.5", M.fmt_num(1.5) == "1.5")
check("1.0 -> 1", M.fmt_num(1.0) == "1")
check("1.25 -> 1.25", M.fmt_num(1.25) == "1.25")

print("== 6. estimate_workspace ==")
info = {"duration": 2.0, "fps": 10.0, "width": 320, "height": 240}
need_png, frames, per_png = M.estimate_workspace(info, 2.0, 1_000_000)
need_jpg, _, per_jpg = M.estimate_workspace(info, 2.0, 1_000_000, jpeg=True)
check("帧数 = 2s×10fps = 20", frames == 20, frames)
check("PNG 单帧下限 300 KiB", per_png == 300 * 1024, per_png)
check("JPEG 单帧下限 120 KiB", per_jpg == 120 * 1024, per_jpg)
check("JPEG 估算小于 PNG", need_jpg < need_png, (need_jpg, need_png))
expected = 20 * (1 + 2.0) * per_png + int(1_000_000 * (1 + 0.5 * 2.0))
check("PNG 公式一致", need_png == expected, (need_png, expected))
need_slow, _, _ = M.estimate_workspace(info, 2.0, 1_000_000, slow_factor=2.0)
check("slow_factor 让输出估算变大", need_slow > need_png, (need_slow, need_png))

print("== 7. unique_path ==")
tmp = tempfile.mkdtemp(prefix="aivi_test_")
try:
    base = os.path.join(tmp, "out.mp4")
    check("不存在返回原路径", M.unique_path(base) == base)
    open(base, "wb").close()
    check("存在要加 (1)", M.unique_path(base) == os.path.join(tmp, "out (1).mp4"))
    open(os.path.join(tmp, "out (1).mp4"), "wb").close()
    check("再加 (2)", M.unique_path(base) == os.path.join(tmp, "out (2).mp4"))
finally:
    shutil.rmtree(tmp, ignore_errors=True)

print("== 8. 色彩参数 ==")
ct = " ".join(M.color_tail_args())
check("color_tail_args 含 color_range tv", "-color_range tv" in ct or "-color_range" in ct and "tv" in ct)
check("color_tail_args 含 bt709", "bt709" in ct)
check("滤镜链含 bt709 矩阵和 setparams",
      "out_color_matrix=bt709" in M.COLOR_FIX_FILTER and "setparams" in M.COLOR_FIX_FILTER)

print()
if failures:
    print("FAILED %d: %s" % (len(failures), failures))
    sys.exit(1)
print("ALL PASSED")
