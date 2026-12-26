"""GitHub Releases 自动更新：检查、下载、校验、解压与目录替换。仅用标准库。"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

APP_VERSION = "1.2"
GITHUB_REPO = "mouyu173/Arknights-Dusk-Pet"
RELEASE_URL_PREFIX = f"https://github.com/{GITHUB_REPO}/releases/download/"
MANIFEST_URL = f"https://github.com/{GITHUB_REPO}/releases/latest/download/latest.json"
_USER_DATA = ("settings.json", "chat_history.json", "operator_chats.json",
              "memory.json", "pet_error.log")


def version_tuple(value):
    parts = str(value).strip().lower().lstrip("v").split(".")
    if not 1 <= len(parts) <= 4 or any(not p.isdigit() for p in parts):
        raise ValueError("invalid version")
    return tuple(int(p) for p in parts)


def is_newer(remote, current=APP_VERSION):
    a, b = version_tuple(remote), version_tuple(current)
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)) > b + (0,) * (n - len(b))


def _open(url, timeout=20):
    req = urllib.request.Request(url, headers={
        "User-Agent": "DuskPet-Updater/1.0", "Accept": "application/json, */*"})
    return urllib.request.urlopen(req, timeout=timeout)


def validate_manifest(data):
    if not isinstance(data, dict):
        raise ValueError("bad manifest")
    version = str(data.get("version", ""))
    version_tuple(version)
    url = str(data.get("url", ""))
    if not url.startswith(RELEASE_URL_PREFIX):
        raise ValueError("untrusted update url")
    if not url.lower().endswith(".zip"):
        raise ValueError("update asset must be a zip")
    sha = str(data.get("sha256", "")).lower()
    if len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        raise ValueError("bad sha256")
    size = int(data.get("size", 0))
    if size <= 0:
        raise ValueError("bad size")
    return {"version": version, "url": url, "sha256": sha, "size": size,
            "notes": str(data.get("notes", ""))[:2000]}


def check_for_update(manifest_url=None, current=APP_VERSION, timeout=20):
    """返回 {ok, update, current, error}；所有网络/格式异常都不向上抛。"""
    url = manifest_url or MANIFEST_URL
    try:
        with _open(url, timeout=timeout) as resp:
            raw = resp.read(1 << 20)
        m = validate_manifest(json.loads(raw.decode("utf-8")))
        if not is_newer(m["version"], current):
            return {"ok": True, "update": None, "current": current}
        return {"ok": True, "update": m, "current": current}
    except Exception as e:
        return {"ok": False, "error": str(e)[:240], "current": current}


def update_root():
    root = os.path.join(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(),
                        "DuskPetUpdate")
    os.makedirs(root, exist_ok=True)
    return root


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def download_update(manifest, progress=None, dest_dir=None):
    """下载到本地缓存并核对大小、SHA256；可断点复用已校验缓存。"""
    m = validate_manifest(manifest)
    root = dest_dir or os.path.join(update_root(), "downloads")
    os.makedirs(root, exist_ok=True)
    dst = os.path.join(root, f"DuskPet-{m['version']}-win-x64.zip")
    if os.path.isfile(dst) and os.path.getsize(dst) == m["size"] \
            and _sha256_file(dst) == m["sha256"]:
        if progress:
            progress(m["size"], m["size"])
        return dst
    tmp = dst + f".{os.getpid()}.part"
    try:
        done = 0
        with _open(m["url"], timeout=60) as src, open(tmp, "wb") as out:
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                done += len(chunk)
                if done > m["size"]:
                    raise ValueError("download larger than manifest size")
                out.write(chunk)
                if progress:
                    progress(done, m["size"])
        if done != m["size"]:
            raise ValueError("download size mismatch")
        if _sha256_file(tmp) != m["sha256"]:
            raise ValueError("sha256 mismatch")
        os.replace(tmp, dst)
        return dst
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def extract_update(zip_path, version, install_dir):
    """安全解压到安装目录的同级暂存目录，并把原有用户数据复制过去。"""
    install_dir = os.path.abspath(install_dir)
    parent = os.path.dirname(install_dir)
    stage = os.path.join(parent, f"{os.path.basename(install_dir)}.update-{version}")
    if os.path.isdir(stage):
        shutil.rmtree(stage)
    os.makedirs(stage, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            total = sum(i.file_size for i in zf.infolist())
            if total > 2 * 1024 ** 3:
                raise ValueError("update archive too large")
            for info in zf.infolist():
                name = info.filename.replace("\\", "/")
                parts = name.split("/")
                if (name.startswith("/") or ".." in parts or
                        (len(name) > 1 and name[1] == ":")):
                    raise ValueError("unsafe zip path")
                if info.external_attr >> 16 & 0o170000 == 0o120000:
                    raise ValueError("symlinks not allowed")
                zf.extract(info, stage)
        if not os.path.isfile(os.path.join(stage, "DuskPet.exe")):
            raise ValueError("missing DuskPet.exe in update")
        # 保留用户数据：只复制已存在的，不删除、不覆盖为默认值。
        for rel in _USER_DATA:
            src = os.path.join(install_dir, rel)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(stage, rel))
        internal_log = os.path.join("_internal", "pet_error.log")
        src = os.path.join(install_dir, internal_log)
        if os.path.isfile(src):
            os.makedirs(os.path.dirname(os.path.join(stage, internal_log)), exist_ok=True)
            shutil.copy2(src, os.path.join(stage, internal_log))
        return stage
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise


def launch_update_helper(stage_dir, install_dir, parent_pid=None, version=None):
    """等旧进程退出后由独立 PowerShell 替换目录；失败回滚并重启旧版。"""
    install_dir = os.path.abspath(install_dir)
    stage_dir = os.path.abspath(stage_dir)
    parent_pid = int(parent_pid or os.getpid())
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = os.path.join(os.path.dirname(install_dir),
                          f"{os.path.basename(install_dir)}.backup-{version or stamp}")
    if os.path.exists(backup):
        raise RuntimeError("backup path already exists")
    helper_dir = update_root()
    script = os.path.join(helper_dir, "apply_update.ps1")
    # 更新脚本放在安装目录之外，避免自己锁住待替换目录。
    ps = r"""param([int]$ParentPid,[string]$InstallDir,[string]$StageDir,[string]$BackupDir)
$ErrorActionPreference = "Stop"
$log = Join-Path $PSScriptRoot "apply_update.log"
try {
  Wait-Process -Id $ParentPid -Timeout 90 -ErrorAction SilentlyContinue
  Start-Sleep -Milliseconds 700
  if (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue) { throw "old process still running" }
  $parent = Split-Path -Parent $InstallDir
  $instName = Split-Path -Leaf $InstallDir
  $stageName = Split-Path -Leaf $StageDir
  $backupName = Split-Path -Leaf $BackupDir
  Rename-Item -LiteralPath $InstallDir -NewName $backupName
  try {
    Rename-Item -LiteralPath (Join-Path $parent $stageName) -NewName $instName
    try {
      Start-Process -FilePath (Join-Path (Join-Path $parent $instName) "DuskPet.exe")
      exit 0
    } catch {
      $newDir = Join-Path $parent $instName
      if (Test-Path -LiteralPath $newDir) { Remove-Item -LiteralPath $newDir -Recurse -Force }
      throw
    }
  } catch {
    if (-not (Test-Path -LiteralPath $InstallDir)) {
      Rename-Item -LiteralPath (Join-Path $parent $backupName) -NewName $instName
    }
    throw
  }
} catch {
  try { Add-Content -LiteralPath $log -Value ("{0} update failed: {1}" -f (Get-Date).ToString("s"), $_.Exception.Message) -Encoding UTF8 } catch {}
  exit 1
}
"""
    with open(script, "w", encoding="utf-8-sig") as f:
        f.write(ps)
    # 只能单独使用 CREATE_NO_WINDOW；和 DETACHED_PROCESS 组合会让进程静默不执行。
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", script, "-ParentPid", str(parent_pid), "-InstallDir", install_dir,
         "-StageDir", stage_dir, "-BackupDir", backup],
        close_fds=True, creationflags=flags)
    return {"script": script, "backup": backup}
