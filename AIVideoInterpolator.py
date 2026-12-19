"""AI插帧工具 v1.4

流程：FFmpeg 拆帧 → RIFE 插帧 → FFmpeg 合成（H.264 重编码 + 原音频/字幕）

v1.4 新增「时间轴拉长 / 慢放」：
  · 时间轴拉长倍率 2.0 = 总时长 ×2（0.5x 慢放）；视频 setpts、音频 atempo 同步拉伸
  · 可勾选「仅拉长时间轴/封装（跳过 RIFE 插帧）」，单次 FFmpeg 完成，不产生临时帧
  · 也能与 RIFE 插帧叠加：在最终合成阶段应用 setpts/fps/atempo
  · 统一补 bt709 / limited range 色彩标签（修正 JPEG 中间帧颜色偏移）
  其余沿用 v1.3 的线程安全 UI、阶段进度、停止按钮、临时目录清理、输出不覆盖
"""

import os
import sys
import re
import json
import queue
import shutil
import tempfile
import subprocess
import threading
from tkinter import filedialog, messagebox

import customtkinter as ctk

ctk.set_appearance_mode("System")
ctk.set_default_color_theme("blue")

APP_TITLE = "AI插帧工具"
APP_VERSION = "1.4"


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


def color_tail_args():
    """输出色彩标签（bt709 + limited range），和 scale 滤镜配套。

    只传 -color_primaries/-color_trc 时 ffmpeg 写不出来（实测 primaries/trc 仍是 unknown），
    再通过 libx264 参数把 H.264 VUI 里的三项写进去，确保播放器认得出 bt709。
    """
    return ["-color_range", "tv", "-colorspace", "bt709",
            "-color_primaries", "bt709", "-color_trc", "bt709",
            "-x264-params", "colorprim=bt709:transfer=bt709:colormatrix=bt709",
            # PNG 中间帧自带 sRGB(iec61966-2-1) transfer 标签，会在编码时盖掉 -color_trc，
            # 所以最后用 h264_metadata 把 VUI 里的三项强制改写成 bt709
            "-bsf:v",
            "h264_metadata=colour_primaries=1:transfer_characteristics=1:matrix_coefficients=1:video_full_range_flag=0"]


COLOR_FIX_FILTER = ("scale=out_range=tv:out_color_matrix=bt709,"
                    "setparams=range=limited:color_primaries=bt709:"
                    "color_trc=bt709:colorspace=bt709")


def estimate_workspace(info, ratio, video_size, jpeg=False, slow_factor=1.0):
    """粗估临时帧 + 输出需要多少字节；返回 (总字节, 帧数, 单帧估算字节)

    PNG：约 0.6 字节/像素（1080p ≈ 1.2 MiB/帧）
    JPEG：约 0.15 字节/像素（1080p ≈ 0.3 MiB/帧，省 70% 左右）
    """
    frames = int(info.get("duration", 0) * info.get("fps", 0)) if info.get("duration") else 0
    frames = max(frames, 1)
    px = max(1, int(info.get("width", 0)) * int(info.get("height", 0)))
    if jpeg:
        per_frame = max(120 * 1024, int(px * 0.15))
    else:
        per_frame = max(300 * 1024, int(px * 0.6))
    temp_need = frames * (1 + ratio) * per_frame   # 输入帧 + 输出帧
    out_need = int(video_size * (1 + 0.5 * ratio) * slow_factor)
    return temp_need + out_need, frames, per_frame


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
        self.is_running = False
        self.current_process = None
        self.temp_dirs = []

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

        self.progress_bar = ctk.CTkProgressBar(self, width=600)
        self.progress_bar.pack(pady=(4, 2))
        self.progress_bar.set(0)
        self.lbl_pct = ctk.CTkLabel(self, text="", text_color="gray")
        self.lbl_pct.pack(pady=(0, 6))

        self.log_box = ctk.CTkTextbox(self, height=185, width=620, font=("Consolas", 12),
                                      text_color="#00FF00", fg_color="#1E1E1E")
        self.log_box.pack(padx=20, pady=(5, 16), fill="both", expand=True)
        self.log("系统就绪。v%s\n" % APP_VERSION)
        self.log("【⚠️ 警告】AI 插帧会把视频拆成几万张 PNG，极耗 CPU/GPU 和磁盘空间。\n")
        self.log("提示：拆帧/插帧/合成三个阶段都有进度，结束或出错会在这里显示。\n")
        self.log("v1.4：新增「时间轴拉长倍率」与「仅拉长时间轴/封装（跳过 RIFE 插帧）」。\n")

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
            self.lbl_pct.configure(text="%.0f%%" % (value * 100))
        except Exception:
            pass

    def _select_video(self):
        path = filedialog.askopenfilename(
            title="选择视频", filetypes=[("Video files", "*.mp4 *.mkv *.avi *.mov *.flv *.ts *.webm")])
        if path:
            self.video_path.set(path)
            self.log(f"[*] 已选择视频: {os.path.basename(path)}")

    # ================= 视频信息 =================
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
        self.is_running = True
        self._ui(lambda: self.btn_start.configure(state="disabled", text="⏳ 处理中..."))
        self._ui(lambda: self.btn_stop.configure(state="normal"))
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
            free = shutil.disk_usage(base_dir).free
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
            self.log("[*] 时间轴拉长: %s 倍%s；目标帧率: %s"
                     % (fmt_num(slow_factor),
                        "（0.5x 慢放）" if slow_factor > 1 else "（不拉长）",
                        ("%s (%.3f fps)" % (target_rate, target_fps)) if fps_applied
                        else "保持原帧率 %s" % info["rate"]))
            self.log("[*] 预计输出约 %.2f GB（粗估），可用 %.2f GB — 不产生临时帧"
                     % (out_est / 1024 ** 3, free / 1024 ** 3))
            threading.Thread(target=self._run_single_pass,
                             args=(video, info, slow_factor, target_fps, target_rate, name_tag),
                             daemon=True).start()
            return

        # ---------- 正常 RIFE 插帧流程 ----------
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
                                                   jpeg=use_jpeg, slow_factor=slow_factor)
        free = shutil.disk_usage(base_dir).free
        if free < need:
            temp_need = frames * (1 + ratio) * per_png
            msg = ("预计中转帧约需 %.1f GB，输出约 %.1f GB\n"
                   "（约 %d 帧 × %.2f 张中间帧 × 约 %.1f MB/帧）\n\n"
                   "当前 %s 盘可用 %.1f GB，空间可能不够。\n继续可能中途写满磁盘，确定继续吗？"
                   % (temp_need / 1024 ** 3,
                      (need - temp_need) / 1024 ** 3,
                      frames, 1 + ratio, per_png / 1024 ** 2,
                      base_dir[:2], free / 1024 ** 3))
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
        if slow_factor > 1:
            self.log("[*] 时间轴拉长: %s 倍（0.5x 慢放），音频同步 atempo"
                     % fmt_num(slow_factor))
        self.log("[*] 预计输出时长: %.1f 秒"
                 % (info["duration"] * slow_factor))
        self.log("[*] 预计临时帧 + 输出约 %.2f GB（可用 %.2f GB）"
                 % (need / 1024 ** 3, free / 1024 ** 3))
        threading.Thread(target=self._run_pipeline,
                         args=(video, info, ratio, target_fps, new_rate, name_tag,
                               use_jpeg, slow_factor),
                         daemon=True).start()

    def _stop_task(self):
        if not self.is_running:
            return
        self.is_running = False
        self.log("[*] 正在停止...")
        self._ui(lambda: self.btn_stop.configure(state="disabled", text="停止中..."))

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

    # ================= 单次 FFmpeg：仅拉长/封装 =================
    def _run_single_pass(self, video_path, info, slow_factor, target_fps, target_rate,
                         name_tag):
        ffmpeg = resource_path(os.path.join("bin", "ffmpeg.exe"))
        duration = info.get("duration") or 0.0
        total_duration = duration * slow_factor
        base_dir = os.path.dirname(video_path)

        try:
            self._set_progress(0.0)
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
                   "-vf", vf,
                   "-c:v", "libx264", "-crf", "20", "-preset", "medium",
                   "-pix_fmt", "yuv420p"]
            cmd += color_tail_args()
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
                      use_jpeg=False, slow_factor=1.0):
        ext = ".jpg" if use_jpeg else ".png"
        ffmpeg = resource_path(os.path.join("bin", "ffmpeg.exe"))
        rife = resource_path(os.path.join("bin", "rife-ncnn-vulkan.exe"))
        model = resource_path(os.path.join("bin", "rife-v4.6"))

        self.log("[*] 目标帧率: %s (%.3f fps)" % (new_rate, target_fps))

        base_dir = os.path.dirname(video_path)
        temp_in = tempfile.mkdtemp(prefix="rife_in_", dir=base_dir)
        temp_out = tempfile.mkdtemp(prefix="rife_out_", dir=base_dir)
        self.temp_dirs = [temp_in, temp_out]
        duration = info.get("duration") or 0.0
        merge_duration = duration * slow_factor

        try:
            # ---- 1. 拆帧 ----
            self.log("[*] 步骤 1/3: FFmpeg 拆解视频帧...")
            self._set_progress(0.0)
            cmd_extract = [ffmpeg, "-hide_banner", "-nostats", "-progress", "pipe:1",
                           "-i", video_path]
            if use_jpeg:
                cmd_extract += ["-qscale:v", "1"]
            cmd_extract += [os.path.join(temp_in, "%08d" + ext)]

            def on_extract(line):
                m = re.search(r"out_time_us=(\d+)", line)
                if m and duration > 0:
                    t = int(m.group(1)) / 1_000_000.0
                    self._set_progress(0.25 * min(1.0, t / duration))

            self._run_subprocess(cmd_extract, on_extract)

            frames = len([n for n in os.listdir(temp_in) if n.lower().endswith(ext)])
            if frames <= 0:
                raise RuntimeError("拆帧失败：没有生成任何帧（%s）" % ext)
            total_out = max(2, int(round(frames * ratio)))
            self.log("[*] 拆帧完成：%d 帧 → 目标 %d 帧" % (frames, total_out))

            # ---- 2. RIFE 插帧 ----
            self.log("[*] 步骤 2/3: RIFE AI 插帧 (%.2f 倍)..." % ratio)
            cmd_rife = [rife, "-i", temp_in, "-o", temp_out, "-m", model,
                        "-n", str(total_out), "-f", "%08d" + ext, "-v"]
            done = [0]

            def on_rife(line):
                if "done" in line:
                    done[0] += 1
                    self._set_progress(0.25 + 0.60 * min(1.0, done[0] / float(total_out)))
                elif re.search(r"error|invalid|failed", line, re.I):
                    self.log("[!] RIFE: " + line.strip()[:160])

            self._run_subprocess(cmd_rife, on_rife)

            produced = len([n for n in os.listdir(temp_out) if n.lower().endswith(ext)])
            if produced != total_out:
                self.log("[!] 提示：RIFE 输出 %d 帧，预期 %d 帧" % (produced, total_out))

            # ---- 3. 合成（可叠加 setpts / fps / atempo + 色彩修正） ----
            self.log("[*] 步骤 3/3: FFmpeg 合成视频...")
            out_video = unique_path(os.path.join(
                base_dir, "【%s】%s" % (name_tag, os.path.basename(video_path))))
            out_ext = os.path.splitext(out_video)[1].lower()

            vf_parts = []
            if slow_factor > 1:
                vf_parts.append("setpts=%s*PTS" % fmt_num(slow_factor))
                vf_parts.append("fps=%s" % new_rate)
            vf_parts.append(COLOR_FIX_FILTER)
            vf = ",".join(vf_parts)

            cmd_merge = [ffmpeg, "-y", "-hide_banner", "-nostats", "-progress", "pipe:1",
                         "-framerate", new_rate, "-start_number", "1",
                         "-i", os.path.join(temp_out, "%08d" + ext),
                         "-i", video_path,
                         "-map", "0:v", "-map", "1:a?", "-map", "1:s?",
                         "-vf", vf,
                         "-c:v", "libx264", "-crf", "20", "-preset", "medium",
                         "-pix_fmt", "yuv420p"]
            cmd_merge += color_tail_args()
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

            try:
                self._run_subprocess(cmd_merge, on_merge)
                self._set_progress(1.0)
                if not os.path.exists(part_video) or os.path.getsize(part_video) <= 0:
                    raise RuntimeError("合成结束但没有找到输出文件")
                os.replace(part_video, out_video)
                self.log("🎉 大功告成！视频保存在:\n%s" % out_video)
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
        startupinfo = self._get_startupinfo()
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, bufsize=1, encoding="utf-8", errors="replace",
                                    startupinfo=startupinfo)
        except OSError as e:
            raise RuntimeError("无法启动 %s: %s" % (os.path.basename(cmd[0]), e))
        self.current_process = proc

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
        self.current_process = None

        if not self.is_running:
            raise SystemExit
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
        self.is_running = False
        self.log("[*] 任务结束。")

        def apply():
            try:
                self.btn_start.configure(state="normal", text="🚀 开始 AI 插帧")
                self.btn_stop.configure(state="disabled", text="⏹ 停止")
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
                self.is_running = False
                proc = self.current_process
                if proc is not None:
                    self._terminate(proc)
                self._cleanup_temp()
                self.destroy()
        else:
            self.destroy()


if __name__ == "__main__":
    app = InterpolatorApp()
    app.protocol("WM_DELETE_WINDOW", app.on_closing)
    app.mainloop()
