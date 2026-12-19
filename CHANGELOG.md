# 更新日志

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。

## [1.4.0] - 2026-12-19

首个公开版本。

### 新增

- **时间轴拉长（慢放）**：`时间轴拉长倍率` 1.0~16（`2.0` = 总时长 ×2 = 0.5x 慢放）
  - 视频 `setpts={slow}*PTS`，音频用 `atempo={1/slow}` 链（单次合法 0.5~2.0，超出自动串联）并重编码 AAC 320k
  - 可与 RIFE 插帧叠加：在最终合成阶段应用 `setpts` + `fps` + `atempo`；合成进度按 `原时长 × 拉长倍率` 计算
- **仅拉长时间轴/封装（跳过 RIFE 插帧）**：不拆帧、不调 RIFE，一次 FFmpeg 完成，不产生临时帧；
  指定目标帧率（或按倍率）时追加 `fps=...` 生成 CFR 容器（如原 48fps、慢放 2 倍、目标 60fps）
- 输出命名带标识：纯拉长 `【慢放2x_60fps】…`、`【封装】…`；插帧+拉长 `【插帧_2x_慢放2x】…`
- **色彩标签修正**：滤镜链末尾 `scale=out_range=tv:out_color_matrix=bt709,setparams=…bt709…`，
  输出加 `-color_range tv -colorspace bt709 -color_primaries bt709 -color_trc bt709`，
  并用 `-x264-params` + `h264_metadata` bsf 强制 H.264 VUI（解决 PNG/JPEG 中间帧 pc/bt470bg 偏色）
- 自定义目标帧率（`60` / `59.94` / `60000/1001`，Fraction 保留精度）、JPEG 中间帧（省 60~75% 空间）
- 纯逻辑测试 `tests/test_core.py`；CI 只跑 `py_compile` + 纯逻辑测试；打 `v*` tag 自动打包发布
- 程序图标使用《蔚蓝档案》砂狼白子（Shiroko Sunaookami）同人图，版权归 NEXON Games / Yostar 及原画作者，
  **不在 MIT 授权范围内**（详见 [LICENSE](LICENSE) 的「图标声明」）

### 修正

- **RIFE `-n` 语义**：`-n` 是「目标总帧数」不是倍率——旧版传 2/4 会把任何长视频变成 2/4 帧；
  现在按 `输入帧数 × 倍率` 传目标帧数
- 后台线程不再直接改 Tk 控件（进度/按钮走队列），避免偶发卡死/崩溃
- 新增「停止」按钮：0.2 秒内终止当前 FFmpeg/RIFE 进程并清理临时目录
- 拆帧/合成阶段用 `-progress pipe:1` 的 `out_time_us` 推真实进度；RIFE 按已完成帧数推进
- 输出先写 `.part` 再改名：停止/失败不留半截文件；同名输出自动加 `(1)`
- 子进程失败时把最后几行输出带回界面；MP4 字幕转 `mov_text` + `faststart`
- 旧版 spec 里写死的 customtkinter 本机路径改为 `collect_data_files`

### 兼容

- 保留 Python 3 + CustomTkinter；Windows `bin/` 资源路径逻辑不变
- 上一个内部版本 v1.3 的命令行行为（2×/4×、自定义帧率、PNG/JPEG 中间帧、旧输出名）全部保留；
  `slow=1` 时输出名与旧版一致

## 内部版本（1.0 ~ 1.3，未单独发布）

- 1.0：FFmpeg 拆帧 + RIFE 插帧 + FFmpeg 合成的三阶段流程
- 1.1：修复 RIFE `-n`、线程安全 UI、停止按钮、阶段进度、精确分数帧率、磁盘估算、输出不覆盖、色彩与字幕处理
- 1.2：中间帧格式 PNG / JPEG 可选
- 1.3：自定义目标帧率（Fraction 解析 60 / 59.94 / 60000/1001）
