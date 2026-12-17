# -*- coding: utf-8 -*-
"""
Minecraft Java 版自动安装脚本（适配 PCL / PCL2 / PCL CE）

功能：
  1. 自动定位 PCL 启动器目录，并从 config.v1.yml 读取它的游戏目录；
  2. 每次运行自动查询 Mojang 官方版本清单，取最新正式版：
     - 已安装且完整 → 什么都不做；
     - 有新版本 → 只把新版本的文件下载进去；
  3. 下载客户端 jar/json、Windows 依赖库、资源索引和缺失的资源对象；
  4. 全部按官方 SHA-1 校验；「只新增、不修改」：已存在的任何文件
     （版本目录、已有版本、依赖库、资源、PCL 配置）一律不动、不覆盖，
     校验不一致的只提示，不修改。

用法：
  python install_mc.py                  # 自动下载最新正式版（默认）
  python install_mc.py 26.4             # 安装指定版本
  python install_mc.py latest-snapshot  # 安装最新快照
  python install_mc.py 26.4 --pcl "D:\\mcwor\\PCL"
  python install_mc.py 26.4 --game-dir "D:\\mcwor\\.minecraft"
  python install_mc.py --detect-only    # 只显示定位到的 PCL / 游戏目录 / Java / 最新版本状态
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import ctypes
import hashlib
import json
import os
import re
import shutil
import string
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

MANIFEST_URLS = [
    "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json",
    "https://launchermeta.mojang.com/mc/game/version_manifest_v2.json",
]
UA = {"User-Agent": "WorkBuddy-MC-Installer/1.0 (+official Mojang metadata)"}
RESOURCES_BASE = "https://resources.download.minecraft.net"  # 资源对象下载源（测试时可替换）
IS_WINDOWS = os.name == "nt"
PRUNE_DIRS = {
    "windows", "program files", "program files (x86)", "programdata", "$recycle.bin",
    "system volume information", "recovery", "perflogs", "msocache", "node_modules",
    ".git", ".svn", "appdata", "onedrivetemp", "windowsapps", "winsxs",
}


# --------------------------------------------------------------------------- utils
def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if abs(n) < 1024 or unit == "GiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0
    return f"{n:.1f} GiB"


def sha1_file(p: Path) -> str:
    h = hashlib.sha1()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def valid_file(path: Path, expected_sha1: str, expected_size: int | None = None) -> bool:
    try:
        if expected_size is not None and path.stat().st_size != expected_size:
            return False
        return sha1_file(path) == expected_sha1
    except OSError:
        return False


def load_json_url(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def fetch_json_with_fallback(urls):
    last = None
    for attempt in range(2):
        for u in urls:
            try:
                return load_json_url(u), u
            except Exception as e:  # try backup / retry
                last = e
        time.sleep(1.0 + attempt * 2.0)
    raise last


# --------------------------------------------------------------------------- PCL locating
def parse_pcl_config(path: Path) -> dict:
    """config.v1.yml 是简单的 key: value 文本（可能带 UTF-8 BOM）。"""
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        k, v = line.split(":", 1)
        v = v.strip().strip('"').strip("'")
        out[k.strip()] = v
    return out


def launcher_root(config_dir: Path) -> Path:
    """config.v1.yml 所在目录可能是 <启动器目录>/PCL（PCL CE 的布局），
    此时 "$" 指启动器目录（即上一级，里面有 PCL*.exe）。"""
    if any(config_dir.glob("*.exe")):
        return config_dir
    parent = config_dir.parent
    if any(parent.glob("PCL*.exe")) or any(parent.glob("Plain Craft Launcher*.exe")):
        return parent
    return config_dir


def resolve_game_dir(pcl_dir: Path, select_value: str) -> Path | None:
    if not select_value:
        return None
    v = select_value.replace("/", "\\").strip()
    if v.startswith("$"):
        # PCL 里 "$.minecraft\" 表示「启动器目录 + .minecraft\」
        rel = v[1:].lstrip("\\")
        return (launcher_root(pcl_dir) / rel).resolve()
    p = Path(v)
    if not p.is_absolute():
        p = pcl_dir / p
    return p.resolve()


def latest_mtime(directory: Path, pattern: str) -> float:
    best = 0.0
    try:
        for p in directory.glob(pattern):
            try:
                best = max(best, p.stat().st_mtime)
            except OSError:
                pass
    except OSError:
        pass
    return best


def fixed_drive_roots(max_depth: int = 3) -> list[Path]:
    roots: list[Path] = []
    if not IS_WINDOWS:
        return roots
    try:
        k32 = ctypes.windll.kernel32
        mask = k32.GetLogicalDrives()
        k32.GetDriveTypeW.restype = ctypes.c_uint
        for i, letter in enumerate(string.ascii_uppercase):
            if mask & (1 << i):
                root = f"{letter}:\\"
                if k32.GetDriveTypeW(root) == 3:  # DRIVE_FIXED
                    roots.append(Path(root))
    except Exception:
        pass
    return roots


def discover_pcl_dirs(extra=None) -> list[Path]:
    """在常见位置寻找含 config.v1.yml 的 PCL 目录（有限深度，自动剪枝系统目录）。"""
    found: set[Path] = set()
    if extra:
        p = Path(extra).expanduser()
        if p.is_file():
            p = p.parent
        if p.exists():
            found.add(p.resolve())

    # 常见直接位置
    home = Path.home()
    appdata = Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
    for cand in (
        appdata / "PCL", appdata / "PCL2",
        home / "Desktop", home / "Downloads", home / "Documents",
    ):
        if (cand / "config.v1.yml").exists() or (cand / "PCL.exe").exists():
            found.add(cand.resolve())

    # 所有固定盘的有限深度扫描：只找带 PCL 特征文件的目录
    for root in fixed_drive_roots():
        # BFS: (dir, depth)
        stack: list[tuple[Path, int]] = [(root, 0)]
        scanned = 0
        while stack and scanned < 20000:
            d, depth = stack.pop()
            scanned += 1
            try:
                with os.scandir(d) as it:
                    for e in it:
                        try:
                            if not e.is_dir(follow_symlinks=False):
                                continue
                        except OSError:
                            continue
                        name_l = e.name.lower()
                        if name_l in PRUNE_DIRS or name_l.startswith("$") or name_l.startswith("."):
                            continue
                        sub = Path(e.path)
                        if (sub / "config.v1.yml").exists() or (sub / "PCL.exe").exists():
                            found.add(sub.resolve())
                            continue  # 找到 PCL 就不再向内扫
                        if depth + 1 < 2:
                            stack.append((sub, depth + 1))
            except (OSError, PermissionError):
                continue

    # 过滤：必须有可读的 config.v1.yml 或可执行文件
    result = []
    for d in found:
        try:
            if not d.is_dir():
                continue
            if (d / "config.v1.yml").exists() or (d / "PCL.exe").exists() or (d / "PCL2.exe").exists():
                result.append(d)
        except OSError:
            continue
    return result


def choose_pcl(explicit_pcl=None, explicit_game_dir=None):
    """返回 (pcl_dir, game_dir, 说明)。优先带有效游戏目录、日志最新的 PCL。"""
    cands = discover_pcl_dirs(explicit_pcl)
    scored = []
    for d in cands:
        data_dir = d
        if not (d / "config.v1.yml").exists() and (d / "PCL" / "config.v1.yml").exists():
            data_dir = d / "PCL"
        cfg_path = data_dir / "config.v1.yml"
        cfg = parse_pcl_config(cfg_path) if cfg_path.exists() else {}
        game = resolve_game_dir(data_dir, cfg.get("LaunchFolderSelect", ""))
        if explicit_game_dir:
            game = Path(explicit_game_dir).expanduser().resolve()
        if game is None and (d / ".minecraft").exists():
            game = (d / ".minecraft").resolve()
        score = 0.0
        if game and game.exists():
            score += 1000.0
            if (game / "versions").exists():
                score += 100.0
                try:
                    score += min(30, len(list((game / "versions").iterdir())))
                except OSError:
                    pass
        score += latest_mtime(data_dir, "Log*.txt") / 1e6   # 越大越新
        score += latest_mtime(data_dir, "config.v1.yml") / 1e9
        if any(d.glob("*.exe")):
            score += 2.0
        scored.append((score, data_dir, game, cfg))

    if not scored:
        if explicit_game_dir:
            return None, Path(explicit_game_dir).expanduser().resolve(), "未找到 PCL，仅使用 --game-dir"
        raise SystemExit(
            "未找到 PCL 启动器目录。请用 --pcl 指定启动器目录，或用 --game-dir 指定 .minecraft 目录。"
        )

    scored.sort(key=lambda x: x[0], reverse=True)
    _, d, game, cfg = scored[0]
    if game is None:
        game = d / ".minecraft"
    if explicit_game_dir:
        game = Path(explicit_game_dir).expanduser().resolve()
    if not game.is_absolute():
        game = (d / game).resolve()
    return d, game, cfg


# --------------------------------------------------------------------------- Java check
def detect_java_major(game_dir: Path) -> tuple[int | None, str | None]:
    best = (None, None)
    # 1) PCL 记录的 Java 列表
    appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    pcl_cfg = appdata / "PCL" / "config.json"
    if pcl_cfg.exists():
        try:
            data = json.loads(pcl_cfg.read_text(encoding="utf-8-sig"))
            for j in data.get("JavaList", []):
                folder = j.get("Folder", "")
                exe = Path(folder) / ("java.exe" if IS_WINDOWS else "java")
                major = (j.get("Version") or {}).get("Major")
                if major and exe.exists() and (best[0] is None or major > best[0]):
                    best = (int(major), str(exe))
        except Exception:
            pass
    # 2) 游戏目录与默认 .minecraft 下的 runtime
    for base in (game_dir, Path.home() / "AppData" / "Roaming" / ".minecraft"):
        rt = base / "runtime"
        if rt.exists():
            for exe in rt.glob("*/bin/java.exe"):
                try:
                    out = subprocess.run([str(exe), "-version"], capture_output=True, text=True, timeout=8)
                    m = re.search(r'version "(\d+)', (out.stderr or "") + (out.stdout or ""))
                    if m:
                        major = int(m.group(1))
                        if best[0] is None or major > best[0]:
                            best = (major, str(exe))
                except Exception:
                    pass
    # 3) PATH
    try:
        exe = shutil.which("java")
        if exe:
            out = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=8)
            m = re.search(r'version "(\d+)', (out.stderr or "") + (out.stdout or ""))
            if m:
                major = int(m.group(1))
                if best[0] is None or major > best[0]:
                    best = (major, exe)
    except Exception:
        pass
    return best


# --------------------------------------------------------------------------- downloader
def rules_allow(rules: list | None) -> bool:
    """按当前平台（Windows x64）判断版本清单里的 rules。"""
    if not rules:
        return True
    allowed = False
    for r in rules:
        cond = True
        osr = r.get("os") or {}
        if osr:
            name = osr.get("name")
            if name and name != "windows":
                cond = False
            arch = osr.get("arch")
            if arch and arch != "x64":
                cond = False
            vr = osr.get("versionRange")
            if vr and IS_WINDOWS:
                # 当前 Windows 11/10 均满足现代版本范围，旧上限规则直接忽略
                pass
        if r.get("features"):
            cond = False  # 安装器不模拟游戏特性
        if cond:
            allowed = (r.get("action", "allow") == "allow")
    return allowed


class Downloader:
    def __init__(self, jobs: int = 8, retries: int = 5):
        self.jobs = jobs
        self.retries = retries

    def download_one(self, url: str, dest: Path, sha1: str, size: int | None = None) -> bool:
        dest = Path(dest)
        if dest.exists():
            return False  # 已有文件一律不动
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=dest.name + ".", suffix=".part", dir=str(dest.parent))
        os.close(fd)
        tmp = Path(tmp_name)
        last_err = None
        for attempt in range(self.retries):
            try:
                req = urllib.request.Request(url, headers=UA)
                with urllib.request.urlopen(req, timeout=180) as r, open(tmp, "wb") as f:
                    shutil.copyfileobj(r, f, 1024 * 1024)
                if not valid_file(tmp, sha1, size):
                    raise RuntimeError(f"校验失败: {dest.name}")
                os.replace(tmp, dest)
                return True
            except Exception as e:
                last_err = e
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                time.sleep(1.0 + attempt * 2.0)
        raise RuntimeError(f"下载失败 {url}: {last_err}")

    def run(self, label: str, items: list[tuple[str, Path, str, int | None]]):
        """items: (url, dest, sha1, size)。
        只新增不存在的文件，绝不覆盖/修改任何已有文件。
        返回 (新增数量, 已存在但校验不一致的文件列表)。"""
        pending = []
        conflicts: list[Path] = []
        for url, dest, sha1, size in items:
            dest = Path(dest)
            if dest.exists():
                if not valid_file(dest, sha1, size):
                    conflicts.append(dest)
                continue
            pending.append((url, dest, sha1, size))
        total_missing = len(pending)
        size_sum = sum(x[3] or 0 for x in pending)
        print(f"{label}: 共 {len(items)} 个，已有 {len(items) - total_missing} 个（不动），需新增 {total_missing} 个（{human(size_sum)}）")
        if conflicts:
            print(f"  注意：{len(conflicts)} 个已存在文件与官方校验不一致，已保持原样未改动（例如 {conflicts[0].name}）")
        if total_missing == 0:
            return 0, conflicts
        done = 0
        t0 = time.time()
        with cf.ThreadPoolExecutor(max_workers=self.jobs) as ex:
            futs = [ex.submit(self.download_one, u, d, s, z) for u, d, s, z in pending]
            for f in cf.as_completed(futs):
                f.result()
                done += 1
                if done == total_missing or done % 50 == 0 or total_missing <= 20:
                    print(f"  {label}: {done}/{total_missing}  ({time.time() - t0:.0f}s)", flush=True)
        return total_missing, conflicts


# --------------------------------------------------------------------------- manifest helpers
def build_jobs(data: dict, root: Path):
    ver = data["id"]
    ver_dir = root / "versions" / ver
    client = data["downloads"]["client"]
    ver_jobs = [
        (client["url"], ver_dir / f"{ver}.jar", client["sha1"], client.get("size")),
    ]

    lib_jobs = []
    seen = set()
    for lib in data.get("libraries", []):
        if not rules_allow(lib.get("rules")):
            continue
        downloads = lib.get("downloads") or {}
        art = downloads.get("artifact")
        if art:
            p = art.get("path")
            if not p:
                parts = lib["name"].split(":")
                p = "/".join([parts[0].replace(".", "/"), parts[1], parts[2],
                              f"{parts[1]}-{parts[2]}" + (f"-{parts[3]}" if len(parts) > 3 else "") + ".jar"])
            if p not in seen:
                seen.add(p)
                lib_jobs.append((art["url"], root / "libraries" / p, art["sha1"], art.get("size")))
        for cname, art in (downloads.get("classifiers") or {}).items():
            if "natives-windows" not in cname:
                continue
            p = art.get("path")
            if p and p not in seen:
                seen.add(p)
                lib_jobs.append((art["url"], root / "libraries" / p, art["sha1"], art.get("size")))
    return ver_dir, ver_jobs, lib_jobs


def resolve_target_version(version_id: str, manifest: dict) -> str:
    latest = manifest.get("latest", {})
    if version_id in ("auto", "latest", "release", "latest-release"):
        return latest["release"]
    if version_id in ("latest-snapshot", "snapshot"):
        return latest["snapshot"]
    return version_id


def install_version(dl: Downloader, version_id: str, root: Path):
    manifest, _ = fetch_json_with_fallback(MANIFEST_URLS)
    version_id = resolve_target_version(version_id, manifest)
    entry = next((v for v in manifest["versions"] if v["id"] == version_id), None)
    if not entry:
        recent = ", ".join(v["id"] for v in manifest["versions"][:12])
        raise SystemExit(f"版本清单里没有 '{version_id}'。最近的版本：{recent}")

    is_latest_release = version_id == manifest.get("latest", {}).get("release")
    tag = "最新正式版" if is_latest_release else entry.get("type", "?")
    print(f"目标版本: {entry['id']}  ({tag}, 发布于 {entry.get('releaseTime', '?')[:10]})")
    ver_dir = root / "versions" / version_id
    json_path = ver_dir / f"{version_id}.json"

    already = json_path.exists()
    if already:
        # 版本已存在：只读取校验，绝不改写原文件
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
        except Exception:
            raise SystemExit(f"版本目录已存在，但 {json_path} 无法解析；按「不动原文件」原则脚本不会覆盖它，请手动处理后再运行。")
        if data.get("id") != version_id:
            raise SystemExit(f"{json_path} 里的 id 不是 {version_id}；脚本不会覆盖已有文件。")
    else:
        ver_dir.mkdir(parents=True, exist_ok=True)
        # 官方版本 json 原样下载（按官方 SHA-1 校验，PCL 靠它识别版本）
        dl.run("版本元数据", [(entry["url"], json_path, entry["sha1"], entry.get("size"))])
        data = json.loads(json_path.read_text(encoding="utf-8"))
        if data.get("id") != version_id:
            raise SystemExit("版本元数据校验失败：id 不一致")

    ver_dir, ver_jobs, lib_jobs = build_jobs(data, root)
    jar_path = ver_dir / f"{version_id}.jar"
    jar_complete = jar_path.exists()

    if already and jar_complete:
        print(f"  该版本已存在且文件齐全，跳过版本下载（原文件不动）")
    else:
        dl.run("客户端", ver_jobs)
    print(f"版本文件: {ver_dir}")

    dl.run("依赖库", lib_jobs)

    ai = data["assetIndex"]
    index_path = root / "assets" / "indexes" / f"{ai['id']}.json"
    dl.run("资源索引", [(ai["url"], index_path, ai["sha1"], ai.get("size"))])
    assets = json.loads(index_path.read_text(encoding="utf-8"))["objects"]
    asset_jobs = []
    for rel, info in assets.items():
        h = info["hash"]
        dest = root / "assets" / "objects" / h[:2] / h
        if not dest.exists():
            asset_jobs.append((f"{RESOURCES_BASE}/{h[:2]}/{h}", dest, h, info.get("size")))
    dl.run("游戏资源", asset_jobs)

    # 最终完整性检查：缺失才算失败；已有但校验不一致的只提示（不动原文件）
    missing = []
    conflicts = []

    def check(dest: Path, sha1: str, size):
        if not dest.exists():
            missing.append(str(dest))
        elif not valid_file(dest, sha1, size):
            conflicts.append(str(dest))

    for _, dest, sha1, size in ver_jobs + lib_jobs:
        check(dest, sha1, size)
    for info in assets.values():
        h = info["hash"]
        check(root / "assets" / "objects" / h[:2] / h, h, info.get("size"))
    if missing:
        raise SystemExit(f"安装后仍有 {len(missing)} 个文件缺失，例如：{missing[0]}")
    if conflicts:
        print(f"提示：有 {len(conflicts)} 个已存在的文件与官方校验不一致，按「不动原文件」原则已保持原样（例如 {conflicts[0]}）。")
    return ver_dir, data, already


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="从 Mojang 官方源自动下载最新 Minecraft Java 版到 PCL 游戏目录（自动定位 PCL；只新增不改动任何已有文件；SHA-1 校验）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例:\n  python install_mc.py                  # 自动下载最新正式版\n  python install_mc.py latest-snapshot  # 自动下载最新快照\n  python install_mc.py 26.4 --pcl \"D:\\mcwor\\PCL\"",
    )
    ap.add_argument("version", nargs="?", default="auto", help="留空=自动下载最新正式版；也可填版本号或 latest-snapshot")
    ap.add_argument("--pcl", help="手动指定 PCL 启动器目录")
    ap.add_argument("--game-dir", help="手动指定 .minecraft 目录（覆盖 PCL 配置里的路径）")
    ap.add_argument("--jobs", type=int, default=8, help="并发下载线程数（默认 8）")
    ap.add_argument("--detect-only", action="store_true", help="只显示检测结果，不下载")
    args = ap.parse_args(argv)

    pcl_dir, game_dir, _ = choose_pcl(args.pcl, args.game_dir)
    print(f"PCL 配置目录 : {pcl_dir if pcl_dir else '（未找到）'}")
    if pcl_dir:
        print(f"PCL 启动器目录 : {launcher_root(pcl_dir)}")
    print(f"游戏目录 : {game_dir}")
    if args.detect_only:
        req_java = "?"
        vid = args.version
        installed_note = ""
        try:
            manifest, _ = fetch_json_with_fallback(MANIFEST_URLS)
            vid = resolve_target_version(args.version, manifest)
            e = next(v for v in manifest["versions"] if v["id"] == vid)
            d = load_json_url(e["url"])
            req_java = (d.get("javaVersion") or {}).get("majorVersion", "?")
            vdir = game_dir / "versions" / vid
            ok = (vdir / f"{vid}.json").exists() and (vdir / f"{vid}.jar").exists()
            installed_note = "已安装" if ok else "未安装（运行脚本会自动下载）"
        except Exception as e:
            print(f"版本信息查询失败: {e}")
            installed_note = "（版本信息查询失败）"
        jm, jp = detect_java_major(game_dir)
        print(f"目标版本 : {vid}（需要 Java {req_java}）  {installed_note}")
        print(f"已检测到 : Java {jm if jm else '未找到'} {('- ' + jp) if jp else ''}")
        return 0

    game_dir.mkdir(parents=True, exist_ok=True)
    dl = Downloader(jobs=max(1, args.jobs))
    t0 = time.time()
    ver_dir, data, already = install_version(dl, args.version, game_dir)

    # Java 提示
    req = (data.get("javaVersion") or {}).get("majorVersion")
    jm, jp = detect_java_major(game_dir)
    if req:
        if jm is None:
            print(f"提示: 该版本需要 Java {req}，未在本机检测到；PCL 启动时通常会自动下载运行时。")
        elif jm < int(req):
            print(f"提示: 该版本需要 Java {req}，当前最高检测到 Java {jm}（{jp}），请在 PCL 里指定更高版本 Java。")
        else:
            print(f"Java 检查: 已检测到 Java {jm}，满足要求（≥ {req}）。")

    if already:
        print(f"完成 ✔  {ver_dir} 已存在且完整（用时 {time.time() - t0:.1f}s），未改动任何原有文件。")
    else:
        print(f"安装完成 ✔  {ver_dir}  用时 {time.time() - t0:.1f}s（仅新增文件，未改动任何原有文件）")
    print("打开/刷新 PCL，版本列表里即可看到该版本。")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已取消。")
        sys.exit(130)
    except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
        print("\n网络错误：无法连接 Mojang 服务器，请检查网络或代理后重试。")
        print(f"详情：{e}")
        sys.exit(1)
