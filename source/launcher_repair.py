"""Repair layer for the user's archived launcher. No original source required.

Only stdlib modules already shipped with the existing executable are used.
The original compiled UI is retained; this file is the editable repair source.
"""
import ctypes
import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from launcher_build import APP_VERSION as PATCH_VERSION
COURSE_CORE = None  # Builder embeds the verified manifest here for frozen mode.
RANGE_BYTES = 2 * 1024 * 1024


class DownloadError(RuntimeError):
    pass


class PermanentDownloadError(DownloadError):
    pass


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def digest_file(path):
    result = hashlib.sha256()
    with open(path, "rb") as stream:
        for piece in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            result.update(piece)
    return result.hexdigest()


def safe_repo_path(path):
    path = str(path).replace("\\", "/")
    parts = PurePosixPath(path)
    if (not path or parts.is_absolute() or ".." in parts.parts or ":" in path
            or any(p.endswith((".", " ")) for p in parts.parts)):
        raise PermanentDownloadError("仓库文件路径不合法")
    return path


def file_urls(repo_id, revision, remote_path):
    remote_path = safe_repo_path(remote_path)
    repo = urllib.parse.quote(repo_id.strip("/"), safe="/")
    revision = urllib.parse.quote(revision, safe="")
    remote = urllib.parse.quote(remote_path, safe="/")
    return [f"https://{host}/models/{repo}/resolve/{revision}/{remote}"
            for host in ("www.modelscope.cn", "modelscope.cn")]


class ResumableDownloader:
    """Bounded HTTP Range requests, persistent partials, strict final validation."""
    def __init__(self, log=None, opener=None, retries=10, block_bytes=RANGE_BYTES,
                 timeout=60, sleeper=time.sleep, reserve_bytes=16 * 1024 * 1024):
        self.log = log or (lambda message: None)
        self.opener = opener or urllib.request.build_opener()
        self.retries = retries
        self.block_bytes = block_bytes
        self.timeout = timeout
        self.sleep = sleeper
        self.reserve_bytes = reserve_bytes

    def open(self, url, headers):
        # SafeRedirectHandler prevents forwarding private-repo tokens to CDNs.
        return self.opener.open(urllib.request.Request(url, headers=headers), timeout=self.timeout)

    def fetch(self, urls, destination, *, size, sha256="", headers=None, identity="", progress_callback=None, cancel=None):
        from launcher_local import check_cancel, sha_file
        check_cancel(cancel)
        if not urls:
            raise PermanentDownloadError("没有可用下载地址")
        if not isinstance(size, int) or size < 0:
            raise PermanentDownloadError("缺少文件长度，不能安全验证下载结果")
        sha256 = sha256.lower()
        if sha256 and not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise PermanentDownloadError("SHA256 数据不合法")
        path = Path(destination)
        path.parent.mkdir(parents=True, exist_ok=True)
        part = Path(str(path) + ".part")
        state_path = Path(str(path) + ".part.json")
        verified_path = Path(str(path) + ".verified.json")
        expected = {"identity": identity or urls[0].split("?", 1)[0], "size": size, "sha256": sha256}
        if path.is_file() and path.stat().st_size == size:
            if sha256:
                self.log(f"校验已有文件：{path.name}\n")
            if not sha256 or sha_file(path, cancel) == sha256:
                self.log(f"完整性校验通过，跳过下载：{path.name}\n")
                return str(path)
        if path.exists():
            # Preserve unverified existing user data; do not silently overwrite it.
            backup = Path(str(path) + f".unverified-{time.time_ns()}")
            os.replace(path, backup)
            self.log(f"已有文件不完整或校验失败，已保留为：{backup.name}\n")
        if part.exists():
            try:
                saved = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                saved = None
            # A legacy partial is usable when a trusted final hash exists.
            if (saved is not None and saved != expected) or (saved is None and not sha256) or part.stat().st_size > size:
                os.replace(part, Path(str(part) + f".previous-{time.time_ns()}"))
        atomic_json(state_path, expected)
        offset = part.stat().st_size if part.exists() else 0
        remaining = size - offset
        if shutil.disk_usage(path.parent).free < remaining + self.reserve_bytes:
            raise PermanentDownloadError(f"磁盘空间不足，还需约 {remaining / 1024**3:.2f} GB")
        if offset:
            self.log(f"继续下载：{path.name}，从 {offset / 1024**2:.1f} MB 接着传\n")
        else:
            self.log(f"开始下载：{path.name}（{size / 1024**3:.2f} GB）\n")
        request_headers = {"User-Agent": "KritaLauncher/" + PATCH_VERSION,
                           "Accept-Encoding": "identity", **(headers or {})}
        consecutive_errors = 0
        source_index = 0
        last_progress = -1
        permanent_sources = set()
        with open(part, "ab") as stream:
            while offset < size:
                check_cancel(cancel)
                start = offset
                end = min(size - 1, start + self.block_bytes - 1)
                url = urls[source_index % len(urls)]
                try:
                    with self.open(url, {**request_headers, "Range": f"bytes={start}-{end}"}) as response:
                        status = response.status
                        if response.headers.get("Content-Encoding", "identity").lower() not in ("", "identity"):
                            raise PermanentDownloadError("服务器返回压缩后的字节流，不能安全续传")
                        if status == 206:
                            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                            if not match:
                                raise PermanentDownloadError("服务器缺少有效的 Content-Range")
                            response_start, response_end, response_total = map(int, match.groups())
                            if response_start != start or response_end < start or response_end > end or response_total != size:
                                raise PermanentDownloadError("服务器返回的续传位置或总长度不一致，已保护断点文件")
                            response_size = response_end - start + 1
                        elif status == 200 and start == 0:
                            # Range-less servers can still complete an uninterrupted transfer.
                            response_size = size
                        elif status == 200:
                            raise PermanentDownloadError("该地址不支持断点续传；进度已保留，请切换可续传的下载源或使用离线包")
                        else:
                            raise DownloadError(f"HTTP {status}")
                        length = response.headers.get("Content-Length")
                        if length is not None and int(length) != response_size:
                            raise PermanentDownloadError("响应长度与文件清单不一致")
                        if size > 1024 * 1024 and "text/html" in response.headers.get("Content-Type", "").lower():
                            raise PermanentDownloadError("下载地址返回网页，文件未被当作模型保存")
                        received = 0
                        while received < response_size:
                            check_cancel(cancel)
                            piece = response.read(min(64 * 1024, response_size - received))
                            if not piece:
                                raise DownloadError("连接提前关闭")
                            stream.write(piece)
                            offset += len(piece)
                            received += len(piece)
                            if progress_callback:
                                progress_callback(offset, size)
                            progress = int(offset * 100 / size)
                            if progress // 5 > last_progress // 5:
                                self.log(f"[{path.name}] {progress}%（{offset / 1024**2:.1f} / {size / 1024**2:.1f} MB）\n")
                                last_progress = progress
                        stream.flush()
                    consecutive_errors = 0
                except PermanentDownloadError as error:
                    stream.flush()
                    permanent_sources.add(source_index % len(urls))
                    if len(permanent_sources) >= len(urls):
                        raise
                    source_index += 1
                    self.log(f"当前下载源无法使用：{error}；保留进度并切换地址\n")
                except urllib.error.HTTPError as error:
                    stream.flush()
                    code = error.code
                    retry_after = error.headers.get("Retry-After", "")
                    error.close()
                    if code in (401, 403, 404, 410):
                        permanent_sources.add(source_index % len(urls))
                        if len(permanent_sources) >= len(urls):
                            raise PermanentDownloadError(f"下载地址 HTTP {code}；请检查仓库权限、版本和文件是否存在") from None
                    consecutive_errors += 1
                    source_index += 1
                    if consecutive_errors > self.retries:
                        raise DownloadError(f"网络重试已用完，已保存 {offset} 字节；重新点击安装即可继续") from None
                    wait = min(30, 0.5 * 2**min(consecutive_errors - 1, 6))
                    if retry_after.isdigit():
                        wait = max(wait, min(60, int(retry_after)))
                    self.log(f"下载暂时中断（HTTP {code}），保留进度，{wait:g} 秒后重试\n")
                    self.sleep(wait)
                except (OSError, EOFError, http.client.HTTPException, DownloadError) as error:
                    stream.flush()
                    consecutive_errors = 1 if offset > start else consecutive_errors + 1
                    if consecutive_errors > self.retries:
                        raise DownloadError(f"网络重试已用完，已保存 {offset} 字节；重新点击安装即可继续") from error
                    source_index += 1
                    wait = min(15, 0.5 * 2**min(consecutive_errors - 1, 5))
                    self.log(f"连接中断，保留到 {offset / 1024**2:.1f} MB；{wait:g} 秒后从断点重试\n")
                    self.sleep(wait)
        if part.stat().st_size != size:
            raise DownloadError("文件长度不匹配，断点已保留")
        if sha256:
            self.log(f"正在验证 SHA256：{path.name}\n")
            if sha_file(part, cancel) != sha256:
                bad = Path(str(part) + f".bad-hash-{time.time_ns()}")
                os.replace(part, bad)
                raise PermanentDownloadError(f"文件校验失败，未标记为完成；已保留异常文件：{bad.name}")
        check_cancel(cancel)
        os.replace(part, path)
        state_path.unlink(missing_ok=True)
        atomic_json(verified_path, {**expected, "mtime_ns": path.stat().st_mtime_ns})
        self.log(f"下载完成，{'SHA256 和长度' if sha256 else '长度'}校验通过：{path.name}\n")
        return str(path)


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        redirected = super().redirect_request(request, fp, code, message, headers, new_url)
        if redirected is not None and urllib.parse.urlsplit(request.full_url).netloc != urllib.parse.urlsplit(new_url).netloc:
            for key in ("Authorization", "Cookie", "X-Modelscope-Token"):
                redirected.remove_header(key)
        return redirected


def make_opener(ignore_system_proxy=False):
    handlers = [SafeRedirectHandler()]
    if ignore_system_proxy:
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def ui_log(app, message):
    try:
        app.after(0, app.log_to_console, message)
    except (RuntimeError, AttributeError):
        pass


def list_repo_files(app, repo_id, revision, token=""):
    query = urllib.parse.urlencode({"Revision": revision, "Recursive": "true"})
    url = f"https://www.modelscope.cn/api/v1/models/{urllib.parse.quote(repo_id, safe='/')}/repo/files?{query}"
    opener = make_opener(app.settings.get("download_ignore_system_proxy", False))
    last_error = None
    for attempt in range(6):
        try:
            request = urllib.request.Request(url, headers=app._get_modelscope_headers(token))
            with opener.open(request, timeout=30) as response:
                payload = json.load(response)
            if str(payload.get("Code", 200)) != "200":
                raise PermanentDownloadError("仓库清单读取失败：" + str(payload.get("Message", "未知错误")))
            files = payload.get("Data", {}).get("Files")
            if not isinstance(files, list):
                raise PermanentDownloadError("仓库清单结构不正确")
            metadata = {}
            for item in files:
                if item.get("Type") != "blob":
                    continue
                path = safe_repo_path(item.get("Path", ""))
                if not isinstance(item.get("Size"), int) or item["Size"] < 0:
                    raise PermanentDownloadError(f"仓库缺少文件长度：{path}")
                if item.get("IsLFS") and not re.fullmatch(r"[0-9a-fA-F]{64}", item.get("Sha256", "")):
                    raise PermanentDownloadError(f"仓库缺少大文件 SHA256：{path}")
                metadata[path] = item
            cache = getattr(app, "_repair_repo_metadata", {})
            cache[(repo_id, revision)] = metadata
            app._repair_repo_metadata = cache
            return list(metadata)
        except urllib.error.HTTPError as error:
            code = error.code
            error.close()
            if code in (401, 403, 404):
                raise PermanentDownloadError(f"仓库 HTTP {code}，请检查权限和仓库地址") from None
            last_error = f"HTTP {code}"
        except (OSError, ValueError) as error:
            last_error = error
        if attempt < 5:
            ui_log(app, "读取清单暂时失败，正在重试……\n")
            time.sleep(min(8, 0.5 * 2**attempt))
    raise DownloadError("无法读取文件清单，未删除任何下载进度：" + str(last_error))


def download_modelscope_file(app, repo_id, revision, remote_path, local_path, token="", minimum_size_bytes=0):
    remote_path = safe_repo_path(remote_path)
    cache = getattr(app, "_repair_repo_metadata", {})
    if (repo_id, revision) not in cache:
        list_repo_files(app, repo_id, revision, token)
        cache = app._repair_repo_metadata
    metadata = cache[(repo_id, revision)].get(remote_path)
    if metadata is None:
        raise PermanentDownloadError(f"文件不在仓库清单内：{remote_path}")
    if metadata["Size"] < minimum_size_bytes:
        raise PermanentDownloadError(f"仓库中文件长度异常：{remote_path}")
    opener = make_opener(app.settings.get("download_ignore_system_proxy", False))
    downloader = ResumableDownloader(log=lambda message: ui_log(app, message), opener=opener)
    return downloader.fetch(file_urls(repo_id, revision, remote_path), local_path,
                            size=metadata["Size"], sha256=metadata.get("Sha256", ""),
                            headers=app._get_modelscope_headers(token),
                            identity=f"{repo_id}@{revision}/{remote_path}")


DIAGNOSTIC_CODE = r'''
import importlib
import importlib.util
import importlib.metadata
import json
import os
import pathlib
import platform
import re
import sys

out_file = os.environ.get('KRITA_DIAG_OUT')
info = {'python': sys.version.split()[0], 'packages': {}, 'import_errors': {}, 'kernel_ok': False,
        'executable': sys.executable, 'sys_path': sys.path, 'module_specs': {}, 'package_files': {}, 'path_configs': {},
        'platform': sys.platform, 'machine': platform.machine(), 'stage': 'init', 'complete': False}

def save_progress(stage=None):
    if stage is not None:
        info['stage'] = stage
    if out_file:
        try:
            tmp = out_file + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(info, f, ensure_ascii=True)
            os.replace(tmp, out_file)
        except Exception:
            pass

runtime = pathlib.Path(sys.executable).parent
for name in ('torch', 'torchvision', 'torchaudio'):
    path = runtime / 'Lib' / 'site-packages' / name / '__init__.py'
    info['package_files'][name] = {'path': str(path), 'exists': path.is_file()}
    try:
        spec = importlib.util.find_spec(name)
        info['module_specs'][name] = spec.origin if spec else None
    except Exception:
        info['module_specs'][name] = None
for config in runtime.glob('python*._pth'):
    try:
        info['path_configs'][config.name] = config.read_text(encoding='utf-8-sig', errors='replace')
    except OSError:
        pass
for name in ('torch', 'torchvision', 'torchaudio', 'numpy', 'comfy-aimdo', 'comfy-kitchen', 'transformers'):
    try:
        info['packages'][name] = importlib.metadata.version(name)
    except Exception:
        info['packages'][name] = None
save_progress('torch_import')
try:
    import torch
    info['torch_version'] = str(torch.__version__)
    info['torch_cuda'] = torch.version.cuda
    save_progress('cuda_check')
    info['cuda_available'] = torch.cuda.is_available()
    if info['cuda_available']:
        info['gpu'] = torch.cuda.get_device_name(0)
        info['capability'] = list(torch.cuda.get_device_capability(0))
        info['compiled_arches'] = torch.cuda.get_arch_list()
        save_progress('cuda_kernel')
        value = torch.ones((32, 32), device='cuda')
        value = value @ value
        torch.cuda.synchronize()
        info['kernel_ok'] = float(value[0, 0].item()) == 32.0
    else:
        try:
            torch.cuda.init()
        except Exception as error:
            info['cuda_error'] = str(error)
except Exception as error:
    field = 'cuda_error' if info.get('torch_version') else 'torch_error'
    info[field] = type(error).__name__ + ': ' + str(error)
    if field == 'torch_error':
        info['torch_error_type'] = type(error).__name__
        info['torch_missing_module'] = getattr(error, 'name', None)
        info['torch_winerror'] = getattr(error, 'winerror', None)
save_progress('module_imports')
required = {'torchvision', 'torchaudio', 'aiohttp', 'safetensors', 'yaml', 'transformers', 'numpy', 'PIL'}
try:
    for file in (pathlib.Path.cwd() / 'ComfyUI' / 'comfy').rglob('*.py'):
        try:
            text = file.read_text(encoding='utf-8', errors='replace')
        except OSError:
            continue
        if 'comfy_aimdo.host_buffer' in text or re.search(r'from\s+comfy_aimdo\s+import[^\n]*\bhost_buffer\b', text):
            required.add('comfy_aimdo.host_buffer')
        if re.search(r'^\s*(?:from|import)\s+comfy_kitchen\b', text, re.M):
            required.add('comfy_kitchen')
except OSError:
    pass
info['required_modules'] = sorted(required)
for name in sorted(required):
    try:
        importlib.import_module(name)
    except Exception as error:
        info['import_errors'][name] = type(error).__name__ + ': ' + str(error)
save_progress('requirements')
print('\n__KRITA_DIAGNOSTIC__=' + json.dumps(info, ensure_ascii=True), flush=True)
'''


EXIT_CODE_HINTS = {
    0xC0000135: "缺少系统 DLL（常见原因：未安装微软 VC++ 2015-2022 运行库或杀毒软件误删了 DLL）",
    0xC000007B: "32/64 位 DLL 架构冲突",
    0xC000001D: "CPU 不支持所需指令集（如 AVX2）或二进制不兼容",
    0xC0000005: "原生模块内存访问冲突（常见原因：显卡驱动异常、CUDA 冲突或扩展 DLL 损坏）",
    0xC0000409: "底层 C/C++ 运行时异常中止（如栈缓冲异常或 OpenMP/CUDA 终止）",
    0xC00000FD: "进程栈溢出",
}

STAGE_NAMES = {
    "init": "初始化 Python 信息",
    "torch_import": "导入 Torch",
    "cuda_check": "检测 CUDA 设备",
    "cuda_kernel": "执行 GPU 矩阵运算测试",
    "module_imports": "导入核心依赖模块",
    "requirements": "核对已安装包与依赖清单",
}


def describe_exit_code(code):
    if code is None or code == 0:
        return ""
    unsigned = code & 0xFFFFFFFF
    hint = EXIT_CODE_HINTS.get(unsigned)
    hex_code = f"0x{unsigned:08X}" if code < 0 or unsigned >= 0x80000000 else str(code)
    return f"退出码 {hex_code}（{hint}）" if hint else f"退出码 {hex_code}"


def clean_environment():
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("_PYI_") or key in (
            "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "_MEIPASS2",
            "PYTHONSTARTUP", "PYTHONINSPECT", "OPENSSL_MODULES",
            "TCL_LIBRARY", "TK_LIBRARY", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE",
        ):
            env.pop(key, None)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass and "PATH" in env:
        norm_mei = os.path.normcase(os.path.normpath(meipass))
        parts = [p for p in env["PATH"].split(os.pathsep)
                 if p and os.path.normcase(os.path.normpath(p)) != norm_mei]
        env["PATH"] = os.pathsep.join(parts)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def parse_cuda_tag(version_text):
    if not version_text:
        return None, 0
    match = re.search(r"\+cu(\d{2,3})\b", str(version_text))
    if not match:
        return None, 0
    digits = match.group(1)
    major, minor = int(digits[:-1]), int(digits[-1])
    return f"{major}.{minor}", major * 1000 + minor * 10


def inspect_installed_torch(root):
    """Fast disk-only inspection of installed Torch files and CUDA tag (no subprocess)."""
    from launcher_local import active_repair_dirs
    root = Path(root)
    search_bases = [*active_repair_dirs(root), root / "python_embeded" / "Lib" / "site-packages"]
    present = False
    version = None
    for base in search_bases:
        if (base / "torch" / "__init__.py").is_file():
            present = True
            for meta in sorted(base.glob("torch-*.dist-info/METADATA")):
                try:
                    text = meta.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if re.search(r"^Name:\s*torch\s*$", text, re.M):
                    ver = re.search(r"^Version:\s*(.+?)\s*$", text, re.M)
                    if ver:
                        version = ver.group(1).strip()
                        break
            if version:
                break
    cuda_str, cuda_api = parse_cuda_tag(version)
    return {"present": present, "version": version, "cuda": cuda_str, "cuda_api": cuda_api}


def driver_information():
    result = {}
    if os.name != "nt":
        return result
    try:
        driver = ctypes.WinDLL("nvcuda.dll")
        value = ctypes.c_int()
        if driver.cuDriverGetVersion(ctypes.byref(value)) == 0:
            result["cuda_api"] = value.value
            result["cuda_max"] = f"{value.value // 1000}.{value.value % 1000 // 10}"
    except (OSError, AttributeError):
        pass
    smi = shutil.which("nvidia-smi")
    if not smi:
        candidate = Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "nvidia-smi.exe"
        smi = str(candidate) if candidate.is_file() else None
    if smi:
        try:
            process = subprocess.run([smi, "--query-gpu=name,driver_version,memory.total", "--format=csv,noheader,nounits"],
                                     capture_output=True, stdin=subprocess.DEVNULL, encoding="utf-8", errors="replace", timeout=10,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if process.returncode == 0:
                result["gpus"] = process.stdout.strip().splitlines()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return result


def classify_environment(info, driver):
    if info.get("runtime_error") or info.get("incomplete_stage"):
        stage = STAGE_NAMES.get(info.get("incomplete_stage"), info.get("incomplete_stage"))
        exit_hint = describe_exit_code(info.get("exit_code"))
        extra = "；".join(part for part in (f"中止阶段：{stage}" if stage else "", exit_hint) if part)
        return "python_error", "内置 Python 未能完成检测" + (f"（{extra}）" if extra else "") + "；请查看控制台与报告中的原始错误。"
    if info.get("torch_error"):
        if info.get("torch_missing_module") == "torch" or re.search(r"No module named ['\"]torch['\"]", info["torch_error"]):
            if info.get("package_files", {}).get("torch", {}).get("exists"):
                return "python_path_error", "Torch 文件存在，但内置 Python 没有找到它。请点击“检测并修复环境（含 Torch）”检查 Python 路径配置。"
            return "torch_missing", "内置 Python 缺少 Torch，尚未进入显卡驱动检测。请点击“检测并修复环境（含 Torch）”，从国内源补装或从配套核心包恢复；模型无需重下载。"
        if info.get("torch_winerror") or re.search(r"DLL load failed|WinError|c10\.dll|torch_cpu\.dll|fbgemm\.dll", info["torch_error"], re.I):
            return "torch_binary_error", "Torch 的 DLL 加载失败。请查看报告中的原始 DLL 错误，区分运行库、缺文件和系统兼容；本次不会通过普通依赖源重装 CUDA。"
        return "torch_import_error", "Torch 导入失败；可能是缺文件、VC++ 运行库或包冲突，不能直接判定为驱动问题。"
    cuda = info.get("torch_cuda")
    if not cuda:
        return "cpu_torch", "当前是 CPU 版 Torch；NVIDIA 本地模式需要匹配的 GPU 环境包。"
    if not info.get("kernel_ok"):
        message = (info.get("cuda_error", "") + info.get("torch_error", "")).lower()
        if "no kernel image" in message or "not compatible" in message:
            return "gpu_architecture", "Torch 中的 GPU 架构与本机显卡不匹配，需要对应显卡的课程环境包或使用 CPU 兼容模式。"
        parts = str(cuda).split(".", 1)
        minor_match = re.match(r"\d+", parts[1]) if len(parts) > 1 else None
        cuda_req_api = int(parts[0]) * 1000 + (int(minor_match.group()) * 10 if minor_match else 0)
        api = driver.get("cuda_api", 0)
        if "too old" in message or (api and api < cuda_req_api):
            extra = ""
            if info.get("torch_version") == "2.10.0+cu130" and api >= 12080:
                extra = "您也可以直接在“环境维护 → 检测并修复环境（含 Torch）”一键切换为新版 CUDA 12.8 课程 Torch。"
            return "driver_too_old", f"本机驱动支持到 CUDA {driver.get('cuda_max', '未知')}，当前包是 CUDA {cuda}。请更新 NVIDIA 驱动，或在启动时选择 CPU 兼容模式。{extra}"
        return "cuda_unavailable", "GPU 实际计算测试未通过；请根据报告区分驱动、显卡架构和环境问题，或在启动时选择 CPU 兼容模式。"
    if info.get("requirements_scan_error"):
        return "dependency_error", "依赖版本清单读取失败，请查看报告或从同版下载包恢复 Python 环境。"
    if info.get("import_errors") or info.get("requirements_issues"):
        return "dependency_error", "GPU 计算通过，但存在核心依赖错误；请在“检测 / 修复依赖”中修复普通依赖或从下载包恢复环境。"
    if info.get("pip_check_returncode", 0) != 0:
        return "dependency_conflict", "GPU 计算通过，但 pip 检测到依赖冲突；请查看报告，恢复已测试的课程依赖版本。"
    return "ok", "GPU 计算和核心依赖检测通过。"


def diagnose_environment(root, full=True, timeout=180):
    root = Path(root)
    python = root / "python_embeded" / "python.exe"
    report = {"launcher_version": PATCH_VERSION, "comfy_root": str(root),
              "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"), "driver": driver_information()}
    if not python.is_file() or not (root / "ComfyUI" / "main.py").is_file():
        report.update(code="environment_missing", message="ComfyUI 环境不完整，请先安装或重新指定便携版目录。")
        return report
    env = clean_environment()
    temp_dir = tempfile.mkdtemp(prefix="krita_diag_")
    diag_file = Path(temp_dir) / "result.json"
    env["KRITA_DIAG_OUT"] = str(diag_file)
    options = dict(cwd=str(root), env=env, capture_output=True, stdin=subprocess.DEVNULL,
                   encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        from launcher_dependencies import REQUIREMENT_DIAGNOSTIC
        marker = "print('\\n__KRITA_DIAGNOSTIC__='"
        code = DIAGNOSTIC_CODE.replace(
            marker,
            REQUIREMENT_DIAGNOSTIC + "\ninfo['complete'] = True\nsave_progress('done')\n" + marker,
        )
        process = subprocess.run([str(python), "-s", "-B", "-c", code], timeout=timeout, **options)
        report["python_exit_code"] = process.returncode
        report["stderr"] = process.stderr[-12000:]
        file_info = None
        if diag_file.is_file():
            try:
                file_info = json.loads(diag_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                file_info = None
        lines = [line.split("=", 1)[1] for line in process.stdout.splitlines() if line.startswith("__KRITA_DIAGNOSTIC__=")]
        stdout_info = None
        if lines:
            try:
                stdout_info = json.loads(lines[-1])
            except ValueError:
                stdout_info = None
        completed = bool(stdout_info or (file_info and file_info.get("complete")))
        if completed:
            info = file_info if (file_info and file_info.get("complete")) else stdout_info
        else:
            info = dict(file_info) if isinstance(file_info, dict) else {}
            if info.get("stage"):
                info["incomplete_stage"] = info["stage"]
            info["exit_code"] = process.returncode
            raw_error = (process.stderr or "").strip()[-12000:] or (process.stdout or "").strip()[-12000:]
            info["runtime_error"] = raw_error or (describe_exit_code(process.returncode) or "内置 Python 异常退出且无输出")
        if full and completed:
            check = subprocess.run([str(python), "-s", "-m", "pip", "check"], timeout=60, **options)
            info["pip_check_returncode"] = check.returncode
            info["pip_check_output"] = (check.stdout + check.stderr)[-16000:]
        report["environment"] = info
        report["code"], report["message"] = classify_environment(info, report["driver"])
    except subprocess.TimeoutExpired as error:
        partial = None
        if diag_file.is_file():
            try:
                partial = json.loads(diag_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                partial = None
        stage = STAGE_NAMES.get(partial.get("stage"), "") if isinstance(partial, dict) else ""
        if isinstance(partial, dict):
            report["environment"] = partial
        if getattr(error, "stderr", None):
            report["stderr"] = str(error.stderr)[-4000:]
        stage_text = f"（卡在：{stage}）" if stage else ""
        report.update(
            code="diagnostic_timeout",
            message=f"环境检测超过 {timeout} 秒仍未完成{stage_text}，可能是首次加载 Torch、杀毒软件扫描或显卡初始化较慢。建议将 ComfyUI 目录加入杀毒白名单后重试，或直接点一键启动。",
        )
    except (OSError, ValueError) as error:
        report.update(code="diagnostic_error", message="环境检测未完成：" + str(error))
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
    return report


def present_report(app, report):
    directory = Path(app.base_dir) / "_launcher_diagnostics"
    path = directory / ("environment-" + time.strftime("%Y%m%d-%H%M%S") + ".json")
    atomic_json(path, report)
    ui_log(app, "\n--- 环境检测 ---\n" + report["message"] + "\n报告：" + str(path) + "\n")
    environment = report.get("environment", {})
    if environment:
        ui_log(app, f"Python {environment.get('python', '?')} / Torch {environment.get('torch_version', '?')} / CUDA {environment.get('torch_cuda', '?')}\n")
        for name, error in environment.get("import_errors", {}).items():
            ui_log(app, f"{name}: {error}\n")
        if environment.get("cuda_error") or environment.get("torch_error"):
            ui_log(app, str(environment.get("cuda_error") or environment.get("torch_error")) + "\n")
        if environment.get("runtime_error"):
            exit_hint = describe_exit_code(report.get("python_exit_code"))
            if exit_hint:
                ui_log(app, f"进程状态：{exit_hint}\n")
            ui_log(app, "原始错误输出：\n" + str(environment["runtime_error"])[-1500:] + "\n")
    if report.get("stderr") and report.get("code") in ("python_error", "diagnostic_timeout", "diagnostic_error"):
        stderr_tail = str(report["stderr"]).strip()[-1500:]
        if stderr_tail and stderr_tail not in str(environment.get("runtime_error", "")):
            ui_log(app, "标准错误（stderr）：\n" + stderr_tail + "\n")
    return str(path)


def inspect_environment_button(app):
    root = app._resolve_comfy_root()
    if not root:
        app.set_status("请先安装或指定 ComfyUI 路径")
        return
    if app.comfy_process:
        app.set_status("请先停止本地服务，再进行完整环境检测")
        return
    if getattr(app, "_repair_diagnostic_busy", False):
        return
    app._repair_diagnostic_busy = True
    app.show_console()
    app.btn_repair_comfy_deps.configure(state="disabled")
    app.set_status("正在检测 GPU 和依赖，请稍候……")

    def worker():
        try:
            report = diagnose_environment(root)
            present_report(app, report)
            app.after(0, app.set_status, report["message"])
        except Exception as error:
            ui_log(app, "检测失败：" + str(error) + "\n")
            app.after(0, app.set_status, "环境检测失败，请查看控制台")
        finally:
            app._repair_diagnostic_busy = False
            app.after(0, lambda: app.btn_repair_comfy_deps.configure(state="normal"))
    threading.Thread(target=worker, daemon=True).start()


def ask_on_ui(app, callback, default=None):
    done = threading.Event()
    box = {"value": default}
    def invoke():
        try:
            box["value"] = callback()
        except Exception:
            box["value"] = default
        finally:
            done.set()
    app.after(0, invoke)
    done.wait()
    return box["value"]


def start_checked_process(app):
    """Fast non-blocking startup: skip heavy 90s diagnostics and support CPU fallback."""
    def reset():
        app.start_btn.configure(state="normal", text="一键启动")
        app.stop_btn.configure(state="disabled")
    try:
        if getattr(app, "_launcher_task_cancel", None) is not None or getattr(app, "_launcher_install_busy", False):
            raise RuntimeError("正在安装文件或修复依赖，请等待操作结束后再启动 ComfyUI")
        root = app._resolve_comfy_root()
        if not root:
            raise RuntimeError("请先安装或指定 ComfyUI 便携版目录")
        root_path = Path(root)
        python_exe = root_path / "python_embeded" / "python.exe"
        main_py = root_path / "ComfyUI" / "main.py"
        if not python_exe.is_file() or not main_py.is_file():
            raise RuntimeError("ComfyUI 环境不完整（缺少内置 Python 或 ComfyUI/main.py），请先安装或重新指定便携版目录")
        app.comfy_dir = root
        torch_info = inspect_installed_torch(root_path)
        msgbox = getattr(app, "_launcher_msgbox", None)
        if not torch_info["present"]:
            ui_log(app, "启动前快速检查：内置 Python 缺少 Torch。无需重新下载模型，请打开“环境维护 → 2. 检测 / 修复环境（含 Torch）”补装。\n")
            if msgbox is not None:
                open_fix = ask_on_ui(
                    app,
                    lambda: msgbox.askyesno(
                        "缺少 Torch 环境",
                        "检测到当前 ComfyUI 的内置 Python 缺少 Torch。\n\n模型和工作流无需重新下载，是否立即打开“检测与修复依赖”进行国内源补装？",
                        parent=app,
                    ),
                    default=False,
                )
                if open_fix:
                    app.after(0, app.repair_comfy_dependencies)
            raise RuntimeError("内置 Python 缺少 Torch，请点击“环境维护 → 2. 检测 / 修复环境（含 Torch）”补装")

        use_cpu = False
        driver = driver_information()
        req_api = torch_info.get("cuda_api", 0)
        driver_api = driver.get("cuda_api", 0)
        if req_api and driver_api < req_api:
            req_cuda = torch_info.get("cuda") or "GPU"
            ver = torch_info.get("version") or "GPU Torch"
            if driver_api:
                reason = f"本机 NVIDIA 驱动最高支持 CUDA {driver.get('cuda_max', '未知')}，当前环境包需要 CUDA {req_cuda}（Torch {ver}）。"
            else:
                reason = f"未检测到可用的 NVIDIA 显卡驱动，当前环境包为 CUDA {req_cuda}（Torch {ver}）。"
            migrate_tip = ""
            if ver == "2.10.0+cu130" and driver_api >= 12080:
                migrate_tip = "\n提示：您的驱动已满足新版 CUDA 12.8 要求，也可在“环境维护 → 2. 检测 / 修复环境（含 Torch）”一键切换为 CUDA 12.8。"
            ui_log(app, f"启动前快速检查：{reason}{migrate_tip}\n")
            if msgbox is not None:
                choice = ask_on_ui(
                    app,
                    lambda: msgbox.askyesnocancel(
                        "显卡驱动或 GPU 不满足当前 CUDA 版本",
                        f"{reason}{migrate_tip}\n\n请选择启动方式：\n"
                        "• 点击【是】：以 CPU 兼容模式（--cpu）直接启动（无 N 卡或暂不更新驱动时可用）\n"
                        "• 点击【否】：仍按默认 GPU 模式直接尝试启动\n"
                        "• 点击【取消】：取消本次启动，先更新显卡驱动或修复环境",
                        parent=app,
                    ),
                    default=True,
                )
                if choice is None:
                    app.after(0, app.set_status, "已取消启动；请更新显卡驱动或在“环境维护”修复环境")
                    app.after(0, reset)
                    return
                use_cpu = bool(choice)
            else:
                use_cpu = True

        app._comfy_cpu_mode = use_cpu
        app._comfy_error_prompted = False
        startup = subprocess.STARTUPINFO() if os.name == "nt" else None
        if startup:
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        # Run the portable interpreter directly; skip the stock .bat pause/generic warning.
        command = [str(python_exe), "-s", "ComfyUI/main.py", "--windows-standalone-build"]
        if use_cpu:
            command.insert(3, "--cpu")
            ui_log(app, "正在以 CPU 兼容模式（--cpu）直接启动 ComfyUI……\n")
        else:
            ver_label = f"（Torch {torch_info['version']}）" if torch_info.get("version") else ""
            ui_log(app, f"启动前快速检查通过{ver_label}，正在直接启动 ComfyUI……\n")
        app.comfy_process = subprocess.Popen(command, cwd=root, env=clean_environment(),
                                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                             stdin=subprocess.DEVNULL, startupinfo=startup)
        threading.Thread(target=app.read_process_output, args=(app.comfy_process,), daemon=True).start()
        status = "等待 ComfyUI（CPU 模式）就绪，然后自动打开 Krita……" if use_cpu else "等待 ComfyUI 就绪，然后自动打开 Krita……"
        app.after(0, app.set_status, status)
    except Exception as error:
        app.comfy_process = None
        ui_log(app, "启动前检测：" + str(error) + "\n")
        app.after(0, app.set_status, str(error))
        app.after(0, reset)


def refuse_blind_torch_repair(app, python_exe, comfy_root):
    raise RuntimeError("已停止自动卸载 Torch 并轮流试装 CUDA。请先运行环境检测，再使用适配显卡和驱动的课程环境包。")


def verify_core_modules(app, python_exe, comfy_root):
    report = diagnose_environment(comfy_root, full=False)
    errors = report.get("environment", {}).get("import_errors", {})
    if report["code"] in ("environment_missing", "diagnostic_error", "python_error"):
        return False, report["message"]
    return not errors, "\n".join(f"{name}: {error}" for name, error in errors.items()) or "当前 ComfyUI 所需核心模块导入通过"


def verify_gpu_compute(app, python_exe, comfy_root):
    report = diagnose_environment(comfy_root, full=False)
    return bool(report.get("environment", {}).get("kernel_ok")), report["message"]


def checked_extract_zip(archive_path, target):
    """Validate paths and disk capacity before extracting a trusted ZIP."""
    target = Path(target).resolve()
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive_path) as archive:
        entries = archive.infolist()
        for item in entries:
            name = item.filename.replace("\\", "/")
            if name.rstrip("/"):
                safe_repo_path(name.rstrip("/"))
            candidate = (target / name).resolve()
            try:
                candidate.relative_to(target)
            except ValueError:
                raise PermanentDownloadError("安装包包含超出安装目录的路径") from None
        size = sum(item.file_size for item in entries)
        if shutil.disk_usage(target).free < size + 256 * 1024 * 1024:
            raise PermanentDownloadError(f"解压空间不足，需要约 {size / 1024**3:.1f} GB 空闲空间")
        archive.extractall(target)


def resolve_portable(root):
    root = Path(root)
    for candidate in (root, root / "ComfyUI_windows_portable"):
        if (candidate / "python_embeded" / "python.exe").is_file() and (candidate / "ComfyUI" / "main.py").is_file():
            return candidate
    return None


def install_repository(app, target_dir):
    """Extract a core only into an empty staging folder; preserve models on retry."""
    target = Path(target_dir).resolve()
    try:
        from launcher_local import check_core_package, check_runtime_files, restore_python
        if getattr(app, "_launcher_task_cancel", None) is not None:
            raise RuntimeError("本地文件或依赖正在处理中，请等待进度窗口结束后再在线安装")
        app._launcher_install_busy = True
        repo = app.config_data.get("repo_id", "shiwu000001/comfyui-local-env")
        revision = app.config_data.get("revision", "master")
        core_name = app.config_data.get("core_package", "comfyui_core.zip")
        token, _ = app._get_modelscope_token()
        paths = app._list_modelscope_repo_files(repo, revision, token)
        if core_name not in paths:
            raise PermanentDownloadError(f"仓库缺少 {core_name}，请使用已测试的课程核心包")
        root = resolve_portable(target)
        if root is None:
            core = target / "_launcher_downloads" / core_name
            app._download_modelscope_file(repo, revision, core_name, str(core), token=token, minimum_size_bytes=100 * 1024 * 1024)
            check_core_package(core)
            staging = target / ("_launcher_install_" + str(time.time_ns()))
            ui_log(app, "下载已校验，开始解压核心环境……\n")
            checked_extract_zip(core, staging)
            unpacked = resolve_portable(staging)
            if unpacked is None:
                raise PermanentDownloadError("核心包没有完整的 ComfyUI 和内置 Python；暂存文件已保留")
            check_runtime_files(unpacked)
            final = target / "ComfyUI_windows_portable"
            if final.exists():
                raise PermanentDownloadError("目标中已有不完整环境，为保护现有文件，请选一个新安装目录")
            os.replace(unpacked, final)
            if staging.exists() and not any(staging.iterdir()):
                staging.rmdir()
            root = final
        try:
            check_runtime_files(root)
        except RuntimeError:
            core = target / "_launcher_downloads" / core_name
            ui_log(app, "已有目录的 Torch 文件不完整，先恢复配套 Python 环境；模型保持原位置。\n")
            app._download_modelscope_file(repo, revision, core_name, str(core), token=token, minimum_size_bytes=100 * 1024 * 1024)
            restore_python(core, root)
        app.comfy_dir = str(root)
        app.settings["comfy_dir"] = str(root)
        app.settings["last_install_dir"] = str(target)
        app.save_settings()
        models = [p for p in paths if p.startswith("models/") and not Path(p).name.startswith("put_")]
        ui_log(app, f"核心环境已就绪；开始同步 {len(models)} 个模型文件。失败后选择同一安装目录可继续。\n")
        for remote_path in models:
            app._download_modelscope_file(repo, revision, remote_path, str(root / "ComfyUI" / remote_path), token=token)
        ui_log(app, "\n模型完整性校验完成，开始检测 GPU 和依赖……\n")
        report = diagnose_environment(root)
        present_report(app, report)
        app.after(0, app.set_status, ("安装并检测通过：" if report["code"] == "ok" else "资源已安装，环境尚需处理：") + report["message"])
    except Exception as error:
        ui_log(app, "\n安装尚未完成：" + str(error) + "\n已下载的文件和断点均保留。\n")
        app.after(0, app.set_status, "安装尚未完成，请查看控制台；再次安装可续传")
    finally:
        app._launcher_install_busy = False
        app.after(0, lambda: app.btn_download_ms.configure(state="normal", text="1. 一键安装本地版 ComfyUI 环境 (ModelScope)"))


def import_offline_core(app):
    from tkinter import filedialog
    archive_path = filedialog.askopenfilename(title="选择教师提供的 comfyui_core.zip", filetypes=[("课程环境包", "*.zip")])
    if not archive_path:
        return
    destination = filedialog.askdirectory(title="选择新的空目录，导入离线核心环境")
    if not destination:
        return
    destination = Path(destination).resolve()
    if any(destination.iterdir()):
        app.set_status("请选择空目录，避免覆盖已有环境")
        return
    app.show_console()
    app.btn_offline_core.configure(state="disabled")

    def worker():
        try:
            # Published package metadata is embedded at build time for offline validation.
            manifest_path = Path(__file__).with_name("course-core.json")
            if not manifest_path.exists() and hasattr(__import__("sys"), "_MEIPASS"):
                manifest_path = Path(__import__("sys")._MEIPASS) / "course-core.json"
            manifest = COURSE_CORE or json.loads(manifest_path.read_text(encoding="utf-8"))
            if Path(archive_path).stat().st_size != manifest["size"] or digest_file(archive_path) != manifest["sha256"]:
                raise PermanentDownloadError("离线包与本版登记的课程核心包不一致，未解压。请使用配套包或重新生成登记清单。")
            checked_extract_zip(archive_path, destination)
            root = resolve_portable(destination)
            if root is None:
                raise PermanentDownloadError("包中缺少内置 Python 或 ComfyUI 主程序")
            app.comfy_dir = str(root)
            app.settings["comfy_dir"] = str(root)
            app.save_settings()
            report = diagnose_environment(root)
            present_report(app, report)
            ui_log(app, "离线核心包已导入。模型可以从教师的 models 文件夹复制到 ComfyUI/models，或稍后联网补齐。\n")
            app.after(0, app.set_status, "离线核心包已导入；" + report["message"])
        except Exception as error:
            ui_log(app, "离线导入未完成：" + str(error) + "\n")
            app.after(0, app.set_status, "离线导入未完成，请查看控制台")
        finally:
            app.after(0, lambda: app.btn_offline_core.configure(state="normal"))
    threading.Thread(target=worker, daemon=True).start()


def apply_patch(module):
    """Patch in memory before the existing LauncherApp is constructed."""
    app = module.LauncherApp
    original_build = app.build_ui

    def build_ui(self):
        original_build(self)
        from launcher_local import open_manual_download
        self._launcher_msgbox = module.msgbox
        self.btn_repair_comfy_deps.configure(text="2. 检测 / 修复环境（含 Torch）", command=self.repair_comfy_dependencies)
        self.btn_manual_download = module.ctk.CTkButton(self.btn_download_ms.master, text="手动下载",
                                                       command=lambda: open_manual_download(self, module), height=40)
        self.btn_manual_download.pack(fill="x", padx=20, pady=(8, 12))
    app.build_ui = build_ui
    app._list_modelscope_repo_files = list_repo_files
    def normalize_environment_path(self, selected):
        if not selected:
            return None
        selected = Path(selected).absolute()
        for candidate in (selected, selected / "ComfyUI_windows_portable", selected.parent if selected.name.lower() == "comfyui" else selected):
            if (candidate / "ComfyUI/main.py").is_file():
                return str(candidate)
        return None
    app._normalize_comfy_root = normalize_environment_path
    app._download_modelscope_file = download_modelscope_file
    app.build_modelscope_file_urls = lambda self, repo, revision, path: file_urls(repo, revision, path)
    from launcher_dependencies import open_dependency_tools
    app.repair_comfy_dependencies = lambda self: open_dependency_tools(self, module)
    app._repair_torch_cuda_environment = refuse_blind_torch_repair
    app._repair_comfy_dependencies_thread = lambda self, *args: open_dependency_tools(self, module)
    app._verify_comfy_core_dependency = verify_core_modules
    app._verify_torch_cuda = verify_gpu_compute
    def prompt_missing_dep(self):
        if getattr(self, "_comfy_error_prompted", False):
            return
        self._comfy_error_prompted = True
        ui_log(self, "\n[提示] 检测到核心依赖缺失或损坏，请点击左侧“环境维护 → 2. 检测 / 修复环境（含 Torch）”进行检测和自动修复。\n")

    def prompt_gpu_error(self):
        if getattr(self, "_comfy_cpu_mode", False) or getattr(self, "_comfy_error_prompted", False):
            return
        self._comfy_error_prompted = True
        ui_log(self, "\n[提示] 检测到 GPU/CUDA 不可用；请先更新 NVIDIA 驱动（CUDA 12.8 需 570.26+），或在“环境维护 → 2. 检测 / 修复环境（含 Torch）”检测，或下次启动时选择 CPU 兼容模式。\n")

    app._prompt_repair_missing_core_dependency = prompt_missing_dep
    app._prompt_repair_torch_cuda_environment = prompt_gpu_error
    app._download_ms_thread_requests = install_repository
    app._start_process = start_checked_process
    app._patch_krita_plugin = lambda self: None
    def close_preview(self):
        cancel = getattr(self, "_launcher_task_cancel", None)
        if cancel is not None:
            cancel.set()
            self.set_status("正在停止文件处理，请等待进度窗口结束后关闭")
            return
        self._close_cloud_tunnel()
        if self.comfy_process is not None:
            try:
                self._kill_process_tree(self.comfy_process)
            except Exception:
                pass
        self.destroy()
    app.on_closing = close_preview
    # Standalone preview must not replace the user's existing desktop shortcut.
    module.create_or_update_desktop_shortcut = lambda target: None
    module.APP_VERSION = PATCH_VERSION
    from launcher_updates import patch_update_methods
    patch_update_methods(module)
    return app
