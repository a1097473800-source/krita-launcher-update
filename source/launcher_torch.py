"""Pinned course CUDA wheels, resumable domestic downloads and staged activation."""
import os
from pathlib import Path
import re
import shutil
import time
import zipfile

from launcher_local import LocalInstallError, check_cancel, emit, sha_file, assert_plain_path

TORCH_VERSION = "2.10.0+cu128"
TORCH_CUDA_VERSION = "12.8"
TORCH_CUDA_API = 12080
LEGACY_COURSE_TORCH_VERSIONS = {"2.10.0+cu130"}

# CPython 3.13 / Windows x64. SHA256 and lengths were checked against both the
# official cu128 index and NJU's byte-range responses.
TORCH_WHEELS = [
    {"name": "torch", "version": "2.10.0+cu128", "size": 2867408009,
     "sha256": "4d1b0b49c54223c7c04050b49eac141d77b6edbc34aea1dfc74a6fdb661baa8c"},
    {"name": "torchvision", "version": "0.25.0+cu128", "size": 9651102,
     "sha256": "e2e0317e3861bba1b5aeba7c1cb4bcd50937cf0bffdbea478619d1f5f73e9050"},
    {"name": "torchaudio", "version": "2.10.0+cu128", "size": 1952082,
     "sha256": "7c819ba73bdad53008238bdf7609c6f0807effe344f7bdc51a9cab397d988766"},
]
TORCH_SOURCES = [("南京大学镜像", "https://mirrors.nju.edu.cn/pytorch/whl/cu128/"),
                 ("PyTorch 官方", "https://download.pytorch.org/whl/cu128/")]


def can_migrate_legacy_torch(report):
    environment = report.get("environment", {})
    current = environment.get("torch_version") or environment.get("packages", {}).get("torch")
    return (
        current in LEGACY_COURSE_TORCH_VERSIONS
        and report.get("driver", {}).get("cuda_api", 0) >= TORCH_CUDA_API
        and report.get("code") in ("driver_too_old", "cuda_unavailable")
    )


def check_torch_target(report):
    environment = report.get("environment", {})
    if not str(environment.get("python", "")).startswith("3.13.") or environment.get("platform") != "win32" or environment.get("machine", "").lower() not in ("amd64", "x86_64"):
        raise LocalInstallError("此课程 Torch 补装适用于 Python 3.13 / Windows 64 位；当前环境不同，请使用匹配的课程包。")
    cuda_api = report.get("driver", {}).get("cuda_api", 0)
    if cuda_api < TORCH_CUDA_API:
        cuda_max = report.get("driver", {}).get("cuda_max")
        detail = f"当前驱动最高支持 CUDA {cuda_max}" if cuda_max else "未检测到可用的 NVIDIA 驱动"
        raise LocalInstallError(f"{detail}，低于课程 Torch 所需的 CUDA {TORCH_CUDA_VERSION}（需 NVIDIA 驱动 570.26 及以上），暂不下载大型 Torch 包。请先更新显卡驱动，或在启动时选择 CPU 兼容模式。")
    current = environment.get("torch_version") or environment.get("packages", {}).get("torch")
    if report.get("code") in ("gpu_architecture", "cpu_torch"):
        raise LocalInstallError(f"当前是显卡架构或其他 Torch 构建的问题；不能靠补装课程 CUDA {TORCH_CUDA_VERSION} 包解决。" + report.get("message", ""))
    if report.get("code") == "driver_too_old" and not can_migrate_legacy_torch(report):
        raise LocalInstallError(f"当前驱动不支持目标 CUDA 版本；不能靠补装课程 CUDA {TORCH_CUDA_VERSION} 包解决。" + report.get("message", ""))
    if current and current != TORCH_VERSION and current not in LEGACY_COURSE_TORCH_VERSIONS:
        raise LocalInstallError("当前 Torch 版本与课程包不同：" + current + "。不会直接覆盖另一套 GPU 环境。")


def check_wheel(path, item):
    if Path(path).stat().st_size != item["size"] or sha_file(path) != item["sha256"]:
        raise LocalInstallError("Torch 文件的长度或官方 SHA256 不一致：" + Path(path).name)
    with zipfile.ZipFile(path) as archive:
        metadata = [name for name in archive.namelist() if name.endswith('.dist-info/METADATA')]
        if len(metadata) != 1:
            raise LocalInstallError("Torch wheel 元数据不完整")
        text = archive.read(metadata[0]).decode('utf-8')
        if not re.search(r'^Name: ' + re.escape(item["name"]) + r'\r?$', text, re.M) or not re.search(r'^Version: ' + re.escape(item["version"]) + r'\r?$', text, re.M):
            raise LocalInstallError("Torch wheel 的包名或版本不匹配")


def repair_python_path(root, report, progress=None, cancel=None):
    """Add only the interpreter's own site-packages, with rollback on failure."""
    from launcher_repair import diagnose_environment
    environment = report.get('environment', {})
    if report.get('code') != 'python_path_error':
        return None
    runtime = Path(root) / 'python_embeded'
    config = runtime / ('python' + ''.join(environment.get('python', '').split('.')[:2]) + '._pth')
    assert_plain_path(config)
    if not config.is_file():
        raise LocalInstallError("找不到对应内置 Python 的路径配置，请从配套包恢复环境。")
    previous = config.read_bytes()
    text = previous.decode('utf-8-sig')
    active = [line.strip().replace('\\', '/') for line in text.splitlines() if line.strip() and not line.lstrip().startswith('#')]
    if 'Lib/site-packages' not in active:
        text += '\nLib/site-packages\n'
    if 'import site' not in active:
        text += '\nimport site\n'
    backup = config.with_name(config.name + '.backup-' + str(time.time_ns()))
    backup.write_bytes(previous)
    temporary = config.with_name(config.name + '.tmp')
    check_cancel(cancel)
    emit(progress, '修复内置 Python 搜索路径', detail='保留原配置备份，只加入本环境的 site-packages')
    try:
        temporary.write_text(text, encoding='utf-8')
        os.replace(temporary, config)
        after = diagnose_environment(root)
        check_cancel(cancel)
        if not after.get('environment', {}).get('module_specs', {}).get('torch'):
            raise LocalInstallError('路径修复后仍找不到 Torch，已撤回配置变更。请从配套包恢复环境。')
        return {"message": "Python 搜索路径已修复；" + after['message'], "report": after,
                "ok": after['code'] == 'ok', "backup": str(backup)}
    except Exception:
        temporary.write_bytes(previous)
        os.replace(temporary, config)
        raise


def install_course_torch(root, progress=None, cancel=None, log=None):
    """Download verified wheels first; activate outside the base runtime packages."""
    from launcher_repair import diagnose_environment, atomic_json, ResumableDownloader, make_opener
    from launcher_dependencies import run_visible
    root = Path(root).resolve()
    assert_plain_path(root)
    emit(progress, '1/5 检查 Torch、Python 和驱动', detail=f'补装课程 CUDA {TORCH_CUDA_VERSION} 配套版本，不先卸载原依赖')
    before = diagnose_environment(root)
    check_cancel(cancel)
    if before['code'] == 'ok':
        return {'message': before['message'] + ' 无需重新安装 Torch。', 'report': before, 'ok': True}
    if before['code'] == 'python_path_error':
        return repair_python_path(root, before, progress, cancel)
    check_torch_target(before)
    cache = root / '_launcher_torch_wheels' / 'cp313-cu128'
    cache.mkdir(parents=True, exist_ok=True)
    total_size = sum(item['size'] for item in TORCH_WHEELS)
    # Account for cached downloads plus expanded Torch wheels and installation.
    if shutil.disk_usage(root).free < total_size * 3 + 512 * 1024**2:
        raise LocalInstallError('Torch 补装需要约 9 GB 可用空间，用于下载缓存和独立安装目录。')
    transaction = str(time.time_ns())
    record = root / '_launcher_dependency_repairs' / ('torch-' + transaction)
    atomic_json(record / 'before.json', before)
    python = root / 'python_embeded/python.exe'
    site = python.parent / 'Lib/site-packages'
    configs = list(python.parent.glob('python*._pth'))
    if configs and not any(re.search(r'(?m)^\s*import site\s*$', p.read_text(encoding='utf-8-sig')) for p in configs):
        raise LocalInstallError('内置 Python 未启用 site，请先修复路径配置或从同版包恢复。')
    wheels = []
    for index, item in enumerate(TORCH_WHEELS, 1):
        filename = f"{item['name']}-{item['version']}-cp313-cp313-win_amd64.whl"
        destination = cache / filename
        phase = f'2/5 下载 Torch 配套包 {index}/3'
        emit(progress, phase, 0, item['size'], filename)
        downloader = ResumableDownloader(opener=make_opener(), timeout=20, retries=5, block_bytes=8 * 1024**2, log=log)
        downloader.fetch([url + filename.replace('+', '%2B') for _, url in TORCH_SOURCES], destination,
                         size=item['size'], sha256=item['sha256'], identity='course-torch:cp313-cu128:' + item['name'],
                         progress_callback=lambda done, total, phase=phase, filename=filename: emit(progress, phase, done, total, filename),
                         cancel=cancel)
        check_cancel(cancel)
        emit(progress, '3/5 检查包身份与官方 SHA256', detail=filename)
        check_wheel(destination, item)
        wheels.append(destination)
    stage = python.parent / '_launcher_packages' / ('torch_' + transaction)
    command = [str(python), '-s', '-u', '-m', 'pip', 'install', '--no-index', '--no-deps', '--no-compile',
               '--no-warn-script-location', '--target', str(stage), *map(str, wheels)]
    code, output = run_visible(command, root, '4/5 安装到独立修复目录', progress, cancel, log)
    if code:
        raise LocalInstallError('Torch 未安装完成，原依赖未卸载：\n' + output[-1600:])
    check_cancel(cancel)
    site.mkdir(parents=True, exist_ok=True)
    activate = site / 'zz_drowm_repair.pth'
    previous = activate.read_bytes() if activate.exists() else None
    atomic_json(record / 'wheels.json', TORCH_WHEELS)
    record.joinpath('previous-pth.txt').write_bytes(previous or b'')
    line = '\nimport os,sys; sys.path.insert(0, os.path.join(os.path.dirname(sys.executable), "_launcher_packages", "torch_' + transaction + '"))\n'
    temporary = activate.with_name(activate.name + '.tmp')
    try:
        temporary.write_bytes((previous or b'') + line.encode('utf-8'))
        os.replace(temporary, activate)
        emit(progress, '5/5 复查实际导入和 GPU 计算', detail='复查失败会撤回本次启用')
        after = diagnose_environment(root)
        atomic_json(record / 'after.json', after)
        check_cancel(cancel)
        environment = after.get('environment', {})
        gpu_imports = [name for name in environment.get('import_errors', {}) if name.startswith(('torchvision', 'torchaudio'))]
        if environment.get('torch_version') != TORCH_VERSION or str(environment.get('torch_cuda')) != TORCH_CUDA_VERSION or gpu_imports or not environment.get('kernel_ok'):
            raise LocalInstallError('Torch 或 GPU 复查未通过，本次启用已撤回：' + after['message'] + '\n报告：' + str(record / 'after.json'))
        return {'message': f'课程 Torch ({TORCH_VERSION}) 已补装，GPU 计算通过；' + after['message'], 'report': after, 'ok': after['code'] == 'ok'}
    except Exception:
        if previous is None:
            activate.unlink(missing_ok=True)
        else:
            temporary.write_bytes(previous)
            os.replace(temporary, activate)
        raise
