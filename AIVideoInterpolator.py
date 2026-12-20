"""AI插帧工具 v1.7

流程：FFmpeg 拆帧 → RIFE 插帧 → FFmpeg 合成（H.264 重编码 + 原音频/字幕）

v1.7 新增：
  · 省空间流水线：RIFE 每写出一个输出帧就按序号送入 FFmpeg image2pipe，编码进 .part 后删除该帧
  · 可选开启；输入帧仍需先全部拆完；暂停/继续/停止同时作用于 RIFE 与编码器

v1.6 新增：
  · 暂停 / 继续按钮：挂起当前 FFmpeg / RIFE 子进程，不占用 CPU/GPU；可随时恢复或停止

v1.5 性能优化：
  · 性能模式：RIFE 可按 0.75× / 0.5× 分辨率插帧，合成时放大回原分辨率（画质会变软）
  · 视频编码器可选 x264 质量/快速/极速，或自动检测 NVENC/QSV/AMF 硬件编码
  · 临时目录可选；RIFE 结束后先释放拆帧临时目录，给合成阶段腾空间
  · 记录拆帧 / 插帧 / 合成各阶段耗时
  · 沿用 v1.4：时间轴拉长、仅拉长/封装、JPEG 中间帧、bt709 色彩修正、线程安全 UI
"""

import os
import sys
import re
import json
import time
import queue
import ctypes
import shutil
import tempfile
import subprocess
import threading
from tkinter import filedialog, messagebox

import customtkinter as ctk

ctk.set_appearance_mode("System")
ctk.set_default_color_theme("blue")

APP_TITLE = "AI插帧工具"
APP_VERSION = "1.7"

# 暂停/继续：Windows 下直接挂起/恢复当前 FFmpeg / RIFE 进程的线程。
# 只挂起子进程，不阻塞界面线程；不结束时由停止流程照常 TerminateProcess。
def _windows_process_control(proc, resume):
    if os.name != "nt":
        raise RuntimeError("暂停/继续功能仅支持 Windows")
    ntdll = ctypes.WinDLL("ntdll")
    func = ntdll.NtResumeProcess if resume else ntdll.NtSuspendProcess
    func.argtypes = [ctypes.c_void_p]
    func.restype = ctypes.c_long
    status = func(ctypes.c_void_p(int(proc._handle)))
    if status != 0:
        raise OSError("NTSTATUS 0x%08X" % (status & 0xFFFFFFFF))


def suspend_process(proc):
    """挂起整个子进程（FFmpeg / RIFE）"""
    _windows_process_control(proc, resume=False)


def resume_process(proc):
    """恢复被 suspend_process() 挂起的子进程"""
    _windows_process_control(proc, resume=True)


# 性能模式（只影响 RIFE 插帧的分辨率；最终合成仍放大回源分辨率）
PERF_MODES = {
    "原画质（1.0×）": 1.0,
    "均衡（0.75× 分辨率）": 0.75,
    "提速（0.5× 分辨率）": 0.5,
}

ENCODER_MODES = {
    "x264 质量（默认）": "x264_quality",
    "x264 快速": "x264_fast",
    "x264 极速": "x264_veryfast",
    "硬件编码（自动检测）": "hardware",
}

HARDWARE_ENCODERS = ("h264_nvenc", "h264_qsv", "h264_amf")

ENCODER_LABELS = {
    "x264_quality": "x264 质量（CRF 20，preset medium）",
    "x264_fast": "x264 快速（CRF 20，preset fast）",
    "x264_veryfast": "x264 极速（CRF 20，preset veryfast）",
    "h264_nvenc": "NVIDIA NVENC",
    "h264_qsv": "Intel QSV",
    "h264_amf": "AMD AMF",
}


def resource_path(relative_path):
    if hasattr(sys, "_MEIPASS"):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(os.path.abspath("."), relative_path)


def unique_path(path):
    """输出已存在时加 (1)、(2)…，不静默覆盖"""
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    i = 1
    while os.path.exists("%s (%d)%s" % (base, i, ext)):
        i += 1
    return "%s (%d)%s" % (base, i, ext)


def fmt_num(value):
    """2.0 -> '2'，1.5 -> '1.5'"""
    return ("%.4f" % float(value)).rstrip("0").rstrip(".")


def fps_tag_text(fps):
    """60.0 -> '60'，59.94 -> '59.94'"""
    return ("%.2f" % float(fps)).rstrip("0").rstrip(".")


def format_elapsed(seconds):
    """耗时显示：小于 1 小时用「分 秒」，更大用「小时 分」"""
    try:
        seconds = max(0.0, float(seconds))
    except (TypeError, ValueError):
        seconds = 0.0
    if seconds < 60:
        return "%.1f 秒" % seconds
    total = int(round(seconds))
    minutes, sec = divmod(total, 60)
    if minutes < 60:
        return "%d 分 %02d 秒" % (minutes, sec)
    hours, minutes = divmod(minutes, 60)
    return "%d 小时 %02d 分" % (hours, minutes)


def scaled_dimensions(width, height, scale):
    """按比例缩小并取偶数宽高（libx264 / nv12 要求偶数）"""
    w = max(2, int(round(float(width) * float(scale))))
    h = max(2, int(round(float(height) * float(scale))))
    w -= w % 2
    h -= h % 2
    return max(2, w), max(2, h)


def parse_fps_text(text):
    """解析自定义目标帧率，返回 (float, 分数串)；支持 60 / 59.94 / 60000/1001"""
    from fractions import Fraction
    t = (text or "").strip().replace(" ", "")
    if not t:
        raise ValueError("帧率为空")
    try:
        fr = Fraction(t)
    except (ValueError, ZeroDivisionError):
        raise ValueError("无法解析 %r" % (text,))
    if fr <= 0:
        raise ValueError("帧率必须是正数")
    return float(fr), "%d/%d" % (fr.numerator, fr.denominator)


def parse_slow_factor(text):
    """解析时间轴拉长倍率（>= 1.0）；空值按 1.0"""
    t = (text or "").strip()
    if not t:
        return 1.0
    try:
        v = float(t)
    except ValueError:
        raise ValueError("时间轴拉长倍率要填数字，例如 1.0 或 2.0")
    if v != v or v in (float("inf"), float("-inf")):
        raise ValueError("时间轴拉长倍率不合法")
    if v < 1.0:
        raise ValueError("时间轴拉长倍率必须 ≥ 1.0（1.0 表示不拉长）")
    if v > 16.0:
        raise ValueError("时间轴拉长倍率最大支持 16")
    return v


def build_atempo_chain(slow_factor):
    """slow_factor 倍时长对应的 atempo 链。

    atempo 单次合法范围 0.5~2.0；拉长 2 倍要去 1/2 = 0.5，
    拉长 4 倍要去 0.25 -> 串联 atempo=0.5,atempo=0.5。
    """
    if slow_factor <= 1.0001:
        return ""
    target = 1.0 / slow_factor          # 让音频时长 = slow_factor 倍
    parts = []
    while target < 0.5 - 1e-9:
        parts.append("atempo=0.5")
        target /= 0.5
    while target > 2.0 + 1e-9:
        parts.append("atempo=2.0")
        target /= 2.0
    if abs(target - 1.0) > 1e-6:
        if abs(target - 0.5) < 1e-6:
            parts.append("atempo=0.5")
        else:
            parts.append("atempo=%.6f" % target)
    return ",".join(parts)


def multiply_rate(rate, multiplier):
    """帧率分数串 × 整数倍率，保留精度（24000/1001 × 2 → 48000/1001）"""
    from fractions import Fraction
    try:
        fr = Fraction(rate) * int(multiplier)
        return "%d/%d" % (fr.numerator, fr.denominator)
    except (ValueError, ZeroDivisionError):
        return "%.6f" % (float(rate) * multiplier)


def video_encoder_args(kind):
    """返回视频编码器参数；kind 见 ENCODER_LABELS"""
    if kind == "x264_quality":
        return ["-c:v", "libx264", "-crf", "20", "-preset", "medium", "-pix_fmt", "yuv420p"]
    if kind == "x264_fast":
        return ["-c:v", "libx264", "-crf", "20", "-preset", "fast", "-pix_fmt", "yuv420p"]
    if kind == "x264_veryfast":
        return ["-c:v", "libx264", "-crf", "20", "-preset", "veryfast", "-pix_fmt", "yuv420p"]
    if kind == "h264_qsv":
        return ["-c:v", "h264_qsv", "-preset", "medium", "-global_quality", "20", "-pix_fmt", "nv12"]
    if kind == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-tune", "hq", "-rc", "vbr",
                "-cq", "20", "-b:v", "0", "-pix_fmt", "yuv420p"]
    if kind == "h264_amf":
        return ["-c:v", "h264_amf", "-quality", "quality", "-rc", "cqp",
                "-qp_i", "20", "-qp_p", "22", "-qp_b", "24", "-pix_fmt", "nv12"]
    raise ValueError("未知编码器: %s" % kind)


def color_tail_args(use_x264=True):
    """输出色彩标签（bt709 + limited range），和 scale 滤镜配套。

    只传 -color_primaries/-color_trc 时 ffmpeg 写不出来（实测 primaries/trc 仍是 unknown），
    libx264 用 -x264-params、硬件编码用 h264_metadata bsf 强制写 H.264 VUI。
    """
    args = ["-color_range", "tv", "-colorspace", "bt709",
            "-color_primaries", "bt709", "-color_trc", "bt709"]
    if use_x264:
        args += ["-x264-params", "colorprim=bt709:transfer=bt709:colormatrix=bt709"]
    # PNG 中间帧自带 sRGB(iec61966-2-1) transfer 标签，会在编码时盖掉 -color_trc，
    # 所以最后用 h264_metadata 把 VUI 里的三项强制改写成 bt709
    args += ["-bsf:v",
             "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:video_full_range_flag=0"]
    return args


COLOR_FIX_FILTER = ("scale=out_range=tv:out_color_matrix=bt709,"
                    "setparams=range=limited:color_primaries=bt709:"
                    "color_trc=bt709:colorspace=bt709")


def build_merge_filter(slow_factor, target_rate, upscale_size=None):
    """RIFE 合成阶段的视频滤镜链；性能模式在合成时放大回原分辨率"""
    parts = []
    if slow_factor > 1:
        parts.append("setpts=%s*PTS" % fmt_num(slow_factor))
        parts.append("fps=%s" % target_rate)
    if upscale_size:
        parts.append("scale=%d:%d:flags=bicubic" % (int(upscale_size[0]), int(upscale_size[1])))
    parts.append(COLOR_FIX_FILTER)
    return ",".join(parts)


def same_volume(path_a, path_b):
    """两个路径是否在同一盘（Windows 下按盘符 / UNC 共享名比较）"""
    try:
        a = os.path.normcase(os.path.splitdrive(os.path.abspath(path_a))[0])
        b = os.path.normcase(os.path.splitdrive(os.path.abspath(path_b))[0])
        return a == b
    except Exception:
        return False


def estimate_workspace(info, ratio, video_size, jpeg=False, slow_factor=1.0, scale=1.0):
    """粗估临时帧 + 输出需要多少字节；返回 (总字节, 帧数, 单帧估算字节)

    PNG：约 0.6 字节/像素（1080p ≈ 1.2 MiB/帧）
    JPEG：约 0.15 字节/像素（1080p ≈ 0.3 MiB/帧，省 70% 左右）
    scale 小于 1 时，临时帧按缩小后的分辨率估算（性能模式）。
    """
    frames = int(info.get("duration", 0) * info.get("fps", 0)) if info.get("duration") else 0
    frames = max(frames, 1)
    try:
        scale = float(scale)
    except (TypeError, ValueError):
        scale = 1.0
    px = max(1, int(info.get("width", 0)) * int(info.get("height", 0)))
    px = max(1, int(px * scale * scale))
    if jpeg:
        per_frame = max(120 * 1024, int(px * 0.15))
    else:
        per_frame = max(300 * 1024, int(px * 0.6))
    temp_need = frames * (1 + ratio) * per_frame   # 输入帧 + 输出帧
    out_need = int(video_size * (1 + 0.5 * ratio) * slow_factor)
    return temp_need + out_need, frames, per_frame


def parse_rife_done_index(line):
    """从 RIFE -v 的 `... -> 00000001.png done` 行解析帧号；解析不了返回 None"""
    if not line:
        return None
    m = re.search(r"(\d{8})\.(?:png|jpe?g|webp)\s+done\s*$", line.rstrip(), re.I)
    if not m:
        return None
    try:
        index = int(m.group(1))
    except (TypeError, ValueError):
        return None
    return index if index > 0 else None


class FrameOrderBuffer:
    """把 RIFE 乱序完成的输出帧按 1..total 的顺序放出。

    只记录已完成的帧号；RIFE 的 save 线程可能乱序完成，必须等齐前序帧
    才能把图片依次送入 FFmpeg 的 image2pipe。
    """

    def __init__(self, total):
        self.total = max(0, int(total))
        self.next_index = 1
        self.received = set()

    def add(self, index):
        try:
            index = int(index)
        except (TypeError, ValueError):
            return []
        if index < 1 or index > self.total or index in self.received:
            return []
        self.received.add(index)
        ready = []
        while self.next_index in self.received:
            ready.append(self.next_index)
            self.next_index += 1
        return ready

    @property
    def complete(self):
        return self.next_index > self.total


def estimate_stream_temp_bytes(frames, ratio, per_frame):
    """省空间模式的临时帧估算：输入帧 + 少量输出重排/编码缓冲。

    返回 (临时字节估算, 估算缓冲帧数)。缓冲按输出帧数的 5% 且至少 30 帧计算；
    如果 CPU 编码明显慢于 RIFE，实际缓冲可能继续增长，因此这只是提示值。
    """
    frames = max(1, int(frames))
    total_out = max(2, int(round(frames * float(ratio))))
    buffer_frames = min(total_out, max(30, int(total_out * 0.05 + 0.999)))
    return (frames + buffer_frames) * int(per_frame), buffer_frames


class StreamingEncoder:
    """RIFE 边输出边编码的 FFmpeg 控制对象。

    FFmpeg 以 image2pipe 从 stdin 连续读取 RIFE 写出的图片，编码到 .part。
    图片按帧号顺序写入；写入成功后删除该图片。进程登记到主程序，因此
    「暂停/继续/停止/退出」会同时作用于 RIFE 和这里这个编码进程。
    """

    def __init__(self, app, cmd, frame_path, total_frames, progress_cb=None):
        self.app = app
        self.cmd = cmd
        self.frame_path = frame_path
        self.total_frames = int(total_frames)
        self.progress_cb = progress_cb
        self.proc = None
        self._queue = queue.Queue()
        self._tail = []
        self._tail_lock = threading.Lock()
        self._error = None
        self._abort_event = threading.Event()
        self._closing = threading.Event()
        self._feeder_done = threading.Event()
        self._reader_done = threading.Event()
        self._monitor_done = threading.Event()
        self._reader_thread = None
        self._feeder_thread = None
        self._monitor_thread = None
        self._wrote = 0
        self._deleted = 0
        self._registered = False

    def start(self):
        self.app._wait_if_paused()
        try:
            self.proc = subprocess.Popen(
                self.cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                bufsize=1024 * 1024,
                startupinfo=self.app._get_startupinfo())
        except OSError as e:
            raise RuntimeError("无法启动 %s: %s" % (os.path.basename(self.cmd[0]), e))
        self.app._register_process(self.proc)
        self._registered = True
        self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
        self._feeder_thread = threading.Thread(target=self._feeder_loop, daemon=True)
        self._monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True)
        self._reader_thread.start()
        self._feeder_thread.start()
        self._monitor_thread.start()

    def submit(self, index):
        self._queue.put(int(index))

    def finish(self):
        self._queue.put(None)

    def _append_tail(self, line):
        with self._tail_lock:
            self._tail.append(line)
            if len(self._tail) > 12:
                self._tail = self._tail[-12:]

    def _tail_text(self):
        with self._tail_lock:
            return "\n".join(self._tail[-6:])

    def _fail(self, message):
        if self._abort_event.is_set():
            return
        if self._error is None:
            self._error = message
        self.app._set_fatal_error(message)
        self._abort_event.set()
        if self.proc is not None:
            self.app._terminate(self.proc)

    def _reader_loop(self):
        try:
            for raw in self.proc.stderr:
                line = raw.decode("utf-8", "replace").strip()
                if line:
                    self._append_tail(line)
        except Exception:
            pass
        finally:
            self._reader_done.set()

    def _feeder_loop(self):
        try:
            while not self._abort_event.is_set() and self.app.is_running:
                try:
                    item = self._queue.get(timeout=0.2)
                except queue.Empty:
                    if self.proc.poll() is not None:
                        if not self._closing.is_set():
                            raise RuntimeError("FFmpeg 编码器提前退出")
                        break
                    continue
                if item is None:
                    self._closing.set()
                    break
                path = self.frame_path(item)
                with open(path, "rb") as frame_file:
                    while True:
                        chunk = frame_file.read(1024 * 1024)
                        if not chunk:
                            break
                        self.proc.stdin.write(chunk)
                self.proc.stdin.flush()
                self._wrote += 1
                try:
                    os.remove(path)
                    self._deleted += 1
                except OSError:
                    pass
                if self.progress_cb:
                    try:
                        self.progress_cb(self._wrote, self.total_frames)
                    except Exception:
                        pass
        except Exception as e:
            if self.app.is_running and not self._abort_event.is_set():
                tail = self._tail_text()
                self._fail("编码器写入失败: %s%s"
                           % (e, ("\n" + tail) if tail else ""))
        finally:
            try:
                if self.proc is not None and self.proc.stdin is not None:
                    self.proc.stdin.close()
            except Exception:
                pass
            self._feeder_done.set()

    def _monitor_loop(self):
        try:
            while True:
                rc = self.proc.poll()
                if rc is not None:
                    self._reader_done.wait(timeout=1.0)
                    if (not self._closing.is_set() and not self._abort_event.is_set()
                            and self.app.is_running):
                        tail = self._tail_text()
                        self._fail("FFmpeg 编码器提前退出 (code=%s)%s"
                                   % (rc, ("\n" + tail) if tail else ""))
                    break
                if not self.app.is_running:
                    self._abort_event.set()
                    self.app._terminate(self.proc)
                    break
                if self._abort_event.is_set():
                    self.app._terminate(self.proc)
                    break
                time.sleep(0.2)
        finally:
            self._monitor_done.set()

    def wait(self):
        """RIFE 已结束且所有帧都已 submit 后调用；等待 FFmpeg 编码完成"""
        self._feeder_done.wait()
        try:
            self.proc.wait(timeout=5)
        except Exception:
            self.app._terminate(self.proc)
        self._reader_done.wait(timeout=5)
        self._monitor_done.wait(timeout=5)
        if self.proc is not None:
            self.app._unregister_process(self.proc)
        if self._error:
            raise RuntimeError(self._error)
        if not self.app.is_running:
            raise SystemExit
        if self.proc.returncode != 0:
            tail = self._tail_text()
            raise RuntimeError("FFmpeg 编码器异常退出 (code=%s)%s"
                               % (self.proc.returncode,
                                  ("\n" + tail) if tail else ""))
        if self._wrote != self.total_frames:
            raise RuntimeError("省空间模式只送入了 %d/%d 帧，输出不完整"
                               % (self._wrote, self.total_frames))
        return self._wrote, self._deleted

    def abort(self):
        """停止或异常收尾：结束编码器，释放线程与进程登记"""
        self._abort_event.set()
        if self.proc is not None and self.proc.poll() is None:
            self.app._terminate(self.proc)
        for thread in (self._feeder_thread, self._reader_thread, self._monitor_thread):
            if thread is not None and thread is not threading.current_thread():
                try:
                    thread.join(timeout=3)
                except Exception:
                    pass
        if self.proc is not None:
            self.app._unregister_process(self.proc)


class InterpolatorApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("%s v%s" % (APP_TITLE, APP_VERSION))
        # 标题栏/任务栏图标；源码运行且缺少图标文件时不致命
        try:
            self.iconbitmap(resource_path("favicon.ico"))
        except Exception:
            pass
        self.geometry("700x690")
        self.resizable(False, False)

        self.video_path = ctk.StringVar()
        self.multiplier_var = ctk.StringVar(value="2倍 (30fps -> 60fps)")
        self.frame_format = ctk.StringVar(value="PNG（无损，原方案）")
        self.target_fps = ctk.StringVar(value="")
        self.slow_factor = ctk.StringVar(value="1.0")
        self.skip_rife_var = ctk.BooleanVar(value=False)
        self.perf_mode = ctk.StringVar(value="原画质（1.0×）")
        self.encoder_mode = ctk.StringVar(value="x264 质量（默认）")
        self.temp_dir = ctk.StringVar(value="")
        self.stream_mode = ctk.BooleanVar(value=False)
        self.is_running = False
        self.current_process = None
        self._active_processes = []
        self.temp_dirs = []
        self._settings_win = None
        self._hw_encoder_cache = None
        # 任务控制：暂停标志、子进程集合、跨线程错误共用一个 Condition
        self._paused = False
        self._fatal_error = None
        self._ctrl_cond = threading.Condition()

        self.log_queue = queue.Queue()
        self.ui_queue = queue.Queue()

        self._build_ui()
        self.after(100, self._drain_queues)

    # ================= UI =================
    def _build_ui(self):
        ctk.CTkLabel(self, text="🎬 %s  v%s" % (APP_TITLE, APP_VERSION),
                     font=ctk.CTkFont(size=24, weight="bold")).pack(pady=(12, 8))

        frame_file = ctk.CTkFrame(self, fg_color="transparent")
        frame_file.pack(fill="x", padx=20, pady=4)
        self.entry_file = ctk.CTkEntry(frame_file, textvariable=self.video_path, width=480,
                                       placeholder_text="请选择要插帧的视频...")
        self.entry_file.pack(side="left", padx=(0, 10))
        ctk.CTkButton(frame_file, text="📁 浏览", width=100, command=self._select_video).pack(side="left")

        frame_settings = ctk.CTkFrame(self, fg_color="transparent")
        frame_settings.pack(fill="x", padx=20, pady=6)
        ctk.CTkLabel(frame_settings, text="插帧倍率:").pack(side="left")
        ctk.CTkOptionMenu(frame_settings,
                          values=["2倍 (30fps -> 60fps)", "4倍 (15fps -> 60fps)"],
                          variable=self.multiplier_var, width=200).pack(side="left", padx=(5, 20))
        ctk.CTkLabel(frame_settings, text="提示: 输出体积可能大增，请确保空间充足",
                     text_color="gray").pack(side="left")

        frame_fmt = ctk.CTkFrame(self, fg_color="transparent")
        frame_fmt.pack(fill="x", padx=20, pady=(0, 2))
        ctk.CTkLabel(frame_fmt, text="中间帧格式:").pack(side="left")
        self.opt_frame_format = ctk.CTkOptionMenu(
            frame_fmt,
            values=["PNG（无损，原方案）", "JPEG（省空间，轻微有损）"],
            variable=self.frame_format, width=230)
        self.opt_frame_format.pack(side="left", padx=(5, 12))
        ctk.CTkLabel(frame_fmt, text="JPEG 中间帧可省 60~75% 临时空间",
                     text_color="gray").pack(side="left")

        frame_fps = ctk.CTkFrame(self, fg_color="transparent")
        frame_fps.pack(fill="x", padx=20, pady=(0, 2))
        ctk.CTkLabel(frame_fps, text="自定义目标帧率:").pack(side="left")
        self.entry_fps = ctk.CTkEntry(frame_fps, textvariable=self.target_fps,
                                      width=90, placeholder_text="如 60")
        self.entry_fps.pack(side="left", padx=(5, 6))
        ctk.CTkLabel(frame_fps,
                     text="fps（留空 = 按上面的倍率；可填 60 / 59.94 / 60000/1001）",
                     text_color="gray").pack(side="left")

        frame_slow = ctk.CTkFrame(self, fg_color="transparent")
        frame_slow.pack(fill="x", padx=20, pady=(2, 2))
        ctk.CTkLabel(frame_slow, text="时间轴拉长倍率:").pack(side="left")
        self.entry_slow = ctk.CTkEntry(frame_slow, textvariable=self.slow_factor,
                                       width=70, placeholder_text="1.0")
        self.entry_slow.pack(side="left", padx=(5, 6))
        ctk.CTkLabel(frame_slow, text="（2.0 = 0.5x 慢放）",
                     text_color="gray").pack(side="left")
        self.chk_skip_rife = ctk.CTkCheckBox(
            frame_slow, text="仅拉长时间轴/封装（跳过 RIFE 插帧）",
            variable=self.skip_rife_var)
        self.chk_skip_rife.pack(side="left", padx=(12, 0))

        frame_btn = ctk.CTkFrame(self, fg_color="transparent")
        frame_btn.pack(pady=(4, 6))
        self.btn_start = ctk.CTkButton(frame_btn, text="🚀 开始 AI 插帧",
                                       font=ctk.CTkFont(size=16, weight="bold"),
                                       height=40, width=220, command=self._start_task)
        self.btn_start.pack(side="left", padx=(0, 10))
        self.btn_stop = ctk.CTkButton(frame_btn, text="⏹ 停止", height=40, width=100,
                                      fg_color="#8B0000", state="disabled",
                                      command=self._stop_task)
        self.btn_stop.pack(side="left")
        self.btn_pause = ctk.CTkButton(frame_btn, text="⏸ 暂停", height=40, width=100,
                                       fg_color="#9A6700", hover_color="#7D5300",
                                       state="disabled", command=self._toggle_pause)
        self.btn_pause.pack(side="left", padx=(10, 0))
        self.btn_settings = ctk.CTkButton(frame_btn, text="⚙ 设置", height=40, width=100,
                                          fg_color="#555555", hover_color="#444444",
                                          command=self._open_perf_settings)
        self.btn_settings.pack(side="left", padx=(10, 0))

        self.progress_bar = ctk.CTkProgressBar(self, width=600)
        self.progress_bar.pack(pady=(4, 2))
        self.progress_bar.set(0)
        self.lbl_pct = ctk.CTkLabel(self, text="", text_color="gray")
        self.lbl_pct.pack(pady=(0, 6))

        self.log_box = ctk.CTkTextbox(self, height=185, width=620, font=("Consolas", 12),
                                      text_color="#00FF00", fg_color="#1E1E1E")
        self.log_box.pack(padx=20, pady=(5, 16), fill="both", expand=True)
        self.log("系统就绪。v%s\n" % APP_VERSION)
        self.log("【⚠️ 警告】AI 插帧会把视频拆成几万张图片帧，极耗 CPU/GPU 和磁盘空间。\n")
        self.log("提示：拆帧/插帧/合成三个阶段都有进度，结束或出错会在这里显示。\n")
        self.log("v1.7：新增「省空间流水线」——RIFE 输出帧边生成边送入 FFmpeg 编码，消费后即删除。\n")
        self.log("v1.6：新增「暂停 / 继续」按钮，会挂起当前 FFmpeg / RIFE 进程；停止仍会直接结束任务。\n")
        self.log("v1.5：新增「性能模式」「硬件编码」「临时目录」与阶段耗时日志。\n")

    # ================= 线程安全 UI =================
    def log(self, msg):
        self.log_queue.put(msg)

    def _ui(self, fn):
        self.ui_queue.put(fn)

    def _drain_queues(self):
        while not self.log_queue.empty():
            try:
                msg = self.log_queue.get_nowait()
            except queue.Empty:
                break
            try:
                self.log_box.insert("end", msg + "\n")
                self.log_box.see("end")
            except Exception:
                pass
        while not self.ui_queue.empty():
            try:
                fn = self.ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception:
                pass
        self.after(100, self._drain_queues)

    def _set_progress(self, value):
        value = max(0.0, min(1.0, float(value)))
        self._ui(lambda v=value: self._apply_progress(v))

    def _apply_progress(self, value):
        try:
            self.progress_bar.set(value)
            suffix = "（已暂停）" if self._paused else ""
            self.lbl_pct.configure(text="%.0f%%%s" % (value * 100, suffix))
        except Exception:
            pass

    def _select_video(self):
        path = filedialog.askopenfilename(
            title="选择视频", filetypes=[("Video files", "*.mp4 *.mkv *.avi *.mov *.flv *.ts *.webm")])
        if path:
            self.video_path.set(path)
            self.log(f"[*] 已选择视频: {os.path.basename(path)}")

    # ================= 性能 / 编码 / 临时目录设置 =================
    def _open_perf_settings(self):
        if self.is_running:
            return
        if self._settings_win is not None:
            try:
                if self._settings_win.winfo_exists():
                    self._settings_win.lift()
                    self._settings_win.focus_force()
                    return
            except Exception:
                pass
            self._settings_win = None

        win = ctk.CTkToplevel(self)
        self._settings_win = win
        win.title("性能 / 编码 / 省空间设置")
        win.resizable(False, False)
        try:
            win.iconbitmap(resource_path("favicon.ico"))
        except Exception:
            pass
        win.transient(self)

        perf_var = ctk.StringVar(value=self.perf_mode.get())
        enc_var = ctk.StringVar(value=self.encoder_mode.get())
        temp_var = ctk.StringVar(value=self.temp_dir.get())
        stream_var = ctk.BooleanVar(value=bool(self.stream_mode.get()))

        body = ctk.CTkFrame(win, fg_color="transparent")
        body.pack(fill="both", expand=True, padx=22, pady=(16, 6))
        body.grid_columnconfigure(1, weight=1)

        ctk.CTkLabel(body, text="性能模式（RIFE）:").grid(row=0, column=0, sticky="w", pady=5)
        ctk.CTkOptionMenu(body, values=list(PERF_MODES.keys()), variable=perf_var,
                          width=300).grid(row=0, column=1, sticky="w", padx=10, pady=5)
        ctk.CTkLabel(
            body,
            text="只影响 RIFE 插帧：按较低分辨率插帧，合成时放大回原分辨率。"
                 "0.75× / 0.5× 能明显减少 GPU 推理量，但画面细节会变软。",
            text_color="gray", justify="left", anchor="w", wraplength=575).grid(
                row=1, column=0, columnspan=2, sticky="w", pady=(0, 8))

        ctk.CTkLabel(body, text="视频编码器:").grid(row=2, column=0, sticky="w", pady=5)
        ctk.CTkOptionMenu(body, values=list(ENCODER_MODES.keys()), variable=enc_var,
                          width=300).grid(row=2, column=1, sticky="w", padx=10, pady=5)
        ctk.CTkLabel(
            body,
            text="「硬件编码」自动检测 NVIDIA NVENC / Intel QSV / AMD AMF，"
                 "不可用时回退 x264 快速。硬件编码的画质、体积与 x264 略有差异。",
            text_color="gray", justify="left", anchor="w", wraplength=575).grid(
                row=3, column=0, columnspan=2, sticky="w", pady=(0, 8))

        ctk.CTkLabel(body, text="临时目录:").grid(row=4, column=0, sticky="w", pady=5)
        temp_row = ctk.CTkFrame(body, fg_color="transparent")
        temp_row.grid(row=4, column=1, sticky="ew", padx=10, pady=5)

        def browse_temp():
            start = temp_var.get().strip()
            if not start or not os.path.isdir(start):
                vid = self.video_path.get().strip()
                start = os.path.dirname(vid) if vid else os.path.expanduser("~")
                if not os.path.isdir(start):
                    start = os.path.expanduser("~")
            picked = filedialog.askdirectory(parent=win, title="选择临时目录", initialdir=start)
            if picked:
                temp_var.set(picked)

        temp_entry = ctk.CTkEntry(temp_row, textvariable=temp_var, width=300,
                                  placeholder_text="留空 = 视频所在目录")
        temp_entry.pack(side="left")
        ctk.CTkButton(temp_row, text="浏览...", width=70, command=browse_temp).pack(
            side="left", padx=(8, 0))
        ctk.CTkButton(temp_row, text="默认", width=55, fg_color="#666666", hover_color="#555555",
                      command=lambda: temp_var.set("")).pack(side="left", padx=(6, 0))
        ctk.CTkLabel(
            body,
            text="临时帧可能很大，建议选空间充足、速度快的本地盘（不要用网络盘）。"
                 "拆帧/插帧的临时帧都放这个目录；最终视频仍输出到源视频同目录。",
            text_color="gray", justify="left", anchor="w", wraplength=575).grid(
                row=5, column=0, columnspan=2, sticky="w", pady=(0, 8))

        ctk.CTkLabel(body, text="省空间流水线:").grid(row=6, column=0, sticky="w", pady=5)
        ctk.CTkCheckBox(
            body, text="边插边编码（仅 RIFE 模式，可省大部分输出帧空间）",
            variable=stream_var).grid(row=6, column=1, sticky="w", padx=10, pady=5)
        ctk.CTkLabel(
            body,
            text="RIFE 每写出一个输出帧就立即送入 FFmpeg 编码进 .part，消费后删除该帧；"
                 "输入帧仍需先全部拆完。编码与插帧会并行占用 CPU/GPU；"
                 "暂停/停止会同时作用于 RIFE 和编码器。",
            text_color="gray", justify="left", anchor="w", wraplength=575).grid(
                row=7, column=0, columnspan=2, sticky="w", pady=(0, 8))

        def close_dialog():
            try:
                win.grab_release()
            except Exception:
                pass
            self._settings_win = None
            try:
                win.destroy()
            except Exception:
                pass

        def save_settings():
            temp_text = temp_var.get().strip()
            if temp_text:
                temp_text = os.path.abspath(os.path.expanduser(os.path.expandvars(temp_text)))
                if not os.path.isdir(temp_text):
                    messagebox.showwarning(
                        "临时目录不存在", "找不到这个临时目录：\n%s" % temp_text, parent=win)
                    return
            self.perf_mode.set(perf_var.get())
            self.encoder_mode.set(enc_var.get())
            self.temp_dir.set(temp_text)
            self.stream_mode.set(bool(stream_var.get()))
            self.log("[*] 设置已更新：性能 %s；编码 %s；临时目录 %s；省空间流水线 %s"
                     % (perf_var.get(), enc_var.get(), temp_text or "视频所在目录",
                        "开" if stream_var.get() else "关"))
            close_dialog()

        btn_row = ctk.CTkFrame(win, fg_color="transparent")
        btn_row.pack(pady=(0, 14))
        ctk.CTkButton(btn_row, text="保存", width=110, command=save_settings).pack(
            side="left", padx=(0, 10))
        ctk.CTkButton(btn_row, text="取消", width=100, fg_color="#666666",
                      hover_color="#555555", command=close_dialog).pack(side="left")

        win.protocol("WM_DELETE_WINDOW", close_dialog)
        win.update_idletasks()
        x = self.winfo_rootx() + max(0, (self.winfo_width() - 660) // 2)
        y = max(0, self.winfo_rooty() + 50)
        win.geometry("660x450+%d+%d" % (x, y))
        try:
            win.grab_set()
            win.focus_force()
        except Exception:
            pass

    # ================= 视频信息 =================
    def _test_hardware_encoder(self, ffmpeg, codec):
        """用 3 帧黑场实际试编码，确认驱动/设备真的可用"""
        try:
            cmd = [ffmpeg, "-hide_banner", "-loglevel", "error",
                   "-f", "lavfi", "-i", "color=c=black:s=256x144:r=24:d=0.2",
                   "-frames:v", "3"] + video_encoder_args(codec) + ["-an", "-f", "null", "-"]
            res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                 timeout=30, startupinfo=self._get_startupinfo())
            return res.returncode == 0
        except Exception:
            return False

    def _resolve_video_encoder(self, mode):
        """把界面上的编码器选项解析成可直接拼进 ffmpeg 的参数。

        硬件模式会依次实际试编 NVENC / QSV / AMF，全部失败就回退 x264 快速。
        """
        if mode in ("x264_quality", "x264_fast", "x264_veryfast"):
            return {"key": mode, "args": video_encoder_args(mode),
                    "is_x264": True, "label": ENCODER_LABELS[mode], "fallback": False}
        if mode != "hardware":
            mode = "x264_quality"
            return {"key": mode, "args": video_encoder_args(mode),
                    "is_x264": True, "label": ENCODER_LABELS[mode], "fallback": False}

        if self._hw_encoder_cache is None:
            self.log("[*] 正在检测可用硬件编码器（NVENC / QSV / AMF）...")
            ffmpeg = resource_path(os.path.join("bin", "ffmpeg.exe"))
            found = ""
            if os.path.exists(ffmpeg):
                for codec in HARDWARE_ENCODERS:
                    if self._test_hardware_encoder(ffmpeg, codec):
                        found = codec
                        break
            self._hw_encoder_cache = found or ""

        codec = self._hw_encoder_cache
        if codec:
            return {"key": codec, "args": video_encoder_args(codec),
                    "is_x264": False, "label": ENCODER_LABELS.get(codec, codec),
                    "fallback": False}
        return {"key": "x264_fast", "args": video_encoder_args("x264_fast"),
                "is_x264": True,
                "label": "x264 快速（未检测到可用硬件编码器，已回退）",
                "fallback": True}

    def _log_encoder_resolution(self, enc):
        if enc["fallback"]:
            self.log("[!] 未检测到可用硬件编码器，已回退为 x264 快速（preset fast）。")
        elif not enc["is_x264"]:
            self.log("[*] 硬件编码器: %s" % enc["label"])

    def _probe_video(self, video_path):
        """优先 ffprobe（拿精确分数帧率/分辨率/时长/音频轨），失败退回 ffmpeg -i 解析"""
        ffprobe = resource_path(os.path.join("bin", "ffprobe.exe"))
        ffmpeg = resource_path(os.path.join("bin", "ffmpeg.exe"))
        info = {"fps": 0.0, "rate": "", "width": 0, "height": 0,
                "duration": 0.0, "has_audio": False}

        if os.path.exists(ffprobe):
            try:
                cmd = [ffprobe, "-v", "error",
                       "-show_entries",
                       "stream=codec_type,r_frame_rate,avg_frame_rate,width,height"
                       ":format=duration",
                       "-of", "json", video_path]
                res = subprocess.run(cmd, capture_output=True, text=True,
                                     encoding="utf-8", errors="replace",
                                     startupinfo=self._get_startupinfo())
                data = json.loads(res.stdout or "{}")
                vstream = None
                for st in data.get("streams") or []:
                    if st.get("codec_type") == "audio":
                        info["has_audio"] = True
                    elif st.get("codec_type") == "video" and vstream is None:
                        vstream = st
                if vstream is not None:
                    info["width"] = int(vstream.get("width") or 0)
                    info["height"] = int(vstream.get("height") or 0)
                    for key in ("avg_frame_rate", "r_frame_rate"):
                        rate = vstream.get(key) or ""
                        if "/" in rate:
                            num, den = rate.split("/", 1)
                            try:
                                if float(den) > 0 and float(num) > 0:
                                    info["fps"] = float(num) / float(den)
                                    info["rate"] = rate
                                    break
                            except ValueError:
                                pass
                dur = (data.get("format") or {}).get("duration")
                if dur:
                    try:
                        info["duration"] = float(dur)
                    except ValueError:
                        pass
            except Exception:
                pass

        if (not info["fps"] or not info["duration"] or not info["width"]) and os.path.exists(ffmpeg):
            try:
                res = subprocess.run([ffmpeg, "-hide_banner", "-i", video_path],
                                     capture_output=True, text=True,
                                     encoding="utf-8", errors="ignore",
                                     startupinfo=self._get_startupinfo())
                text = res.stderr or ""
                if not info["fps"]:
                    m = re.search(r"([\d.]+) fps", text)
                    if m:
                        info["fps"] = float(m.group(1))
                if not info["width"]:
                    m = re.search(r"(\d{2,5})x(\d{2,5})", text)
                    if m:
                        info["width"], info["height"] = int(m.group(1)), int(m.group(2))
                if not info["duration"]:
                    m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", text)
                    if m:
                        info["duration"] = (int(m.group(1)) * 3600 + int(m.group(2)) * 60
                                            + float(m.group(3)))
                if "Audio:" in text:
                    info["has_audio"] = True
            except Exception:
                pass

        if info["fps"] <= 0:
            raise RuntimeError("无法获取视频帧率（ffprobe / ffmpeg 都失败了）")
        if not info["rate"]:
            info["rate"] = "%.6f" % info["fps"]
        return info

    # ================= 任务控制 =================
    def _begin_ui(self):
        with self._ctrl_cond:
            self._paused = False
            self._fatal_error = None
            self._active_processes = []
            self.current_process = None
            self._ctrl_cond.notify_all()
        self.is_running = True
        self._ui(lambda: self.btn_start.configure(state="disabled", text="⏳ 处理中..."))
        self._ui(lambda: self.btn_stop.configure(state="normal"))
        self._ui(lambda: self.btn_pause.configure(state="normal", text="⏸ 暂停",
                                                  fg_color="#9A6700", hover_color="#7D5300"))
        self._ui(lambda: self.btn_settings.configure(state="disabled"))
        self._set_progress(0.0)

    def _start_task(self):
        if self.is_running:
            return
        video = self.video_path.get()
        if not video or not os.path.isfile(video):
            return messagebox.showwarning("提示", "请先选择有效的视频文件！")

        ffmpeg = resource_path(os.path.join("bin", "ffmpeg.exe"))
        rife = resource_path(os.path.join("bin", "rife-ncnn-vulkan.exe"))
        skip_rife = bool(self.skip_rife_var.get())
        if not os.path.exists(ffmpeg) or (not skip_rife and not os.path.exists(rife)):
            return messagebox.showerror(
                "缺少组件", "找不到 bin 目录下的 ffmpeg.exe 或 rife-ncnn-vulkan.exe")

        try:
            info = self._probe_video(video)
        except Exception as e:
            return messagebox.showerror("无法解析视频", str(e))

        try:
            slow_factor = parse_slow_factor(self.slow_factor.get())
        except ValueError as e:
            return messagebox.showwarning("时间轴拉长倍率不对", str(e))

        use_jpeg = "JPEG" in self.frame_format.get()
        base_dir = os.path.dirname(video)
        perf_label = self.perf_mode.get()
        perf_scale = PERF_MODES.get(perf_label, 1.0)
        encoder_mode = ENCODER_MODES.get(self.encoder_mode.get(), "x264_quality")
        stream_merge = bool(self.stream_mode.get())
        custom_text = self.target_fps.get().strip()
        multiplier = 2 if "2倍" in self.multiplier_var.get() else 4
        original_fps = info["fps"]

        custom_fps = None
        custom_rate = None
        if custom_text:
            try:
                custom_fps, custom_rate = parse_fps_text(custom_text)
            except ValueError as e:
                return messagebox.showwarning(
                    "帧率格式不对",
                    "%s\n请输入 60、59.94 或 60000/1001 这样的帧率" % e)
            if custom_fps > 240:
                return messagebox.showwarning("目标帧率过高", "自定义目标帧率最高支持 240 fps")

        if skip_rife:
            # ---------- 仅拉长时间轴 / 封装（不拆帧、不调 RIFE） ----------
            target_fps, target_rate = custom_fps, custom_rate
            if target_fps is None and slow_factor > 1:
                # 没填自定义帧率：slow_factor > 1 时按倍率决定目标帧率，生成 CFR 容器
                target_fps = original_fps * multiplier
                target_rate = multiply_rate(info["rate"], multiplier)
            # slow_factor == 1 且没填自定义帧率：保持原帧率，不追加 fps 滤镜
            fps_applied = target_fps is not None

            parts = ["慢放%sx" % fmt_num(slow_factor)] if slow_factor > 1 else ["封装"]
            if fps_applied:
                parts.append(fps_tag_text(target_fps) + "fps")
            name_tag = "_".join(parts)

            out_est = int(os.path.getsize(video) * slow_factor)
            try:
                free = shutil.disk_usage(base_dir).free
            except OSError as e:
                return messagebox.showerror("磁盘检查失败", "无法读取视频目录所在磁盘的剩余空间：\n%s" % e)
            if free < out_est:
                msg = ("仅拉长/封装模式不需要临时帧，但预计输出约 %.2f GB（按原体积 × %.1f 粗估）\n"
                       "当前 %s 盘可用 %.2f GB，空间可能不够。\n确定继续吗？"
                       % (out_est / 1024 ** 3, slow_factor, base_dir[:2], free / 1024 ** 3))
                if not messagebox.askyesno("空间可能不足", msg):
                    return

            self._begin_ui()
            self.log("\n--- 开始处理 ---")
            self.log("[*] 原视频: %s" % video)
            self.log("[*] 分辨率: %dx%d，帧率: %s (%.3f fps)，时长: %.1f 秒"
                     % (info["width"], info["height"], info["rate"], info["fps"], info["duration"]))
            self.log("[*] 模式: 仅时间轴拉长/封装（跳过拆帧与 RIFE）")
            if stream_merge:
                self.log("[*] 提示: 省空间流水线只作用于 RIFE 模式，本次已忽略。")
            self.log("[*] 时间轴拉长: %s 倍%s；目标帧率: %s"
                     % (fmt_num(slow_factor),
                        "（0.5x 慢放）" if slow_factor > 1 else "（不拉长）",
                        ("%s (%.3f fps)" % (target_rate, target_fps)) if fps_applied
                        else "保持原帧率 %s" % info["rate"]))
            self.log("[*] 视频编码: %s" % self.encoder_mode.get())
            if perf_scale < 1.0:
                self.log("[*] 提示: 性能模式只作用于 RIFE 插帧，本模式按原分辨率处理。")
            self.log("[*] 预计输出约 %.2f GB（粗估），可用 %.2f GB — 不产生临时帧"
                     % (out_est / 1024 ** 3, free / 1024 ** 3))
            threading.Thread(target=self._run_single_pass,
                             args=(video, info, slow_factor, target_fps, target_rate,
                                   name_tag, encoder_mode),
                             daemon=True).start()
            return

        # ---------- 正常 RIFE 插帧流程 ----------
        temp_text = self.temp_dir.get().strip()
        if temp_text:
            temp_base = os.path.abspath(os.path.expanduser(os.path.expandvars(temp_text)))
            if not os.path.isdir(temp_base):
                return messagebox.showwarning(
                    "临时目录不存在", "找不到这个临时目录：\n%s" % temp_base)
        else:
            temp_base = base_dir

        if custom_fps is not None:
            if custom_fps <= original_fps + 0.001:
                return messagebox.showwarning(
                    "目标帧率太低",
                    "目标帧率 %.3f fps 必须高于原视频帧率 %.3f fps（AI 插帧只能加帧，不能减帧）"
                    % (custom_fps, original_fps))
            ratio = custom_fps / original_fps
            if ratio > 16:
                return messagebox.showwarning("倍率过高", "目标帧率相对原视频超过 16 倍，请降低")
            target_fps, new_rate, target_rate = custom_fps, custom_rate, custom_rate
            tag = fps_tag_text(custom_fps) + "fps"
            mode_text = "自定义 %.2f fps" % custom_fps
        else:
            target_fps = original_fps * multiplier
            ratio = float(multiplier)
            new_rate = multiply_rate(info["rate"], multiplier)
            target_rate = new_rate
            tag = "%dx" % multiplier
            mode_text = "%d 倍" % multiplier

        name_tag = "插帧_%s" % tag
        if slow_factor > 1:
            name_tag += "_慢放%sx" % fmt_num(slow_factor)

        need, frames, per_png = estimate_workspace(info, ratio, os.path.getsize(video),
                                                   jpeg=use_jpeg, slow_factor=slow_factor,
                                                   scale=perf_scale)
        temp_need = frames * (1 + ratio) * per_png
        out_need = need - temp_need
        stream_buffer_frames = 0
        if stream_merge:
            temp_need, stream_buffer_frames = estimate_stream_temp_bytes(
                frames, ratio, per_png)
            need = temp_need + out_need
        try:
            free_temp = shutil.disk_usage(temp_base).free
            free_out = shutil.disk_usage(base_dir).free
        except OSError as e:
            return messagebox.showerror(
                "磁盘检查失败", "无法读取临时目录或输出目录所在磁盘的剩余空间：\n%s" % e)
        same_disk = same_volume(temp_base, base_dir)
        if same_disk:
            disk_ok = free_temp >= need
        else:
            disk_ok = (free_temp >= temp_need) and (free_out >= out_need)
        if not disk_ok:
            if stream_merge:
                if same_disk:
                    msg = ("省空间模式预计临时帧约 %.1f GB，输出约 %.1f GB\n"
                           "（输入 %d 帧 + 约 %d 帧输出缓冲 × 约 %.1f MB/帧）\n\n"
                           "当前 %s 盘可用 %.1f GB，空间可能不够。\n"
                           "如果 CPU 编码明显慢于 RIFE，输出缓冲会更大；确定继续吗？"
                           % (temp_need / 1024 ** 3, out_need / 1024 ** 3,
                              frames, stream_buffer_frames, per_png / 1024 ** 2,
                              base_dir[:2], free_temp / 1024 ** 3))
                else:
                    msg = ("省空间模式预计临时帧约 %.1f GB，输出约 %.1f GB\n"
                           "（输入 %d 帧 + 约 %d 帧输出缓冲 × 约 %.1f MB/帧）\n\n"
                           "临时目录 %s 所在盘可用 %.1f GB；\n"
                           "视频目录 %s 所在盘可用 %.1f GB，空间可能不够。\n"
                           "如果 CPU 编码明显慢于 RIFE，输出缓冲会更大；确定继续吗？"
                           % (temp_need / 1024 ** 3, out_need / 1024 ** 3,
                              frames, stream_buffer_frames, per_png / 1024 ** 2,
                              temp_base, free_temp / 1024 ** 3,
                              base_dir, free_out / 1024 ** 3))
            elif same_disk:
                msg = ("预计中转帧约需 %.1f GB，输出约 %.1f GB\n"
                       "（约 %d 帧 × %.2f 张中间帧 × 约 %.1f MB/帧）\n\n"
                       "当前 %s 盘可用 %.1f GB，空间可能不够。\n继续可能中途写满磁盘，确定继续吗？"
                       % (temp_need / 1024 ** 3,
                          out_need / 1024 ** 3,
                          frames, 1 + ratio, per_png / 1024 ** 2,
                          base_dir[:2], free_temp / 1024 ** 3))
            else:
                msg = ("预计中转帧约需 %.1f GB，输出约 %.1f GB\n"
                       "（约 %d 帧 × %.2f 张中间帧 × 约 %.1f MB/帧）\n\n"
                       "临时目录 %s 所在盘可用 %.1f GB；\n"
                       "视频目录 %s 所在盘可用 %.1f GB，空间可能不够。\n"
                       "继续可能中途写满磁盘，确定继续吗？"
                       % (temp_need / 1024 ** 3,
                          out_need / 1024 ** 3,
                          frames, 1 + ratio, per_png / 1024 ** 2,
                          temp_base, free_temp / 1024 ** 3,
                          base_dir, free_out / 1024 ** 3))
            if not messagebox.askyesno("空间可能不足", msg):
                return

        self._begin_ui()
        self.log("\n--- 开始处理 ---")
        self.log("[*] 原视频: %s" % video)
        self.log("[*] 分辨率: %dx%d，帧率: %s (%.3f fps)，时长: %.1f 秒"
                 % (info["width"], info["height"], info["rate"], info["fps"], info["duration"]))
        self.log("[*] 中间帧格式: %s" % ("JPEG（省空间）" if use_jpeg else "PNG（无损）"))
        self.log("[*] 输出设定: %s → %.3f fps（%.2f 倍）"
                 % (mode_text, target_fps, ratio))
        self.log("[*] 性能模式: %s" % perf_label)
        if perf_scale < 1.0:
            sw, sh = scaled_dimensions(info["width"], info["height"], perf_scale)
            self.log("[*] RIFE 输入: %dx%d（由 %dx%d 缩小）；合成时放大回原分辨率，细节会变软"
                     % (sw, sh, info["width"], info["height"]))
        self.log("[*] 视频编码: %s" % self.encoder_mode.get())
        self.log("[*] 临时目录: %s" % temp_base)
        self.log("[*] 省空间流水线: %s"
                 % ("开启（RIFE 每写出帧就送 FFmpeg 编码进 .part，消费后删除）"
                    if stream_merge else "关闭（RIFE 写完全部输出帧再合成）"))
        if stream_merge:
            self.log("[*] 省空间估算：输入帧仍需先全部拆完；输出缓冲按约 %d 帧估；"
                     "编码太慢时缓冲会继续增长。" % stream_buffer_frames)
        if slow_factor > 1:
            self.log("[*] 时间轴拉长: %s 倍（0.5x 慢放），音频同步 atempo"
                     % fmt_num(slow_factor))
        self.log("[*] 预计输出时长: %.1f 秒"
                 % (info["duration"] * slow_factor))
        if same_disk:
            self.log("[*] 预计临时帧 + 输出约 %.2f GB（可用 %.2f GB）"
                     % (need / 1024 ** 3, free_temp / 1024 ** 3))
        else:
            self.log("[*] 预计临时帧 %.2f GB（临时盘可用 %.2f GB）；输出 %.2f GB（输出盘可用 %.2f GB）"
                     % (temp_need / 1024 ** 3, free_temp / 1024 ** 3,
                        out_need / 1024 ** 3, free_out / 1024 ** 3))
        threading.Thread(target=self._run_pipeline,
                         args=(video, info, ratio, target_fps, new_rate, name_tag,
                               use_jpeg, slow_factor, perf_scale, temp_base, encoder_mode,
                               stream_merge),
                         daemon=True).start()

    def _stop_task(self):
        if not self.is_running:
            return
        with self._ctrl_cond:
            self.is_running = False
            self._paused = False
            self._ctrl_cond.notify_all()
        self.log("[*] 正在停止...")
        self._ui(lambda: self.btn_stop.configure(state="disabled", text="停止中..."))
        self._ui(lambda: self.btn_pause.configure(state="disabled", text="⏸ 暂停",
                                                  fg_color="#9A6700", hover_color="#7D5300"))
        self._ui(lambda: self._apply_progress(self.progress_bar.get()))

    def _register_process(self, proc):
        """登记正在运行的子进程；任务已停止时立即结束它，暂停中则直接挂起"""
        abort = False
        suspend_error = None
        with self._ctrl_cond:
            if not self.is_running:
                abort = True
            else:
                self._active_processes.append(proc)
                self.current_process = proc
                if self._paused:
                    try:
                        suspend_process(proc)
                    except Exception as e:
                        suspend_error = e
        if abort:
            self._terminate(proc)
            raise SystemExit
        if suspend_error is not None:
            self.log("[!] 暂停当前进程失败: %s；将在当前阶段结束后暂停。" % suspend_error)

    def _unregister_process(self, proc):
        with self._ctrl_cond:
            try:
                self._active_processes.remove(proc)
            except ValueError:
                pass
            if self.current_process is proc:
                self.current_process = (self._active_processes[-1]
                                        if self._active_processes else None)

    def _set_fatal_error(self, message):
        """工作线程发现致命错误（如编码器退出）时，通知控制线程尽快收尾"""
        with self._ctrl_cond:
            if not self._fatal_error:
                self._fatal_error = message
            self._ctrl_cond.notify_all()

    def _apply_pause_ui(self, paused):
        """在 UI 线程切换暂停按钮外观；进度标签同步显示（已暂停）"""
        try:
            if paused:
                self.btn_pause.configure(text="▶ 继续", fg_color="#2E7D32",
                                         hover_color="#1B5E20", state="normal")
            else:
                self.btn_pause.configure(text="⏸ 暂停", fg_color="#9A6700",
                                         hover_color="#7D5300", state="normal")
            self._apply_progress(self.progress_bar.get())
        except Exception:
            pass

    def _pause_task(self):
        if not self.is_running:
            return
        errors = []
        with self._ctrl_cond:
            if self._paused:
                return
            for proc in self._active_processes:
                if proc is None or proc.poll() is not None:
                    continue
                try:
                    suspend_process(proc)
                except Exception as e:
                    errors.append((proc, e))
            self._paused = True
            self._ctrl_cond.notify_all()
        # 进程可能刚好结束；仍置暂停态，让流程在阶段边界等「继续」
        still_running = [str(e) for proc, e in errors if proc.poll() is None]
        if still_running:
            self.log("[!] 挂起部分子进程失败: %s；将在当前阶段结束后暂停。"
                     % "；".join(still_running))
        else:
            self.log("[⏸] 已暂停。点「▶ 继续」恢复处理。")
        self._ui(lambda: self._apply_pause_ui(True))

    def _resume_task(self):
        if not self.is_running:
            return
        errors = []
        with self._ctrl_cond:
            if not self._paused:
                return
            for proc in self._active_processes:
                if proc is None or proc.poll() is not None:
                    continue
                try:
                    resume_process(proc)
                except Exception as e:
                    if proc.poll() is None:
                        errors.append(str(e))
            self._paused = False
            self._ctrl_cond.notify_all()
        if errors:
            self.log("[!] 部分子进程恢复失败: %s" % "；".join(errors))
        self.log("[▶] 已继续处理。")
        self._ui(lambda: self._apply_pause_ui(False))

    def _toggle_pause(self):
        if self._paused:
            self._resume_task()
        else:
            self._pause_task()

    def _wait_if_paused(self):
        """工作线程在启动/结束子进程时停在这里；停止或致命错误会打断等待"""
        with self._ctrl_cond:
            while self._paused and self.is_running and not self._fatal_error:
                self._ctrl_cond.wait(timeout=0.2)
            fatal = self._fatal_error
        if not self.is_running:
            raise SystemExit
        if fatal:
            raise RuntimeError(fatal)

    def _get_startupinfo(self):
        if sys.platform == "win32":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = subprocess.SW_HIDE
            return si
        return None

    def _terminate(self, proc):
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except Exception:
                    proc.kill()
        except Exception:
            pass

    def _build_merge_cmd(self, ffmpeg, video_input_args, video_path, info, enc,
                         slow_factor, new_rate, vf, out_ext, part_video,
                         use_progress=True):
        """合成命令：普通模式读图片序列；省空间模式读 image2pipe stdin"""
        cmd = [ffmpeg, "-y", "-hide_banner", "-nostats"]
        if use_progress:
            cmd += ["-progress", "pipe:1"]
        cmd += video_input_args
        cmd += ["-i", video_path,
                "-map", "0:v", "-map", "1:a?", "-map", "1:s?", "-vf", vf]
        cmd += enc["args"]
        cmd += color_tail_args(use_x264=enc["is_x264"])
        if slow_factor > 1 and info.get("has_audio"):
            cmd += ["-af", build_atempo_chain(slow_factor),
                    "-c:a", "aac", "-b:a", "320k"]
        else:
            cmd += ["-c:a", "copy"]
        if out_ext in (".mp4", ".mov", ".m4v"):
            # MP4 不能直接装 ASS/SRT 字幕，转 mov_text；并做 faststart
            cmd += ["-c:s", "mov_text", "-movflags", "+faststart"]
        else:
            cmd += ["-c:s", "copy"]
        cmd += [part_video]
        return cmd

    # ================= 单次 FFmpeg：仅拉长/封装 =================
    def _run_single_pass(self, video_path, info, slow_factor, target_fps, target_rate,
                         name_tag, encoder_mode="x264_quality"):
        ffmpeg = resource_path(os.path.join("bin", "ffmpeg.exe"))
        duration = info.get("duration") or 0.0
        total_duration = duration * slow_factor
        base_dir = os.path.dirname(video_path)

        try:
            self._set_progress(0.0)
            t_start = time.perf_counter()
            enc = self._resolve_video_encoder(encoder_mode)
            self._log_encoder_resolution(enc)
            if not self.is_running:
                raise SystemExit
            out_video = unique_path(os.path.join(
                base_dir, "【%s】%s" % (name_tag, os.path.basename(video_path))))
            out_ext = os.path.splitext(out_video)[1].lower()

            vf_parts = []
            if slow_factor > 1:
                vf_parts.append("setpts=%s*PTS" % fmt_num(slow_factor))
            if target_rate:
                vf_parts.append("fps=%s" % target_rate)
            vf_parts.append(COLOR_FIX_FILTER)
            vf = ",".join(vf_parts)

            cmd = [ffmpeg, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1",
                   "-i", video_path,
                   "-map", "0:v:0", "-map", "0:a?", "-map", "0:s?",
                   "-vf", vf]
            cmd += enc["args"]
            cmd += color_tail_args(use_x264=enc["is_x264"])
            if info.get("has_audio"):
                if slow_factor > 1:
                    cmd += ["-af", build_atempo_chain(slow_factor),
                            "-c:a", "aac", "-b:a", "320k"]
                else:
                    cmd += ["-c:a", "copy"]
            if out_ext in (".mp4", ".mov", ".m4v"):
                cmd += ["-c:s", "mov_text", "-movflags", "+faststart"]
            else:
                cmd += ["-c:s", "copy"]
            part_video = os.path.splitext(out_video)[0] + ".part" + out_ext
            cmd += [part_video]

            self.log("[*] 视频滤镜: %s" % vf)
            if slow_factor > 1:
                self.log("[*] 音频滤镜: %s" % build_atempo_chain(slow_factor))

            def on_line(line):
                m = re.search(r"out_time_us=(\d+)", line)
                if m and total_duration > 0:
                    t = int(m.group(1)) / 1_000_000.0
                    self._set_progress(min(1.0, t / total_duration))

            try:
                self._run_subprocess(cmd, on_line)
                self._set_progress(1.0)
                if not os.path.exists(part_video) or os.path.getsize(part_video) <= 0:
                    raise RuntimeError("处理结束但没有找到输出文件")
                os.replace(part_video, out_video)
                self.log("🎉 处理完成！视频保存在:\n%s" % out_video)
                self.log("[耗时] 总耗时 %s" % format_elapsed(time.perf_counter() - t_start))
            finally:
                # 成功时 part 已被改名；中止/失败时删掉半截文件
                if os.path.exists(part_video):
                    try:
                        os.remove(part_video)
                    except OSError:
                        pass

        except SystemExit:
            self.log("[⚠️] 任务被用户手动中止。")
        except Exception as e:
            self.log("❌ 处理失败: %s" % e)
        finally:
            self._cleanup_temp()
            self._reset_ui()

    # ================= RIFE 三阶段流程（可叠加时间轴拉长） =================
    def _run_pipeline(self, video_path, info, ratio, target_fps, new_rate, name_tag,
                      use_jpeg=False, slow_factor=1.0, perf_scale=1.0,
                      temp_base=None, encoder_mode="x264_quality", stream_merge=False):
        ext = ".jpg" if use_jpeg else ".png"
        ffmpeg = resource_path(os.path.join("bin", "ffmpeg.exe"))
        rife = resource_path(os.path.join("bin", "rife-ncnn-vulkan.exe"))
        model = resource_path(os.path.join("bin", "rife-v4.6"))

        self.log("[*] 目标帧率: %s (%.3f fps)" % (new_rate, target_fps))

        base_dir = os.path.dirname(video_path)
        temp_base = temp_base or base_dir
        try:
            perf_scale = float(perf_scale)
        except (TypeError, ValueError):
            perf_scale = 1.0
        if not (0.0 < perf_scale <= 1.0):
            perf_scale = 1.0
        duration = info.get("duration") or 0.0
        merge_duration = duration * slow_factor
        self.temp_dirs = []
        t_start = time.perf_counter()
        extract_sec = rife_sec = merge_sec = 0.0

        try:
            enc = self._resolve_video_encoder(encoder_mode)
            self._log_encoder_resolution(enc)
            if not self.is_running:
                raise SystemExit

            temp_in = tempfile.mkdtemp(prefix="rife_in_", dir=temp_base)
            self.temp_dirs.append(temp_in)
            temp_out = tempfile.mkdtemp(prefix="rife_out_", dir=temp_base)
            self.temp_dirs.append(temp_out)

            # ---- 1. 拆帧 ----
            self.log("[*] 步骤 1/3: FFmpeg 拆解视频帧...")
            self._set_progress(0.0)
            cmd_extract = [ffmpeg, "-hide_banner", "-nostats", "-progress", "pipe:1",
                           "-i", video_path]
            scale_size = None
            if perf_scale < 1.0:
                scale_size = scaled_dimensions(info["width"], info["height"], perf_scale)
                cmd_extract += ["-vf", "scale=%d:%d:flags=bicubic" % scale_size]
            if use_jpeg:
                cmd_extract += ["-qscale:v", "1"]
            cmd_extract += [os.path.join(temp_in, "%08d" + ext)]

            def on_extract(line):
                m = re.search(r"out_time_us=(\d+)", line)
                if m and duration > 0:
                    t = int(m.group(1)) / 1_000_000.0
                    self._set_progress(0.25 * min(1.0, t / duration))

            t_stage = time.perf_counter()
            self._run_subprocess(cmd_extract, on_extract)
            extract_sec = time.perf_counter() - t_stage

            frames = len([n for n in os.listdir(temp_in) if n.lower().endswith(ext)])
            if frames <= 0:
                raise RuntimeError("拆帧失败：没有生成任何帧（%s）" % ext)
            total_out = max(2, int(round(frames * ratio)))
            self.log("[*] 拆帧完成：%d 帧 → 目标 %d 帧（耗时 %s）"
                     % (frames, total_out, format_elapsed(extract_sec)))

            # ---- 2. RIFE 插帧 ----
            cmd_rife = [rife, "-i", temp_in, "-o", temp_out, "-m", model,
                        "-n", str(total_out), "-f", "%08d" + ext, "-v"]
            if stream_merge:
                self.log("[*] 步骤 2/3: RIFE 边插帧边编码（省空间模式）...")
                out_video = unique_path(os.path.join(
                    base_dir, "【%s】%s" % (name_tag, os.path.basename(video_path))))
                out_ext = os.path.splitext(out_video)[1].lower()
                vf = build_merge_filter(
                    slow_factor, new_rate,
                    (info["width"], info["height"]) if perf_scale < 1.0 else None)
                part_video = os.path.splitext(out_video)[0] + ".part" + out_ext
                self.log("[*] 视频滤镜: %s" % vf)
                if slow_factor > 1:
                    self.log("[*] 音频滤镜: %s" % build_atempo_chain(slow_factor))

                def frame_path(index):
                    return os.path.join(temp_out, "%08d%s" % (index, ext))

                def on_encoded(count, total):
                    self._set_progress(0.25 + 0.60 * min(1.0, count / float(total)))

                video_codec = "png" if ext == ".png" else "mjpeg"
                video_input_args = [
                    "-f", "image2pipe", "-framerate", new_rate,
                    "-vcodec", video_codec, "-i", "-"]
                cmd_merge = self._build_merge_cmd(
                    ffmpeg, video_input_args, video_path, info, enc, slow_factor,
                    new_rate, vf, out_ext, part_video, use_progress=False)
                writer = None
                try:
                    pipeline_start = time.perf_counter()
                    writer = StreamingEncoder(self, cmd_merge, frame_path, total_out,
                                              progress_cb=on_encoded)
                    writer.start()
                    order = FrameOrderBuffer(total_out)

                    def submit_ready(indices):
                        for item in indices:
                            writer.submit(item)

                    def on_rife_stream(line):
                        idx = parse_rife_done_index(line)
                        if idx is not None:
                            submit_ready(order.add(idx))
                        elif re.search(r"error|invalid|failed", line, re.I):
                            self.log("[!] RIFE: " + line.strip()[:160])

                    t_rife = time.perf_counter()
                    self._run_subprocess(cmd_rife, on_rife_stream)
                    rife_sec = time.perf_counter() - t_rife

                    # 若 -v 日志漏行，等 RIFE 结束后用还未消费的磁盘帧补齐序号
                    if not order.complete:
                        for idx in range(1, total_out + 1):
                            if (idx not in order.received
                                    and os.path.isfile(frame_path(idx))):
                                submit_ready(order.add(idx))
                    if not order.complete:
                        raise RuntimeError(
                            "省空间模式需要完整帧序列：RIFE 只输出了 %d/%d 帧；"
                            "请关闭省空间流水线重试"
                            % (len(order.received), total_out))
                    writer.finish()
                    self.log("[*] RIFE 输出完成：接收 %d 帧（耗时 %s）"
                             % (total_out, format_elapsed(rife_sec)))

                    if temp_in and os.path.isdir(temp_in):
                        try:
                            shutil.rmtree(temp_in)
                        except OSError:
                            pass
                        else:
                            self.temp_dirs = [d for d in self.temp_dirs if d != temp_in]
                    self.log("[*] 已释放拆帧临时目录（编码继续消费 RIFE 输出帧）。")
                    self.log("[*] 步骤 3/3: 等待 FFmpeg 编码收尾"
                             "（已消费的输出帧已删除）...")

                    t_wait = time.perf_counter()
                    written, deleted = writer.wait()
                    merge_sec = time.perf_counter() - t_wait
                    self._set_progress(1.0)
                    if not os.path.exists(part_video) or os.path.getsize(part_video) <= 0:
                        raise RuntimeError("编码结束但没有找到输出文件")
                    os.replace(part_video, out_video)
                    total_sec = time.perf_counter() - t_start
                    stream_sec = time.perf_counter() - pipeline_start
                    self.log("🎉 大功告成！视频保存在:\n%s" % out_video)
                    self.log("[耗时] 拆帧 %s｜边插边编码 %s"
                             "（RIFE %s，编码收尾 %s）｜总计 %s"
                             % (format_elapsed(extract_sec),
                                format_elapsed(stream_sec),
                                format_elapsed(rife_sec),
                                format_elapsed(merge_sec),
                                format_elapsed(total_sec)))
                    self.log("[*] 省空间流水线：已送入 %d 帧，"
                             "边编码边删除 %d 张输出帧。"
                             % (written, deleted))
                finally:
                    if writer is not None:
                        writer.abort()
                    if os.path.exists(part_video):
                        try:
                            os.remove(part_video)
                        except OSError:
                            pass
                return

            self.log("[*] 步骤 2/3: RIFE AI 插帧 (%.2f 倍)..." % ratio)
            done = [0]

            def on_rife(line):
                if "done" in line:
                    done[0] += 1
                    self._set_progress(0.25 + 0.60 * min(1.0, done[0] / float(total_out)))
                elif re.search(r"error|invalid|failed", line, re.I):
                    self.log("[!] RIFE: " + line.strip()[:160])

            t_stage = time.perf_counter()
            self._run_subprocess(cmd_rife, on_rife)
            rife_sec = time.perf_counter() - t_stage

            produced = len([n for n in os.listdir(temp_out) if n.lower().endswith(ext)])
            if produced != total_out:
                self.log("[!] 提示：RIFE 输出 %d 帧，预期 %d 帧" % (produced, total_out))
            self.log("[*] 插帧完成：输出 %d 帧（耗时 %s）"
                     % (produced, format_elapsed(rife_sec)))

            # RIFE 已读完输入帧，先释放 temp_in，给合成阶段腾空间
            if temp_in and os.path.isdir(temp_in):
                try:
                    shutil.rmtree(temp_in)
                except OSError:
                    pass
                else:
                    self.temp_dirs = [d for d in self.temp_dirs if d != temp_in]
            self.log("[*] 已释放拆帧临时目录（合成只需 RIFE 输出）。")

            # ---- 3. 合成（可叠加 setpts / fps / atempo + 色彩修正） ----
            self.log("[*] 步骤 3/3: FFmpeg 合成视频...")
            out_video = unique_path(os.path.join(
                base_dir, "【%s】%s" % (name_tag, os.path.basename(video_path))))
            out_ext = os.path.splitext(out_video)[1].lower()

            vf = build_merge_filter(
                slow_factor, new_rate,
                (info["width"], info["height"]) if perf_scale < 1.0 else None)

            cmd_merge = [ffmpeg, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1",
                         "-framerate", new_rate, "-start_number", "1",
                         "-i", os.path.join(temp_out, "%08d" + ext),
                         "-i", video_path,
                         "-map", "0:v", "-map", "1:a?", "-map", "1:s?",
                         "-vf", vf]
            cmd_merge += enc["args"]
            cmd_merge += color_tail_args(use_x264=enc["is_x264"])
            if slow_factor > 1 and info.get("has_audio"):
                cmd_merge += ["-af", build_atempo_chain(slow_factor),
                              "-c:a", "aac", "-b:a", "320k"]
            else:
                cmd_merge += ["-c:a", "copy"]
            if out_ext in (".mp4", ".mov", ".m4v"):
                # MP4 不能直接装 ASS/SRT 字幕，转 mov_text；并做 faststart
                cmd_merge += ["-c:s", "mov_text", "-movflags", "+faststart"]
            else:
                cmd_merge += ["-c:s", "copy"]
            part_video = os.path.splitext(out_video)[0] + ".part" + out_ext
            cmd_merge += [part_video]

            self.log("[*] 视频滤镜: %s" % vf)
            if slow_factor > 1:
                self.log("[*] 音频滤镜: %s" % build_atempo_chain(slow_factor))

            def on_merge(line):
                m = re.search(r"out_time_us=(\d+)", line)
                if m and merge_duration > 0:
                    t = int(m.group(1)) / 1_000_000.0
                    self._set_progress(0.85 + 0.15 * min(1.0, t / merge_duration))

            t_stage = time.perf_counter()
            try:
                self._run_subprocess(cmd_merge, on_merge)
                merge_sec = time.perf_counter() - t_stage
                self._set_progress(1.0)
                if not os.path.exists(part_video) or os.path.getsize(part_video) <= 0:
                    raise RuntimeError("合成结束但没有找到输出文件")
                os.replace(part_video, out_video)
                total_sec = time.perf_counter() - t_start
                self.log("🎉 大功告成！视频保存在:\n%s" % out_video)
                self.log("[耗时] 拆帧 %s｜插帧 %s｜合成 %s｜总计 %s"
                         % (format_elapsed(extract_sec), format_elapsed(rife_sec),
                            format_elapsed(merge_sec), format_elapsed(total_sec)))
            finally:
                if os.path.exists(part_video):
                    try:
                        os.remove(part_video)
                    except OSError:
                        pass

        except SystemExit:
            self.log("[⚠️] 任务被用户手动中止。")
        except Exception as e:
            self.log("❌ 处理失败: %s" % e)
        finally:
            self._cleanup_temp()
            self._reset_ui()

    def _run_subprocess(self, cmd, line_handler=None):
        """跑子进程；每行交给 line_handler；用户点停止后 0.2 秒内终止进程"""
        self._wait_if_paused()
        startupinfo = self._get_startupinfo()
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, bufsize=1, encoding="utf-8", errors="replace",
                                    startupinfo=startupinfo)
        except OSError as e:
            raise RuntimeError("无法启动 %s: %s" % (os.path.basename(cmd[0]), e))
        self._register_process(proc)

        tail = []
        lines_queue = queue.Queue()

        def _reader():
            try:
                for line in proc.stdout:
                    lines_queue.put(line)
            finally:
                lines_queue.put(None)

        threading.Thread(target=_reader, daemon=True).start()

        stopped = False
        while True:
            with self._ctrl_cond:
                fatal = self._fatal_error
            if fatal:
                stopped = True
                break
            try:
                line = lines_queue.get(timeout=0.2)
            except queue.Empty:
                if not self.is_running:
                    stopped = True
                    break
                if proc.poll() is not None:
                    # 进程已退出但读取线程还没送完最后几行
                    try:
                        line = lines_queue.get(timeout=1.0)
                    except queue.Empty:
                        break
                    if line is None:
                        break
                else:
                    continue
            if line is None:
                break
            s = line.strip()
            if s:
                tail.append(s)
                if len(tail) > 12:
                    tail = tail[-12:]
            if line_handler:
                try:
                    line_handler(line)
                except Exception:
                    pass

        if stopped or not self.is_running:
            self._terminate(proc)
        try:
            proc.wait(timeout=5)
        except Exception:
            self._terminate(proc)
        self._unregister_process(proc)

        if not self.is_running:
            raise SystemExit
        with self._ctrl_cond:
            fatal = self._fatal_error
        if fatal:
            raise RuntimeError(fatal)
        # 若暂停恰好发生在阶段收尾，先等用户点「继续」，不要把后续阶段/结果处理跑掉
        self._wait_if_paused()
        if proc.returncode != 0:
            tail_text = "\n".join(tail[-6:])
            raise RuntimeError("底层进程异常退出 (code=%s)%s"
                               % (proc.returncode,
                                  ("\n" + tail_text) if tail_text else ""))

    # ================= 收尾 =================
    def _cleanup_temp(self):
        for d in self.temp_dirs:
            if os.path.exists(d):
                shutil.rmtree(d, ignore_errors=True)
        self.temp_dirs = []
        self.log("[*] 临时文件已清理。")

    def _reset_ui(self):
        with self._ctrl_cond:
            self.is_running = False
            self._paused = False
            self._fatal_error = None
            self._active_processes = []
            self.current_process = None
            self._ctrl_cond.notify_all()
        self.log("[*] 任务结束。")

        def apply():
            try:
                self.btn_start.configure(state="normal", text="🚀 开始 AI 插帧")
                self.btn_stop.configure(state="disabled", text="⏹ 停止")
                self.btn_pause.configure(state="disabled", text="⏸ 暂停",
                                         fg_color="#9A6700", hover_color="#7D5300")
                self.btn_settings.configure(state="normal")
            except Exception:
                pass
            try:
                if self.progress_bar.get() >= 1.0:
                    self.after(1500, lambda: (self.progress_bar.set(0),
                                              self.lbl_pct.configure(text="")))
                else:
                    self.progress_bar.set(0)
                    self.lbl_pct.configure(text="")
            except Exception:
                pass

        self._ui(apply)

    def on_closing(self):
        if self.is_running:
            if messagebox.askyesno("警告", "插帧正在进行中，强制退出会导致文件损坏，确定要退出吗？"):
                with self._ctrl_cond:
                    self.is_running = False
                    self._paused = False
                    self._ctrl_cond.notify_all()
                    procs = list(self._active_processes)
                for proc in procs:
                    self._terminate(proc)
                self._cleanup_temp()
                self.destroy()
        else:
            self.destroy()


if __name__ == "__main__":
    app = InterpolatorApp()
    app.protocol("WM_DELETE_WINDOW", app.on_closing)
    app.mainloop()
