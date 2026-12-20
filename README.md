# AI插帧工具

[![tests](https://github.com/NAXD-naxd/AIVideoInterpolator/actions/workflows/ci.yml/badge.svg)](https://github.com/NAXD-naxd/AIVideoInterpolator/actions/workflows/ci.yml)

> ## ⚠️ 免责声明
>
> **本工具仅用于个人学习和你有权处理的视频素材（如自己拍摄、自己制作、已获得授权的内容）。**
> **请勿用于侵权分发或任何违反当地法律法规的行为；使用本工具产生的一切后果由使用者自行承担。**

一个 Windows 桌面小工具（Python + CustomTkinter + FFmpeg + RIFE/ncnn-Vulkan）：
把视频逐帧拆出来，用 RIFE 做 AI 补帧，再合成回去；也可以只拉长时间轴（慢放/封装）而跳过 RIFE。

![界面截图](docs/screenshot.png)

（截图里的路径/文件名是示例，不是真实素材。）

## 功能

- **RIFE AI 插帧**：2 倍 / 4 倍，或自定义目标帧率（`60`、`59.94`、`60000/1001` 等，保留分数精度）
- **时间轴拉长（慢放）**：拉长倍率 1.0~16（2.0 = 总时长 ×2 = 0.5x 慢放），视频 `setpts`、音频 `atempo` 同步
- **仅拉长时间轴/封装（跳过 RIFE 插帧）**：不拆帧、不调 RIFE，一次 FFmpeg 完成，不产生临时帧
- **插帧 + 慢放叠加**：在 RIFE 合成阶段同样叠加 `setpts` / `fps` / `atempo`
- **中间帧格式**：PNG（无损，原方案）/ JPEG（省 60~75% 临时空间，轻微有损）
- **性能模式**：RIFE 可按 `0.75×` / `0.5×` 分辨率插帧，合成时放大回源分辨率；弱显卡提速明显，细节会变软
- **编码器可选**：x264 质量/快速/极速，或自动检测 NVENC / QSV / AMF 硬件编码（不可用时回退 x264 快速）
- **临时目录可选**：默认视频所在目录，可指定另一块盘；分别检查临时盘与输出盘空间
- **阶段耗时日志**：拆帧 / 插帧 / 合成 / 总计耗时；RIFE 结束后立即释放拆帧临时目录
- **暂停 / 继续**：处理中挂起当前 FFmpeg / RIFE 子进程（不继续占 CPU/GPU），点「继续」恢复；暂停中仍可停止
- **省空间流水线（v1.7）**：可选开启「边插边编码」；RIFE 每写出一个输出帧，就按序号送入 FFmpeg `image2pipe` 编码进 `.part`，消费后立即删除该帧。输入帧仍需先全部拆完
- 线程安全 UI（队列）、真实进度（三阶段 + 单次模式）、暂停/继续、停止按钮、临时目录清理、输出不覆盖（自动 `(1)`）
- 输出色彩标签统一 bt709 / limited range（修正 PNG/JPEG 中间帧导致 pc/bt470bg 偏色）
- `.part` 临时输出：成功才改名，停止/失败不留半截文件

## 使用说明

1. 选视频（mp4 / mkv / avi / mov / flv / ts / webm）
2. **插帧倍率**：2 倍 / 4 倍；或在「自定义目标帧率」填目标 fps（留空 = 按上面的倍率）。
   填了自定义帧率后倍率按 `目标fps ÷ 原fps` 自动算（可小数倍，如 10fps→25fps = 2.5 倍）。
   目标帧率必须高于原视频帧率（AI 插帧只能加帧），上限 240 fps。
3. **时间轴拉长倍率**（默认 1.0）：`2.0` = 总时长 ×2 = 0.5x 慢放。
   - 勾「仅拉长时间轴/封装（跳过 RIFE 插帧）」：直接一次 FFmpeg，不拆帧不调 RIFE
     - 勾选后若填了目标帧率（留空且倍率 >1 时按倍率决定），会追加 `fps=...` 生成 CFR 容器
     - 音频用 `atempo` 同步变慢并重编码 AAC 320k；`slow=1` 时音频 `copy`
   - 不勾选时在原 RIFE 合成阶段叠加 `setpts` + `fps` + `atempo`
4. **中间帧格式**：PNG（无损）/ JPEG（省空间，轻微有损）
5. 可选：点 **「⚙ 设置」** 设置性能模式、视频编码器、临时目录；空间紧张时可勾 **「边插边编码」**（见下方「省空间流水线」）
6. 点「开始 AI 插帧」；中途可点「暂停」挂起当前处理，点「继续」恢复；点「停止」立即终止并清理临时目录
   - 暂停时进度标签会显示「（已暂停）」；暂停中也可以直接停止或退出程序

输出在视频同目录，文件名带标识：

- 纯拉长：`【慢放2x_60fps】原文件名.mp4` / `【封装】原文件名.mp4` / `【封装_60fps】原文件名.mp4`
- 插帧 + 拉长：`【插帧_2x_慢放2x】原文件名.mp4`（只插帧则是原来的 `【插帧_2x】…` / `【插帧_60fps】…`）

重名自动加 `(1)`，不会覆盖。

> 慢放 + 目标帧率是给「0.5x 慢放 + 60fps 容器」这类玩法准备的（比如原 48fps、慢放 2 倍、目标 60fps）。
> 拉长后输出帧数 = 输入帧数 × 倍率（RIFE 合成阶段会再按 `setpts`/`fps` 补帧）。

## 速度优化

![性能设置](docs/settings.png)

（「⚙ 设置」弹窗：性能模式、视频编码器、临时目录、省空间流水线。）

- **性能模式**（RIFE 输入分辨率）：
  - `原画质（1.0×）`：保持原分辨率，默认
  - `均衡（0.75× 分辨率）` / `提速（0.5× 分辨率）`：RIFE 只处理缩小后的帧，合成时用 bicubic 放大回源分辨率
  - 输出分辨率不变；降低的是插帧推理分辨率。GPU 推理占比越高（如弱核显、高分辨率素材）效果越明显；
    代价是画面细节变软，字幕/纹理等高频内容可能更明显
  - 只影响 RIFE 插帧；「仅拉长/封装」不降分辨率
- **视频编码器**：
  - `x264 质量`（CRF 20 + preset medium，默认）、`x264 快速`（preset fast）、`x264 极速`（preset veryfast）
  - `硬件编码（自动检测）`：依次实际试编 NVENC / QSV / AMF，全部不可用时回退 x264 快速并写日志
  - 硬件编码的画质、体积和 x264 略有差异，适合想进一步加快最终合成的场景
- **临时目录**：默认在视频目录；可改到空间大、速度快的本地 SSD/NVMe 盘，程序会分别检查临时盘与输出盘的空间
- **耗时日志**：每次任务结束会显示 `拆帧 / 插帧 / 合成 / 总计` 耗时，方便判断瓶颈在 RIFE、磁盘还是编码
- **释放空间**：RIFE 读完拆帧后立即删除输入临时帧，合成阶段只需保留 RIFE 输出帧

> 如果瓶颈是 RIFE 处理（目标 GPU 利用率高、插帧阶段远慢于拆帧/合成），优先试性能模式；
> 如果瓶颈是最终编码，再试硬件编码。两者可以叠加。性能模式会牺牲一部分画面细节，请自己权衡。

### 省空间流水线（v1.7）

在 **「⚙ 设置」→ 省空间流水线** 勾选 **「边插边编码（仅 RIFE 模式）」**。开启后：

```text
普通模式：拆帧 → RIFE 写完全部输出帧 → FFmpeg 合并
省空间：  拆帧 → RIFE 每写出帧 → 按序号经 image2pipe 送入 FFmpeg → .part
                                          ↑                               ↓
                                     消费后立即删除输出帧
```

- RIFE 的多个 save 线程可能乱序完成；程序等齐前序帧号后才送入 FFmpeg，避免视频帧顺序错乱。
- **输入帧仍需先全部拆完**（RIFE 启动时只认识当时的输入目录）；省下的是 RIFE 输出帧和合并阶段的中间空间。
- 2× 插帧时，理论上图片中转空间从约 `输入 N + 输出 2N` 降到 `输入 N + 少量输出缓冲`；
  4× 时从约 `5N` 降到 `N + 少量缓冲`。最终 `.part` 本身仍会占空间。
- 编码与 RIFE 会并行；如果 CPU 编码明显慢于 RIFE，输出缓冲会增多，所以本模式是**可选**的，默认仍用普通模式。
- 暂停/继续/停止会同时作用于 RIFE 和编码器；任务失败或停止时仍会删除 `.part` 与临时目录。
- 实现没有修改 RIFE，而是读取 `rife-ncnn-vulkan -v` 的「输出文件 done」日志来发现已写完的帧。

## 流程

```
FFmpeg 拆帧 (PNG/JPEG) → RIFE 插帧 (-n 目标帧数) → FFmpeg 合成
   H.264 (libx264 质量/快速/极速，或硬件编码) + 原音轨 copy / 慢放时 atempo+AAC + 字幕 copy/mov_text
```

开启省空间流水线后，RIFE 不再等全部输出帧写完；每帧写完就按序号通过 `image2pipe` 送入同一个
FFmpeg 编码进程，直接写入 `.part`，消费掉的图片立即删除。

- 目标帧率保留精确分数：原 `24000/1001` × 2 → `48000/1001`，用 `-framerate` 传
- 色彩：滤镜链末尾 `scale=out_range=tv:out_color_matrix=bt709,setparams=…bt709…`，
  输出加 `-color_range tv -colorspace bt709 -color_primaries bt709 -color_trc bt709`，
  x264 用 `-x264-params`、硬件编码用 `h264_metadata` bsf 强制写 H.264 VUI（PNG 中间帧自带 sRGB 标签会盖掉这些）
- 三个阶段的进度：拆帧/合成解析 ffmpeg `-progress` 的 `out_time_us`，RIFE 数「done」行；
  单次模式进度 = `out_time_us ÷ (原时长 × 拉长倍率)`

## 环境要求

- Windows 10/11 x64
- **支持 Vulkan 的显卡与驱动**（AI 插帧用 rife-ncnn-vulkan；Intel/AMD/NVIDIA 均可，
  需要装好显卡驱动）。没有可用 Vulkan 设备时 RIFE 会失败或极慢。
  - 不想用 RIFE 时勾「仅拉长时间轴/封装」，纯 FFmpeg（CPU）即可。
  - 弱核显可先试「⚙ 设置」里的性能模式（0.5× 输入能明显缩短 RIFE 耗时，但细节会变软）。
- 硬件编码是可选的：需要对应显卡/驱动以及 ffmpeg 支持；程序会自动试编检测，
  不可用时回退 x264 快速，不影响任务运行。
- 从源码运行：Python 3.10+，`pip install customtkinter`；源码运行同样需要 `bin/` 里的 FFmpeg / RIFE。

### 磁盘空间警告 ⚠️

- **RIFE 模式**会把整段视频拆成图片帧，临时帧 + 输出可能非常占空间：
  1080p 2 分钟 30fps、2 倍、PNG 中间帧大约要 **10 GB** 上下；
  选 **JPEG 中间帧**可省 60~75%（实测 1440×1080 一帧 PNG 803 KB / JPEG 205 KB）。
- 临时目录 `rife_in_*` / `rife_out_*` 默认建在**视频所在目录**，也可以在「⚙ 设置」里改到另一块盘；
  中途会占用大量空间，结束自动删除。视频在空间小的盘上时，建议先挪到空间大的盘，或指定空间大的临时目录。
- 勾选 **「边插边编码」** 后，输出帧在送入 FFmpeg 后立即删除，通常能显著降低峰值；程序会按
  「输入帧 + 约 5%（至少 30 帧）输出缓冲」估算，但 CPU 编码过慢时缓冲会继续增长。
- 程序启动前会估算空间并弹窗提醒（不足时只是让你确认，不会硬拦）；临时目录与输出目录在不同磁盘时，会分别检查和提示。
- 性能模式会按缩小后的分辨率估算并实际减少临时帧，但最终输出仍按源分辨率。
- 「仅拉长时间轴/封装」不产生临时帧，只需要输出文件的空间（约为原体积 × 拉长倍率）。

## 下载 exe / 从源码运行 / 构建

### 直接下载
到 [Releases](https://github.com/NAXD-naxd/AIVideoInterpolator/releases) 下载
`AIVideoInterpolator-v1.7.0.exe`（自带 FFmpeg、FFprobe、RIFE 与 rife-v4.6 模型，约 110 MB；
包含 v1.6 的暂停/继续与 v1.7 的省空间流水线）。

### 从源码运行

```powershell
python -m pip install customtkinter
pwsh scripts/fetch_bins.ps1        # 下载 FFmpeg / RIFE 到 bin/（压缩包合计约 550 MB，带 SHA256 校验）
python AIVideoInterpolator.py
```

`bin/` 里的第三方程序不提交到仓库，来源/放置路径/校验方法见 [bin/README.md](bin/README.md)。

### 自己打包

```powershell
python -m pip install pyinstaller customtkinter
pwsh scripts/fetch_bins.ps1
python -m PyInstaller AIVideoInterpolator.spec --noconfirm --clean
# 产物：dist\AIVideoInterpolator.exe
```

## 测试

```powershell
python -m py_compile AIVideoInterpolator.py tests/test_core.py
python tests/test_core.py
```

`tests/test_core.py` 覆盖纯逻辑（fps/慢放倍率解析、atempo 串联、帧率分数、空间估算、输出重名、颜色参数、
性能档位与尺寸缩放、编码器参数、合并滤镜、盘符判断、耗时格式、RIFE 完成行解析、乱序帧排序），
以及 Windows 下用一个 Python 子进程验证暂停/继续时的进程挂起。
**不跑 RIFE、不调用 FFmpeg、不需要 Vulkan**。CI 也只跑这两步；RIFE/QSV 的真实端到端测试在本地带 GPU 的机器上做，
不在 Actions 里运行。

## 常见问题（FAQ）

**Q：被杀毒软件 / SmartScreen 报毒？**
PyInstaller 单文件 + 内嵌 FFmpeg/RIFE + 没有代码签名，启发式误报很常见；也可能是因为「解压自身再执行」。
可以从源码运行（`python AIVideoInterpolator.py`）或按上面的命令自己打包；也可以把 exe 目录加白名单/核对 SHA256。
不放心就别关闭安全软件，先放到虚拟机里试。

**Q：没有独立显卡/显卡不支持 Vulkan，会怎样？**
RIFE 走 Vulkan（rife-ncnn-vulkan 默认 `-g auto`）。没有可用 Vulkan 设备时 RIFE 会报错；
核显（如 Intel HD）能跑但非常慢。这种情况建议勾「仅拉长时间轴/封装（跳过 RIFE）」——纯 FFmpeg，不依赖 Vulkan。
如果必须用 RIFE，可以先试「⚙ 设置」里的性能模式 + JPEG 中间帧；但仍会受核显算力限制，最好换有 Vulkan 的独显机器。
（或自行换用 CPU 版的 rife，本项目默认不带。）

**Q：怎么让插帧更快？**
优先看耗时日志：如果「插帧」远大于「拆帧/合成」，瓶颈在 RIFE：
- 试「⚙ 设置」→ 性能模式（0.75× / 0.5× 输入分辨率，输出仍会放大回源分辨率，细节会变软）
- 换一块更快的显卡，或降低目标帧率/分辨率
如果「合成」明显偏慢或 CPU 占用高：
- 试「⚙ 设置」→ 视频编码器：x264 快速/极速，或硬件编码（自动检测 NVENC/QSV/AMF）
- 硬件编码失败会自动回退 x264 快速，更新显卡驱动后再试
另外：临时目录放到空间大、速度快的本地 SSD；JPEG 中间帧能减少临时空间的读写量。

**Q：省空间流水线真的省空间吗？**
省的是 **RIFE 输出帧**：开启后输出帧一边送入 FFmpeg 编码、一边删除，不再等 RIFE 写完全部帧才合成。
2× 插帧时理论图片峰值从约 `输入 N + 输出 2N` 降到 `输入 N + 少量缓冲`，4× 时从 `5N` 降到 `N + 少量缓冲`；
输入帧仍需在 RIFE 启动前全部拆完，所以拆帧阶段仍会占 `N` 张图片的空间。
最终 `.part` 也会占空间；如果 CPU 编码明显慢于 RIFE，输出缓冲会变大。默认仍走普通模式，可在
「⚙ 设置」里自行勾选。暂停/继续/停止会同时作用于 RIFE 和编码器。

**Q：为什么不改成 RIFE 只输出新增帧、再和原帧合并？**
RIFE 在计算时间步为 0/1 的原帧时会直接复制输入，不会跑神经网络（[源码](https://github.com/nihui/rife-ncnn-vulkan/blob/20221029/src/rife.cpp#L2470)）；
它慢主要是因为新增帧的 GPU 推理，而不是原帧拷贝。只输出新增帧能省原帧的写盘、编码和临时空间，
但不会减少新增帧的推理量；要实现它还得自己改 RIFE 并重新编译、维护分支。v1.7 的省空间流水线解决的是
「输出帧别堆在磁盘上」的问题，并没有改变 RIFE 的输出帧集合。

**Q：JPEG 中间帧画质差吗？**
JPEG 中间帧是**轻微有损**（`-qscale:v 1`，最高质量档），而且最终合成还会再编码一次 H.264（CRF 20）。
追求无损中间帧就选 PNG，代价是磁盘占用大得多。

**Q：慢放后没声音 / 音画不同步？**
慢放时音频用 `atempo` 串联合并（单次合法范围 0.5~2.0，超出自动串联）并重编码 AAC 320k，时长与画面一致。
源没有音轨时不会加音频参数，正常。若源有多条音轨且机器资源紧张，可先只保留一条。

**Q：为什么输出比输入的帧率设置还「高」？**
慢放与目标帧率是独立的两件事：`setpts` 拉长时间轴后再用 `fps` 生成恒定帧率容器，
等于按目标 fps 补帧容器；实际信息量仍由源视频和是否插帧决定。

**Q：插帧后的「鬼影」？**
RIFE 是 AI 生成的中间帧，大幅运动、遮挡、字幕闪烁处可能出现鬼影/伪影；这是模型限制，不是编码问题。

## 项目结构

```
AIVideoInterpolator.py      主程序（单文件）
AIVideoInterpolator.spec    PyInstaller 配置
version_info.txt            exe 版本信息（1.7.0.0）
favicon.ico                 程序图标（第三方素材，见下方图标版权声明）
docs/screenshot.png         界面截图（中性示例路径）
docs/settings.png           性能 / 编码 / 省空间设置弹窗截图
bin/README.md               依赖说明（二进制不入库）
scripts/fetch_bins.ps1      下载 FFmpeg / RIFE 到 bin/
tests/test_core.py          纯逻辑测试
.github/workflows/          CI（只跑逻辑测试/编译）与 Release（打 tag 自动打包发布）
CHANGELOG.md
```

## 第三方组件与许可证

本项目**代码**以 MIT 授权（见 [LICENSE](LICENSE)）。运行时依赖 / 打包进 exe 的第三方组件**不随仓库分发**，
由 `scripts/fetch_bins.ps1` 从官方下载，各有自己的许可证：

| 组件 | 用途 | 许可证 | 来源 |
|---|---|---|---|
| [FFmpeg](https://ffmpeg.org/)（ffmpeg.exe / ffprobe.exe） | 拆帧、合成、滤镜 | **GPL v3**（gyan.dev essentials build） | <https://www.gyan.dev/ffmpeg/builds/> |
| [rife-ncnn-vulkan](https://github.com/nihui/rife-ncnn-vulkan) | AI 插帧（含 ncnn 推理） | **MIT**（© nihui） | <https://github.com/nihui/rife-ncnn-vulkan/releases> |
| RIFE 模型（rife-v4.6 等） | 补帧模型权重 | 同 rife-ncnn-vulkan 发行包 | 同上 |
| ncnn | 神经网络推理库（内嵌在 RIFE 中） | BSD-3-Clause | <https://github.com/Tencent/ncnn> |
| Vulkan | 图形 API（系统驱动） | Khronos 规范 | 显卡驱动自带 |
| vcomp140.dll | MSVC 运行库（RIFE 包附带） | Microsoft 可再分发运行库 | RIFE Windows 包 |
| [CustomTkinter](https://github.com/TomSchimansky/CustomTkinter) | GUI | MIT | PyPI |

> 再分发打包好的 exe 时请连带遵守 FFmpeg 的 GPL 等许可证（提供许可证文本与源码获取方式）。
> `favicon.ico` 使用《蔚蓝档案》砂狼白子（Shiroko Sunaookami）的同人图片，版权归 **NEXON Games / Yostar** 及原画作者所有，**不在 MIT 授权范围内**，仅作非商业程序图标使用；详见 [LICENSE](LICENSE) 的「图标声明」。

## License

[MIT](LICENSE) © 2026 NAXD-naxd

---

## English

**AI插帧工具 (AI Frame Interpolation Tool)** — a Windows GUI (Python + CustomTkinter + FFmpeg + RIFE)
that interpolates video frames with RIFE (rife-ncnn-vulkan) and re-merges them, with optional
timeline stretching (slow motion).

> **Disclaimer**: for personal learning and videos you are entitled to process only.
> Do not use it for infringing distribution or anything illegal. You are solely responsible for your use.

Features: RIFE interpolation (2×/4× or custom target fps such as 60 / 59.94 / 60000/1001),
timeline stretch 1.0–16× (video `setpts` + audio `atempo` chain), a single-pass
"stretch/remux only (skip RIFE)" mode, JPEG/PNG intermediate frames, thread-safe UI with
per-stage progress, Pause/Resume and Stop buttons, no-overwrite output names, bt709/tv color tagging.
v1.7 adds an optional **streaming disk-saving mode** ("边插边编码"): RIFE's output frames are
reordered by index and piped into one FFmpeg encoder via `image2pipe`; each frame is deleted after it
has been consumed, and the encoder writes directly to `.part`. A 2× run drops from roughly `N input +
2N output` image frames to `N input + a small buffer` (the input frames still all have to be
extracted first); an encoder slower than RIFE can increase the buffer. Pause/Resume/Stop act on both
RIFE and the encoder. RIFE itself is not modified — the program parses its `-v` "done" lines.
v1.6 adds **Pause/Resume**: the Pause button suspends the running FFmpeg/RIFE child process via
`NtSuspendProcess` (no CPU/GPU work while paused); Resume calls `NtResumeProcess`. Pausing works both
inside a stage and at stage boundaries, still allows Stop, and marks the percentage with "(已暂停)".
v1.5 adds **performance mode** (RIFE on 0.75× or 0.5× input resolution, upscaled back to source size;
softer details), selectable H.264 encoders (x264 quality/fast/veryfast, or auto-detected hardware
NVENC/QSV/AMF with x264-fast fallback), an optional temp directory, per-stage timing logs and early
release of extracted input frames after RIFE.

Requirements: Windows 10/11 x64, a **Vulkan-capable GPU** for RIFE (or use the skip-RIFE single-pass mode),
Python 3.10+ for source; the release exe bundles FFmpeg/FFprobe/RIFE. Hardware encoding is optional and
needs a matching GPU/driver; it is tested at runtime and falls back to x264 fast if unavailable.

Disk warning: RIFE mode extracts all frames as images; a 2-minute 1080p30 video at 2× with PNG
intermediates can need ~10 GB of temp space (JPEG intermediates save 60–75%). Temp dirs default next to
the source video, can be moved to another disk in the "⚙ Settings" dialog, and are deleted afterwards.
Temp and output disks are checked separately. Performance mode reduces intermediate frame size (output
stays at source resolution). The streaming disk-saving option deletes output frames after they are fed
to FFmpeg, so the temporary peak is roughly the input frames plus a small output buffer (estimated at
5% of output frames, at least 30 frames); the final `.part` still takes space. The stretch-only mode
needs no temp frames.

Use: pick a video, choose multiplier / custom target fps, optionally set timeline stretch (2.0 = 0.5× slow),
optionally tick "stretch/remux only (skip RIFE)", choose PNG or JPEG intermediates, optionally open
"⚙ Settings" for performance mode / encoder / temp directory / streaming disk-saving mode, then press Start.
During processing, press Pause to suspend, Resume to continue, or Stop to cancel and clean up.
Output is written next to the source as `【插帧_2x_慢放2x】name.mp4` / `【慢放2x_60fps】name.mp4` etc.

FAQ: antivirus false positives are common with PyInstaller + bundled FFmpeg/RIFE (unsigned); run from
source or build yourself. Without a Vulkan GPU RIFE fails or is very slow — use the skip-RIFE mode,
or try performance mode if you must use RIFE. JPEG intermediates are slightly lossy; choose PNG if you
need lossless frames (the final H.264 CRF 20 encode is lossy either way). For speed, read the stage timing
logs: if RIFE interpolation dominates, try performance mode; if final encoding is slow, try a faster x264
preset or hardware encoding. RIFE already skips neural inference for original frames (timestep 0/1) and
only copies them, so a "write only newly interpolated frames" build would mainly save I/O and disk, not GPU
inference; it is not included because it requires a custom RIFE build. The v1.7 streaming option instead
reduces output-frame disk usage without modifying RIFE: it consumes and deletes each output frame after
piping it to FFmpeg, while input frames are still fully extracted first.

Tests: `python tests/test_core.py` (logic tests including RIFE done-line parsing / frame ordering, plus a
Windows child-process Pause/Resume check; no RIFE/FFmpeg/Vulkan). Build: `pwsh scripts/fetch_bins.ps1` then
`python -m PyInstaller AIVideoInterpolator.spec --noconfirm --clean`.

Third-party binaries are **not** in the repo (fetched by `scripts/fetch_bins.ps1`):
FFmpeg (GPL v3), rife-ncnn-vulkan (MIT), RIFE models, ncnn (BSD-3-Clause), vcomp140.dll (MSVC runtime),
CustomTkinter (MIT). Code is MIT licensed © 2026 NAXD-naxd.

Icon notice: `favicon.ico` is fan art of Shiroko Sunaookami from *Blue Archive*; copyright belongs to
NEXON Games / Yostar and the original artist. It is **not** covered by the MIT license and is used
only as a non-commercial app icon. Replace it before redistributing commercially.
