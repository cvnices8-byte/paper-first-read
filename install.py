#!/usr/bin/env python3
"""把 paper-first-read 装进各个智能体的技能目录。只复制文件，不联网。

  python3 install.py                 自动识别已安装的智能体
  python3 install.py --target all    全部安装
  python3 install.py --project DIR   只装进某个项目或知识库文件夹
"""
import argparse
import datetime as dt
import shutil
import sys
from pathlib import Path

NAME = "paper-first-read"
SRC = Path(__file__).resolve().parent / "plugins" / NAME / "skills" / NAME
HOME = Path.home()
TARGETS = {
    "claude": ("Claude Code", HOME / ".claude" / "skills", [".claude"]),
    "agents": ("ChatGPT / Codex 与 DeepSeek Harness", HOME / ".agents" / "skills", [".agents", ".codex", ".dsh"]),
    "antigravity": ("Google Antigravity", HOME / ".gemini" / "config" / "skills", [".gemini/config", ".gemini/antigravity", ".gemini/antigravity-ide"]),
}


def install(folder, label, dry):
    dest = folder / NAME
    if dest.is_symlink():
        print(f"跳过 {label}：{dest} 是一个链接，请自行处理。")
        return
    if dest.exists():
        skill = dest / "SKILL.md"
        if not skill.exists() or f"name: {NAME}" not in skill.read_text(encoding="utf-8", errors="replace"):
            print(f"跳过 {label}：{dest} 已存在，而且不是本插件。")
            return
        # The backup must live outside the skills folder, or agents would list it as a second skill.
        backup = HOME / ".paper-first-read-backup" / f"{dt.datetime.now():%Y%m%d-%H%M%S}-{folder.parent.name.lstrip('.')}"
        print(f"{label}：更新 {dest}（旧版备份到 {backup}）")
        if not dry:
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dest), str(backup))
    else:
        print(f"{label}：安装到 {dest}")
    if not dry:
        shutil.copytree(SRC, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store"))


def main():
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="安装 paper-first-read 技能")
    ap.add_argument("--target", choices=["auto", "all", *TARGETS], default="auto")
    ap.add_argument("--project", help="装进这个文件夹的 .agents/skills 和 .claude/skills")
    ap.add_argument("--dry-run", action="store_true", help="只显示会做什么")
    a = ap.parse_args()
    if a.project:
        root = Path(a.project).expanduser().resolve()
        if not root.is_dir():
            sys.exit(f"找不到文件夹：{root}")
        install(root / ".agents" / "skills", "项目（ChatGPT/Codex、Antigravity、DeepSeek Harness）", a.dry_run)
        install(root / ".claude" / "skills", "项目（Claude Code）", a.dry_run)
    else:
        picked = [k for k, (_, _, marks) in TARGETS.items()
                  if a.target in ("all", k) or (a.target == "auto" and any((HOME / m).exists() for m in marks))]
        if not picked:
            sys.exit("没有识别到支持的智能体。用 --target all 或 --project <文件夹> 指定。")
        for k in picked:
            install(TARGETS[k][1], TARGETS[k][0], a.dry_run)
    print("完成。重启智能体或新开一个对话，然后说：“拆解这篇论文”。")


if __name__ == "__main__":
    main()
