#!/usr/bin/env python3
"""filehash-dedup —— 找内容完全重复的文件，先出报告，确认后再隔离。

  扫描：  python filehash_dedup.py D:\\照片
  报告：  python filehash_dedup.py D:\\照片 --report dup.csv
  清理：  python filehash_dedup.py D:\\照片 --apply

只依赖标准库。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import os
import shutil
import sys
from collections import defaultdict

CHUNK = 1 << 20
SPAN = 1 << 16
QUARANTINE = "_duplicates"


def fix_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass


def iter_files(root: str, skip_dirs: set[str]):
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for name in files:
            path = os.path.join(base, name)
            try:
                if os.path.isfile(path) and not os.path.islink(path):
                    yield path
            except OSError:
                continue


def quick_hash(path: str, size: int) -> str:
    """首尾各 64KB 的粗指纹，先筛掉体积相同但内容不同的文件。"""
    digest = hashlib.blake2b(digest_size=16)
    with open(path, "rb") as fh:
        digest.update(fh.read(SPAN))
        if size > SPAN * 2:
            fh.seek(-SPAN, os.SEEK_END)
            digest.update(fh.read(SPAN))
    return digest.hexdigest()


def full_hash(path: str) -> str:
    digest = hashlib.blake2b(digest_size=32)
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def find_groups(root: str, skip_dirs: set[str], min_size: int) -> list[tuple[int, str, list[str]]]:
    by_size: dict[int, list[str]] = defaultdict(list)
    for path in iter_files(root, skip_dirs):
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        if size < min_size:
            continue
        by_size[size].append(path)

    groups: list[tuple[int, str, list[str]]] = []
    for size, paths in by_size.items():
        if len(paths) < 2:
            continue
        by_quick: dict[str, list[str]] = defaultdict(list)
        for path in paths:
            try:
                by_quick[quick_hash(path, size)].append(path)
            except OSError:
                continue
        for candidates in by_quick.values():
            if len(candidates) < 2:
                continue
            by_full: dict[str, list[str]] = defaultdict(list)
            for path in candidates:
                try:
                    by_full[full_hash(path)].append(path)
                except OSError:
                    continue
            for digest, same in by_full.items():
                if len(same) > 1:
                    groups.append((size, digest, sorted(same)))

    groups.sort(key=lambda item: item[0] * (len(item[2]) - 1), reverse=True)
    return groups


def human(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{size} B"
        size /= 1024
    return f"{size} B"


def pick_keeper(paths: list[str]) -> str:
    """留下最早修改的一份（通常是最原始的那份），同等时按路径长短。"""
    return min(paths, key=lambda p: (os.path.getmtime(p), len(p), p))


def quarantine(root: str, paths: list[str], keeper: str, apply: bool) -> list[tuple[str, str]]:
    plan: list[tuple[str, str]] = []
    for path in paths:
        if path == keeper:
            continue
        rel = os.path.relpath(path, root)
        dest = os.path.join(root, QUARANTINE, rel)
        plan.append((path, dest))
        if not apply:
            continue
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        stem, ext = os.path.splitext(dest)
        index = 1
        while os.path.exists(dest):
            dest = f"{stem}-{index}{ext}"
            index += 1
        shutil.move(path, dest)
    return plan


def main() -> int:
    fix_stdout()
    parser = argparse.ArgumentParser(description="按内容哈希查找并隔离重复文件")
    parser.add_argument("root", help="要扫描的目录")
    parser.add_argument("--apply", action="store_true", help="真正把重复文件移到 %s/，默认只演练" % QUARANTINE)
    parser.add_argument("--report", metavar="CSV", help="把每组明细写入 CSV")
    parser.add_argument("--min-size", type=int, default=1, help="忽略小于该字节数的文件，默认 1")
    parser.add_argument("--skip-dir", action="append", default=[".git", "node_modules", QUARANTINE],
                        help="跳过目录名，可重复")
    args = parser.parse_args()

    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        print(f"目录不存在：{root}")
        return 2

    groups = find_groups(root, set(args.skip_dir), args.min_size)
    if not groups:
        print("没有发现重复文件。")
        return 0

    waste = sum(size * (len(paths) - 1) for size, _, paths in groups)
    print(f"发现 {len(groups)} 组重复，可回收约 {human(waste)}\n")

    rows: list[list[str]] = []
    for index, (size, digest, paths) in enumerate(groups, 1):
        keeper = pick_keeper(paths)
        print(f"[{index}] {len(paths)} 份 × {human(size)}  {digest[:12]}")
        print(f"    保留: {os.path.relpath(keeper, root)}")
        plan = quarantine(root, paths, keeper, args.apply)
        for src, dest in plan:
            print(f"    {'已移走' if args.apply else '待移走'}: {os.path.relpath(src, root)}")
            rows.append([str(index), str(size), digest, keeper, src, dest if args.apply else ""])
        print()

    if args.report:
        with open(args.report, "w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.writer(fh)
            writer.writerow(["group", "size_bytes", "hash", "keeper", "duplicate", "moved_to"])
            writer.writerows(rows)
        print(f"明细已写入 {args.report}")

    if not args.apply:
        print("以上为演练结果，没有改动任何文件；加 --apply 才会移走。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
