"""AI插帧工具 纯逻辑测试

不跑 RIFE、不调用 FFmpeg、不需要 Vulkan 显卡；
Windows 下会额外用一个 Python 子进程验证「暂停/继续」的进程挂起。
用法：python tests/test_core.py
"""

import os
import sys
import time
import shutil
import tempfile
import threading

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
info_hd = {"duration": 2.0, "fps": 10.0, "width": 1920, "height": 1080}
need_hd, _, per_hd = M.estimate_workspace(info_hd, 2.0, 1_000_000)
need_half, _, per_half = M.estimate_workspace(info_hd, 2.0, 1_000_000, scale=0.5)
check("性能模式 0.5× 单帧估算变小", per_half < per_hd, (per_half, per_hd))
check("性能模式 0.5× 总估算变小", need_half < need_hd, (need_half, need_hd))
check("性能模式 1.0× 与原来一致", M.estimate_workspace(info_hd, 2.0, 1_000_000, scale=1.0)[0] == need_hd)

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
check("color_tail_args 含 x264-params（默认）", "-x264-params" in ct)
ct_hw = " ".join(M.color_tail_args(use_x264=False))
check("硬件编码不带 x264-params", "-x264-params" not in ct_hw)
check("硬件编码仍带 h264_metadata bsf", "h264_metadata" in ct_hw and "bt709" in ct_hw)
check("滤镜链含 bt709 矩阵和 setparams",
      "out_color_matrix=bt709" in M.COLOR_FIX_FILTER and "setparams" in M.COLOR_FIX_FILTER)

print("== 9. 性能模式与缩放 ==")
check("性能档位 0.5", M.PERF_MODES.get("提速（0.5× 分辨率）") == 0.5)
check("性能档位 0.75", M.PERF_MODES.get("均衡（0.75× 分辨率）") == 0.75)
check("1920x1080 → 960x540", M.scaled_dimensions(1920, 1080, 0.5) == (960, 540))
check("1920x1080 → 1440x810", M.scaled_dimensions(1920, 1080, 0.75) == (1440, 810))
w, h = M.scaled_dimensions(1919, 1079, 0.5)
check("奇数尺寸缩放后为偶数", w % 2 == 0 and h % 2 == 0, (w, h))
check("极小尺寸不会变成 0", min(M.scaled_dimensions(3, 3, 0.5)) >= 2)

vf = M.build_merge_filter(2.0, "60/1", (1920, 1080))
check("合并滤镜含 setpts / fps / 放大 / 色彩修正",
      "setpts=2*PTS" in vf and "fps=60/1" in vf
      and "scale=1920:1080" in vf and "out_color_matrix=bt709" in vf)
check("原画质模式不追加放大 scale",
      "scale=1920:1080" not in M.build_merge_filter(2.0, "60/1", None))

print("== 10. 视频编码器参数 ==")
for kind, codec in (("x264_quality", "libx264"), ("x264_fast", "libx264"),
                    ("x264_veryfast", "libx264"), ("h264_qsv", "h264_qsv"),
                    ("h264_nvenc", "h264_nvenc"), ("h264_amf", "h264_amf")):
    args = M.video_encoder_args(kind)
    check("%s 使用 %s" % (kind, codec), args[args.index("-c:v") + 1] == codec, args)
check("x264 质量用 preset medium", "medium" in M.video_encoder_args("x264_quality"))
check("x264 快速用 preset fast", "fast" in M.video_encoder_args("x264_fast"))
check("x264 极速用 preset veryfast", "veryfast" in M.video_encoder_args("x264_veryfast"))
qsv = " ".join(M.video_encoder_args("h264_qsv"))
check("QSV 用 global_quality 而非 -crf", "-global_quality" in qsv and "-crf" not in qsv)
check("QSV 像素格式 nv12", "nv12" in qsv)
try:
    M.video_encoder_args("unknown")
    check("拒绝未知编码器", False)
except ValueError:
    check("拒绝未知编码器", True)

print("== 11. 耗时 / 磁盘判断 ==")
check("1.34 秒", M.format_elapsed(1.34) == "1.3 秒", M.format_elapsed(1.34))
check("65 秒 -> 1 分 05 秒", M.format_elapsed(65) == "1 分 05 秒", M.format_elapsed(65))
check("3600 秒 -> 1 小时 00 分", M.format_elapsed(3600) == "1 小时 00 分", M.format_elapsed(3600))
check("负值按 0", M.format_elapsed(-1) == "0.0 秒", M.format_elapsed(-1))
some_dir = tempfile.mkdtemp(prefix="aivi_vol_")
try:
    check("同目录同盘", M.same_volume(some_dir, some_dir))
    if os.name == "nt":
        check("C 盘与 D 盘不同盘", not M.same_volume("C:\\x", "D:\\x"))
        check("盘符大小写不敏感", M.same_volume("C:\\x", "c:\\y"))
finally:
    shutil.rmtree(some_dir, ignore_errors=True)

print("== 12. 省空间流水线辅助 ==")
check("解析 PNG done 行", M.parse_rife_done_index(
    "a.png b.png 0.500000 -> C:/tmp/out/00000001.png done") == 1)
check("解析 JPG done 行", M.parse_rife_done_index(
    r"C:\a.png C:\b.png 0.500000 -> C:\tmp\out\00000002.jpg done") == 2)
check("忽略非 done 行", M.parse_rife_done_index("error: invalid input") is None)
check("忽略末尾多余字符", M.parse_rife_done_index(
    "a.png b.png 0.500000 -> 00000003.png done extra") is None)

order = M.FrameOrderBuffer(5)
check("首帧到达即放行", order.add(1) == [1])
check("后续帧乱序先扣住", order.add(3) == [])
check("缺号补齐后按序连放", order.add(2) == [2, 3])
check("重复帧不会重复放行", order.add(3) == [])
check("尾帧补齐后完成", order.add(4) == [4] and order.add(5) == [5]
      and order.complete)
check("超范围帧号被忽略", M.FrameOrderBuffer(2).add(99) == [])

stream_bytes, buffer_frames = M.estimate_stream_temp_bytes(100, 2.0, 1000)
check("2x 流式缓冲至少 30 帧", buffer_frames == 30, buffer_frames)
check("2x 流式估算 = 输入 + 缓冲", stream_bytes == 130 * 1000, stream_bytes)
stream_bytes_4x, buffer_frames_4x = M.estimate_stream_temp_bytes(100, 4.0, 1000)
check("4x 流式缓冲仍至少 30 帧", buffer_frames_4x == 30, buffer_frames_4x)
check("流式估算远小于原方案",
      stream_bytes_4x < 100 * (1 + 4.0) * 1000, stream_bytes_4x)
_, big_buffer = M.estimate_stream_temp_bytes(1000, 4.0, 1000)
check("长视频 5% 缓冲 > 最低 30 帧", big_buffer == 200, big_buffer)

print("== 13. 暂停 / 继续 ==")
if os.name != "nt":
    print("  skip: 仅 Windows 验证进程挂起")
else:
    class DummyPauseApp:
        """绕开 Tk，只复用真实的暂停/子进程控制逻辑"""

        def __init__(self):
            self._paused = False
            self._ctrl_cond = threading.Condition()
            self.is_running = True
            self.current_process = None
            self._active_processes = []
            self._fatal_error = None

        def log(self, msg):
            pass

        def _ui(self, fn):
            pass

        def _apply_pause_ui(self, paused):
            pass

        def _apply_progress(self, value):
            pass

        _pause_task = M.InterpolatorApp._pause_task
        _resume_task = M.InterpolatorApp._resume_task
        _toggle_pause = M.InterpolatorApp._toggle_pause
        _wait_if_paused = M.InterpolatorApp._wait_if_paused
        _get_startupinfo = M.InterpolatorApp._get_startupinfo
        _terminate = M.InterpolatorApp._terminate
        _run_subprocess = M.InterpolatorApp._run_subprocess
        _register_process = M.InterpolatorApp._register_process
        _unregister_process = M.InterpolatorApp._unregister_process
        _set_fatal_error = M.InterpolatorApp._set_fatal_error

    dummy = DummyPauseApp()
    ticks = [0]
    ticks_lock = threading.Lock()
    worker_errors = []

    def on_tick(line):
        if line.strip() == "tick":
            with ticks_lock:
                ticks[0] += 1

    def worker():
        try:
            dummy._run_subprocess(
                [sys.executable, "-c",
                 "import time\nwhile True:\n    print('tick', flush=True)\n"
                 "    time.sleep(0.05)\n"],
                on_tick)
        except SystemExit:
            pass
        except Exception as e:
            worker_errors.append(e)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    deadline = time.time() + 8
    while time.time() < deadline:
        with ticks_lock:
            if ticks[0] >= 3:
                break
        time.sleep(0.05)
    check("子进程已经开始输出", ticks[0] >= 3, ticks[0])

    dummy._pause_task()
    time.sleep(0.6)  # 让暂停前已经进入管道的少量输出先排空
    with ticks_lock:
        paused_count_1 = ticks[0]
    time.sleep(0.5)
    with ticks_lock:
        paused_count_2 = ticks[0]
    check("挂起后不再产生新输出", paused_count_1 == paused_count_2,
          (paused_count_1, paused_count_2))

    dummy._resume_task()
    deadline = time.time() + 5
    while time.time() < deadline:
        with ticks_lock:
            if ticks[0] > paused_count_2:
                break
        time.sleep(0.05)
    with ticks_lock:
        resumed_count = ticks[0]
    check("继续后恢复输出", resumed_count > paused_count_2, resumed_count)

    dummy._pause_task()
    time.sleep(0.2)
    with dummy._ctrl_cond:
        dummy.is_running = False
        dummy._paused = False
        dummy._ctrl_cond.notify_all()
    t.join(3)
    check("暂停中停止可以退出", not t.is_alive())
    check("子进程线程没有异常", not worker_errors, worker_errors)

print()
if failures:
    print("FAILED %d: %s" % (len(failures), failures))
    sys.exit(1)
print("ALL PASSED")
