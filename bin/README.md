# bin/ —— 第三方依赖（不入库）

本目录放运行 **AI插帧工具** 需要的第三方程序。它们体积大（FFmpeg 约 100 MB/个；
RIFE 发行包约 431 MB，含多套模型，脚本只取其中 6 个文件），
而且各有自己的许可证（FFmpeg 是 GPL），所以**不随仓库分发**。

用脚本一键下载（推荐）：

```powershell
pwsh scripts/fetch_bins.ps1          # 下载到仓库根的 bin/
pwsh scripts/fetch_bins.ps1 -Force   # 强制重新下载
```

脚本会从官方地址下载、解压、复制到本目录，并对每个文件做 SHA256 校验。

## 放哪些文件 / 从哪来

| 文件（相对 `bin/`） | 来源 | 版本 | 说明 |
|---|---|---|---|
| `ffmpeg.exe` | [gyan.dev FFmpeg builds](https://www.gyan.dev/ffmpeg/builds/) 的 essentials build（项目侧固定为 `ffmpeg-9.0.2-essentials_build.zip`，脚本从 [GyanD/codexffmpeg GitHub 镜像](https://github.com/GyanD/codexffmpeg/releases/tag/9.0.2) 下载，与 gyan.dev 同包） | 9.0.2 | 拆帧 / 合成 / 滤镜 / 音频 |
| `ffprobe.exe` | 同上 | 9.0.2 | 读精确帧率、分辨率、时长、有无音轨 |
| `rife-ncnn-vulkan.exe` | [nihui/rife-ncnn-vulkan Releases](https://github.com/nihui/rife-ncnn-vulkan/releases) `20221029` 的 windows zip | 20221029 | AI 插帧（Vulkan） |
| `vcomp140.dll` | 同上 zip | — | MSVC 运行库（RIFE 包自带） |
| `rife-v4.6/flownet.bin` | 同上 zip 的 `rife-v4.6/` | v4.6 | RIFE 模型权重 |
| `rife-v4.6/flownet.param` | 同上 zip 的 `rife-v4.6/` | v4.6 | RIFE 模型结构 |

直接下载地址（脚本用的就是这两个固定地址）：

- FFmpeg：[gyan.dev 原地址](https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.0.2-essentials_build.zip) ／ 脚本使用的 [GitHub 镜像](https://github.com/GyanD/codexffmpeg/releases/download/9.0.2/ffmpeg-9.0.2-essentials_build.zip)（同一个包）
- RIFE：<https://github.com/nihui/rife-ncnn-vulkan/releases/download/20221029/rife-ncnn-vulkan-20221029-windows.zip>

解压后只需要上面表里这些文件；RIFE zip 里其他模型（rife-v2/v3/rife-anime…）不需要。

## 校验

脚本会自动比对 SHA256（v1.4.0 / v1.5.0 构建时使用的是同一组第三方版本）。

| 文件 | SHA256 |
|---|---|
| `ffmpeg.exe` | `3256173F3F8BFFD7DF12227C68ADF68025EDB1832273A9530688A7BB1ED8EDEC` |
| `ffprobe.exe` | `F0D36ECBBDD3BCFAC3EFA078C96C7271C2E68B3810595552AC3B7F17E9A65C52` |
| `rife-ncnn-vulkan.exe` | `4B970319DB2814C82B15FCEED8193151560A676A9EB63F20D4877BE77B98F44F` |
| `vcomp140.dll` | `54FE6B087528B33C2969143D811EB62F1BD49071D37DE9DB0745FC079764D698` |
| `rife-v4.6/flownet.bin` | `F334ED2260149CE0188A6DCF049844E8B0CDD912E01CBCFB63553157D2508958` |
| `rife-v4.6/flownet.param` | `28DF14D57A225725EE5386F52EBA422488450D37C9F40800ED4F62E8BA846692` |

手动校验（PowerShell）：

```powershell
Get-FileHash bin\ffmpeg.exe -Algorithm SHA256
```

## 许可证

这些二进制不适用本项目的 MIT 许可证：

- **FFmpeg**（ffmpeg.exe / ffprobe.exe）：GPL v3（gyan.dev 的 essentials build 为 GPL 构建）。
  源码与许可证：<https://ffmpeg.org/legal.html>
- **rife-ncnn-vulkan**：MIT（© nihui），见 zip 内 `LICENSE`
- **ncnn**：BSD-3-Clause（RIFE 内嵌）
- **Vulkan**：由系统显卡驱动提供
- **vcomp140.dll**：Microsoft Visual C++ 运行库，随 RIFE 包分发

如果你要再分发打包好的 exe，请同时遵守上述许可证（尤其是 FFmpeg 的 GPL）。
