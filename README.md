# Krita + ComfyUI 启动器

当前正式版本：**1.2.5**。

[下载最新启动器](https://github.com/a1097473800-source/krita-launcher-update/releases/latest/download/KritaLauncherSetup.exe) · [1.2.5 发布说明](https://github.com/a1097473800-source/krita-launcher-update/releases/tag/1.2.5)

现有学员可以在“环境维护 → 一键更新启动器”检测更新。下载的 EXE 是独立启动器，放在普通文件夹运行即可。需要原 Krita AI 安装入口时，将它放在原启动器目录，与“安装环境包(必留)”并列。

## 1.2.5 更新

- 一键启动改为快速检查后直接启动 ComfyUI，取消每次启动前的 90 秒全量阻塞体检。
- 驱动不满足要求或没有可用 NVIDIA 显卡时，可选择 **CPU 兼容模式（--cpu）** 启动。
- 修复打包启动器向内置 Python 传递环境变量造成的异常；控制台显示退出码、底层错误和诊断阶段，检测超时不再输出整段源码。
- “环境维护 → 2. 检测 / 修复环境（含 Torch）”支持课程 **CUDA 12.8 Torch**，优先使用南京大学镜像并校验下载包；符合条件的旧 cu130 环境可通过维护功能迁移。

- “软件安装 → 手动下载”：打开课程百度网盘，提取码 **n35a**。下载 comfyui_core.zip 和整个 models 文件夹，保持分类目录；再由启动器自动解压和放置模型。
- “环境维护 → 检测 / 修复依赖”：普通依赖优先使用清华源，阿里云源备用；显示下载进度、速度、耗时和等待提示。
- 可从同版压缩包恢复内置 Python / Torch，保留旧 Python 备份，模型和工作流留在原处。
- 在线资源下载保留断点并校验；更新校验包身份、备份原文件并确认新版启动。

**GitHub 提供启动器及修复源码。** ComfyUI 核心环境与大型模型仍通过课程资源渠道单独提供；仅更新 EXE 不会自动替换已经安装的 Torch。若旧环境有驱动兼容问题，请运行上述检测 / 修复功能，或选择 CPU 兼容模式。

## 文件校验

- 文件：`KritaLauncherSetup.exe`
- 大小：`22802277` 字节
- SHA256：`a7c4c49bf4887d1bb8e77992c28403e5f9021e2d89d1d9e65ea969dbb9670c11`

## 源码与构建

原始完整 Python 源码已丢失。source 目录保存本次可编辑修复层及测试，界面仍依赖原 EXE 中的编译模块。这份备份不能视为完整原始源码。

使用 **Python 3.10**（只需标准库）执行：

```powershell
python -X utf8 -B source/rebuild.py ORIGINAL.exe KritaLauncherSetup.exe
```

构建输入必须是未修改的原始 1.2.1 启动器：

- [原始构建基准](https://github.com/a1097473800-source/krita-launcher-update/releases/download/v1.2.1/KritaLauncherSetup.exe)
- SHA256：8eec43719347e82f4480c9786827e1988b05f457621c8f42c3c4b80d9b4b653a

后续版本统一修改 source/launcher_build.py；构建脚本从完成的 EXE 自动生成 version.json 的版本、长度和哈希。请先上传并验证同版 EXE，再更新 main 的 version.json。不要复用已发布版本号上传不同内容。

在 source 目录运行测试（默认寻找上一级预览文件名，可指定正式 EXE）：

```powershell
$env:KRITA_UPDATE_TEST_EXE = (Resolve-Path ../KritaLauncherSetup.exe).Path
python -X utf8 -B -m unittest discover -s tests -v
```

本次发布前重新执行 **77 项测试，全部通过**，包含成品 EXE 版本校验、下载校验、配置保留、替换失败回退、更新重启、快速启动、CPU 模式及 Torch 修复路径。各学员电脑的驱动、硬件和实际课程生图仍需按具体环境验收。
