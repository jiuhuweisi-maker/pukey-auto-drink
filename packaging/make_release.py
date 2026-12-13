#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一键打包 + 打 tag + 上传 GitHub Release（Windows / 任意平台均可跑）。

用法（在仓库根目录）：
    RELEASE.bat                      # 读 core/version.py 的版本号 → 跑单测 → 打包 → 打 tag → 发 Release
    RELEASE.bat --skip-tests         # 跳过单测（只想快速出包）
    RELEASE.bat --tag v1.3.0         # 指定 tag（版本号没改但想换个 tag 时用）
    RELEASE.bat --no-upload          # 只在本地打包，不碰 git / gh
    RELEASE.bat --force              # 允许工作区有未提交改动（默认会拒绝）

产物：
    dist/PukeyTrainer/PukeyTrainer.exe        本地可直接运行
    release/BistroTrainer-<tag>-win64.zip     可直接发给别人 / 上传 Release
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import zipfile
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIST = os.path.join(ROOT, "dist", "PukeyTrainer")
BUILD = os.path.join(ROOT, "build")
RELEASE_DIR = os.path.join(ROOT, "release")
GUIDE_SRC = os.path.join(ROOT, "packaging", "使用说明.txt")
NOTES_TPL = os.path.join(ROOT, "packaging", "RELEASE_NOTES.md")
ICON_PATH = os.path.join(ROOT, "packaging", "app.ico")
ICON_GEN = os.path.join(ROOT, "packaging", "make_icon.py")

PYINSTALLER_ARGS = [
    "--noconfirm", "--onedir", "--windowed", "--name", "PukeyTrainer",
    "--add-data", "ui;ui",
    "--add-data", "assets;assets",
    "--add-data", "data;data",
    "--add-data", "ue4ss_bridge;ue4ss_bridge",
    "--collect-all", "webview",
    "--collect-all", "rapidocr_onnxruntime",
    "--collect-all", "onnxruntime",
    "PukeyTrainer.py",
]


def step(msg):
    print("\n==> " + msg, flush=True)


def run(cmd, capture=False, allow_fail=False):
    print("    $ " + " ".join(cmd), flush=True)
    res = subprocess.run(cmd, cwd=ROOT, text=True,
                         stdout=subprocess.PIPE if capture else None,
                         stderr=subprocess.STDOUT if capture else None)
    if res.returncode != 0 and not allow_fail:
        out = (res.stdout or "").strip()
        if out:
            print(out[-2000:])
        sys.exit("[失败] 命令返回 %d" % res.returncode)
    return (res.stdout or "").strip()


def read_version():
    sys.path.insert(0, ROOT)
    from core.version import APP_VERSION  # noqa: F401  (唯一事实源)
    return str(APP_VERSION).strip()


def derive_tag(version):
    """v1.2 → v1.2.0（三段式），v1.2.3 原样保留。"""
    v = version if version.startswith("v") else "v" + version
    if re.fullmatch(r"v\d+\.\d+", v):
        v += ".0"
    return v


def ensure_clean_or_abort(force):
    dirty = run(["git", "status", "--porcelain"], capture=True)
    if dirty and not force:
        print("[拒绝] 工作区有未提交改动，先提交或加 --force：\n" + dirty)
        sys.exit(1)


def build_exe():
    step("清理旧产物并打包（PyInstaller）")
    for p in (BUILD, DIST):
        if os.path.isdir(p):
            try:
                shutil.rmtree(p)
            except Exception as exc:
                # 某些受限环境会拦截大批量删除（如 dist 上千文件）。降级：
                # 只删旧 exe（单文件，保证重新生成带新图标），其余交给 PyInstaller --noconfirm 覆盖。
                print("    [警告] 无法整体清理 %s（%s）→ 仅删旧 exe，靠 --noconfirm 覆盖" % (p, exc))
                old_exe = os.path.join(p, "PukeyTrainer.exe")
                if os.path.isfile(old_exe):
                    try:
                        os.remove(old_exe)
                    except Exception:
                        pass
    # 图标：缺失时按 make_icon.py 源码重新生成，保证任何机器打出来的包都带图标
    if not os.path.isfile(ICON_PATH) and os.path.isfile(ICON_GEN):
        print("    $ 生成图标 %s" % ICON_PATH, flush=True)
        run([sys.executable, ICON_GEN])
    args = list(PYINSTALLER_ARGS)
    if os.path.isfile(ICON_PATH):
        args[1:1] = ["--icon", ICON_PATH]  # 紧跟 pyinstaller 命令之后
        print("    图标: %s" % ICON_PATH, flush=True)
    run([sys.executable, "-m", "PyInstaller"] + args)
    exe = os.path.join(DIST, "PukeyTrainer.exe")
    if not os.path.isfile(exe):
        sys.exit("[失败] 没有生成 PukeyTrainer.exe")
    print("    exe: %s (%.1f MB)" % (exe, os.path.getsize(exe) / 1048576.0))


def copy_guide():
    if not os.path.isfile(GUIDE_SRC):
        print("[警告] 缺少 packaging/使用说明.txt，跳过")
        return
    step("复制使用说明到包内")
    text = open(GUIDE_SRC, encoding="utf-8-sig").read()
    dst = os.path.join(DIST, "使用说明.txt")
    with open(dst, "w", encoding="utf-8-sig", newline="\r\n") as fh:
        fh.write(text)
    print("    " + dst)


def make_zip(tag):
    step("压缩免安装包（根目录 PukeyTrainer/）")
    os.makedirs(RELEASE_DIR, exist_ok=True)
    out = os.path.join(RELEASE_DIR, "BistroTrainer-%s-win64.zip" % tag)
    if os.path.exists(out):
        os.remove(out)
    names = []
    for base, _dirs, files in os.walk(DIST):
        for f in files:
            full = os.path.join(base, f)
            rel = os.path.relpath(full, DIST).replace("\\", "/")
            names.append((full, "PukeyTrainer/" + rel))
    names.sort(key=lambda t: t[1])
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for full, arc in names:
            z.write(full, arc)
    print("    %s (%.1f MB, %d files)" % (out, os.path.getsize(out) / 1048576.0, len(names)))
    return out


def write_notes(tag, version):
    step("生成 Release 说明")
    tpl = open(NOTES_TPL, encoding="utf-8").read() if os.path.isfile(NOTES_TPL) else ""
    notes = tpl.replace("{{VERSION}}", version).replace("{{TAG}}", tag).replace("{{DATE}}", date.today().isoformat())
    last = run(["git", "describe", "--tags", "--abbrev=0"], capture=True, allow_fail=True)
    rng = "%s..HEAD" % last if last else "HEAD"
    commits = run(["git", "log", rng, "--oneline", "--no-merges"], capture=True, allow_fail=True)
    if commits:
        notes += "\n\n### 本次提交\n\n```\n" + "\n".join(commits.splitlines()[:40]) + "\n```\n"
    path = os.path.join(RELEASE_DIR, "RELEASE_NOTES_%s.md" % tag)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(notes)
    print("    " + path)
    return path


def git_tag(tag, version):
    step("打 tag %s 并推送" % tag)
    existing = run(["git", "tag", "-l", tag], capture=True)
    if existing:
        print("    tag 已存在，跳过创建（可用 --tag 换一个）")
    else:
        run(["git", "tag", "-a", tag, "-m", "Bistro Trainer %s" % version])
    run(["git", "push", "origin", "HEAD", "--follow-tags"])


def upload(tag, zip_path, notes_path):
    step("发布 GitHub Release %s" % tag)
    exists = run(["gh", "release", "view", tag], capture=True, allow_fail=True)
    if exists:
        print("    Release 已存在 → 覆盖上传资产")
        run(["gh", "release", "upload", tag, zip_path, "--clobber"])
        print("    %s" % run(["gh", "release", "view", tag, "--json", "url", "-q", ".url"], capture=True))
    else:
        out = run(["gh", "release", "create", tag, zip_path,
                   "--title", "%s · 免安装版（Win64）" % tag,
                   "--notes-file", notes_path])
        print("    " + out)


def main():
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--tag", default="")
    ap.add_argument("--skip-tests", action="store_true")
    ap.add_argument("--no-upload", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    os.chdir(ROOT)
    version = read_version()
    tag = args.tag.strip() or derive_tag(version)
    print("版本 %s → tag %s" % (version, tag))

    if not args.no_upload:
        ensure_clean_or_abort(args.force)

    if not args.skip_tests:
        step("跑全量单元测试")
        run([sys.executable, "-m", "unittest", "discover", "-s", "tests"])

    build_exe()
    copy_guide()
    zip_path = make_zip(tag)

    if args.no_upload:
        step("完成（--no-upload：未打 tag、未上传）")
        print("    " + zip_path)
        return

    notes = write_notes(tag, version)
    git_tag(tag, version)
    upload(tag, zip_path, notes)
    print("\n[done] 本地：%s" % zip_path)


if __name__ == "__main__":
    main()
