import os
import re
import sys
import json
import shutil
import tempfile
import zipfile
import tarfile
from pathlib import Path


# ---------------- 去除 <color> 标签 ----------------

_COLOR_TAG_RE = re.compile(r"</?color\b[^>]*>", re.IGNORECASE)


def strip_color_tags(text: str) -> str:
    """去除单个字符串中所有 <color> 标签，保留其内部文本。"""
    return _COLOR_TAG_RE.sub("", text)


def strip_color_tags_recursive(obj):
    """递归去除 dict/list/str 中所有字符串值的 <color> 标签。"""
    if isinstance(obj, str):
        return strip_color_tags(obj)
    if isinstance(obj, list):
        return [strip_color_tags_recursive(x) for x in obj]
    if isinstance(obj, dict):
        return {k: strip_color_tags_recursive(v) for k, v in obj.items()}
    return obj


# ---------------- 按 id 替换核心 ----------------

def detect_id_list_kind(data):
    if isinstance(data, dict) and isinstance(data.get("dataList"), list):
        return "dict"
    if isinstance(data, list):
        return "list"
    return None


def _get_items(data, kind):
    return data["dataList"] if kind == "dict" else data


def _set_items(data, kind, items):
    if kind == "dict":
        result = dict(data)
        result["dataList"] = items
        return result
    return items


def build_id_index(items):
    index = {}
    for i, item in enumerate(items):
        if isinstance(item, dict) and "id" in item:
            index[item["id"]] = i
    return index


def replace_by_id(src_data, dst_data):
    src_kind = detect_id_list_kind(src_data)
    if src_kind is None:
        return None, {"skip_reason": "甲文件不是带 id 的列表结构"}

    src_items = _get_items(src_data, src_kind)
    src_id_index = build_id_index(src_items)
    ignored_src = len(src_items) - len(src_id_index)

    if not src_id_index:
        return None, {"skip_reason": "甲文件中没有带 id 的元素",
                      "ignored_src": ignored_src}

    if dst_data is None:
        return src_data, {
            "replaced": 0,
            "appended": len(src_id_index),
            "ignored_src": ignored_src,
            "ignored_dst": 0,
            "no_change": 0,
            "note": "乙中无对应文件，直接采用甲的内容",
        }

    dst_kind = detect_id_list_kind(dst_data)
    if dst_kind is None:
        return None, {"skip_reason": "乙文件不是带 id 的列表结构",
                      "ignored_src": ignored_src}
    if dst_kind != src_kind:
        return None, {
            "skip_reason": f"甲/乙结构不一致 (甲={src_kind}, 乙={dst_kind})",
            "ignored_src": ignored_src,
        }

    dst_items = list(_get_items(dst_data, dst_kind))
    dst_id_index = build_id_index(dst_items)
    ignored_dst = len(dst_items) - len(dst_id_index)

    replaced = 0
    appended = 0
    no_change = 0
    for sid in src_id_index:
        sitem = src_items[src_id_index[sid]]
        if sid in dst_id_index:
            i = dst_id_index[sid]
            if dst_items[i] == sitem:
                no_change += 1
            else:
                dst_items[i] = sitem
                replaced += 1
        else:
            dst_items.append(sitem)
            dst_id_index[sid] = len(dst_items) - 1
            appended += 1

    merged = _set_items(dst_data, dst_kind, dst_items)
    return merged, {
        "replaced": replaced,
        "appended": appended,
        "ignored_src": ignored_src,
        "ignored_dst": ignored_dst,
        "no_change": no_change,
    }


def update_json_file(src_file, dst_file, indent=2, strip_color=False):
    """返回 (action, detail)；action ∈ {替换, 新增, 无变化, 跳过}"""
    try:
        with open(src_file, encoding="utf-8") as f:
            src_data = json.load(f)
    except json.JSONDecodeError as e:
        return "跳过", {"skip_reason": f"甲文件 JSON 解析失败: {e}"}

    dst_data_orig = None
    if dst_file.exists():
        try:
            with open(dst_file, encoding="utf-8") as f:
                dst_data_orig = json.load(f)
        except json.JSONDecodeError as e:
            return "跳过", {"skip_reason": f"乙文件 JSON 解析失败: {e}"}

    merged, stats = replace_by_id(src_data, dst_data_orig)
    if merged is None:
        return "跳过", stats

    if strip_color:
        merged = strip_color_tags_recursive(merged)

    # 用"原始 dst"对比，确保原地 + strip_color 时也能落盘
    if dst_data_orig is not None and merged == dst_data_orig:
        return "无变化", stats

    dst_file.parent.mkdir(parents=True, exist_ok=True)
    with open(dst_file, "w", encoding="utf-8", newline="\n") as f:
        json.dump(merged, f, ensure_ascii=False, indent=indent)
        f.write("\n")
    return ("替换" if dst_data_orig is not None else "新增"), stats


def update_dir(src_dir, dst_dir, *, indent=2, verbose=True, strip_color=False):
    src = Path(src_dir)
    dst = Path(dst_dir)
    if not src.is_dir():
        raise FileNotFoundError(f"源目录不存在: {src}")
    if not dst.is_dir():
        raise FileNotFoundError(f"目标目录不存在: {dst}")

    src_res = src.resolve()
    dst_res = dst.resolve()
    in_place = (src_res == dst_res)

    if in_place and verbose:
        print(f"[信息] 源目录与目标目录相同（{src_res}），进入原地更新模式")
        if not strip_color:
            print("[信息] 提示：原地模式下若未启用 --strip-color，"
                  "按 id 合并结果恒等于原文件（无变化）；"
                  "如需原地清理/规范化，请加 --strip-color")

    # 若 dst 位于 src 内部但二者不同，遍历 src 时必须跳过 dst 子树，
    # 否则会把"乙"里已有的文件当作"甲"再处理一遍
    skip_dst_subtree = (not in_place) and dst_res.is_relative_to(src_res)

    stats = {
        "files_replaced": 0, "files_added": 0,
        "files_no_change": 0, "files_skipped": 0,
        "items_replaced": 0, "items_appended": 0,
    }

    for root, dirs, files in os.walk(src):
        root_path = Path(root)

        # 过滤子目录：忽略系统垃圾目录；必要时排除 dst 子树
        filtered = []
        for d in dirs:
            if d == "__MACOSX":
                continue
            if skip_dst_subtree and (root_path / d).resolve() == dst_res:
                continue
            filtered.append(d)
        dirs[:] = filtered

        rel = os.path.relpath(root, src)
        target_root = dst if rel == "." else dst / rel

        for name in files:
            if name == ".DS_Store" or name.startswith("._"):
                continue
            src_file = Path(root) / name
            dst_file = target_root / name

            if src_file.suffix.lower() != ".json":
                if verbose:
                    print(f"[跳过-非JSON] {src_file}")
                stats["files_skipped"] += 1
                continue

            action, detail = update_json_file(
                src_file, dst_file, indent=indent, strip_color=strip_color)

            if action == "替换":
                stats["files_replaced"] += 1
                stats["items_replaced"] += detail["replaced"]
                stats["items_appended"] += detail["appended"]
                if verbose:
                    print(f"[替换] {dst_file}")
                    print(f"    替换 {detail['replaced']} 条  "
                          f"追加 {detail['appended']} 条  "
                          f"未变 {detail['no_change']} 条  "
                          f"甲无id忽略 {detail['ignored_src']} 条  "
                          f"乙无id保留 {detail['ignored_dst']} 条")
            elif action == "新增":
                stats["files_added"] += 1
                stats["items_appended"] += detail.get("appended", 0)
                if verbose:
                    print(f"[新增] {dst_file}  "
                          f"写入 {detail.get('appended', 0)} 条 id 元素"
                          f"（{detail.get('note','')}）")
            elif action == "无变化":
                stats["files_no_change"] += 1
                if verbose:
                    print(f"[无变化] {dst_file}")
            else:
                stats["files_skipped"] += 1
                if verbose:
                    print(f"[跳过] {dst_file}  原因: {detail['skip_reason']}")

    if verbose:
        print("\n==== 汇总 ====")
        print(f"替换文件: {stats['files_replaced']}   新增文件: {stats['files_added']}")
        print(f"无变化文件: {stats['files_no_change']}   跳过文件: {stats['files_skipped']}")
        print(f"元素替换总数: {stats['items_replaced']}   "
              f"元素追加总数: {stats['items_appended']}")
        if strip_color:
            print("已启用 --strip-color：输出中所有 <color> 标签均已去除")
        if in_place:
            print("本次为原地更新模式：源与目标为同一目录")
    return stats


# ---------------- 压缩包解压 ----------------

ARCHIVE_SUFFIXES = (
    ".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2",
    ".tar.xz", ".txz",
)


def is_archive(p: Path) -> bool:
    name = p.name.lower()
    return any(name.endswith(s) for s in ARCHIVE_SUFFIXES)


def _extract_zip(archive: Path, dest: Path) -> None:
    base = dest.resolve()
    with zipfile.ZipFile(archive) as zf:
        for m in zf.infolist():
            if not (dest / m.filename).resolve().is_relative_to(base):
                raise ValueError(f"压缩包内含非法路径: {m.filename}")
        zf.extractall(dest)


def _extract_tar(archive: Path, dest: Path) -> None:
    with tarfile.open(archive) as tf:
        base = dest.resolve()
        for m in tf.getmembers():
            if not (dest / m.name).resolve().is_relative_to(base):
                raise ValueError(f"压缩包内含非法路径: {m.name}")
        try:
            tf.extractall(dest, filter="data")
        except TypeError:
            tf.extractall(dest)


def _extract(archive: Path, dest: Path) -> None:
    name = archive.name.lower()
    if name.endswith(".zip"):
        _extract_zip(archive, dest)
    elif any(name.endswith(s) for s in (".tar", ".tar.gz", ".tgz",
                                        ".tar.bz2", ".tbz2",
                                        ".tar.xz", ".txz")):
        _extract_tar(archive, dest)
    else:
        shutil.unpack_archive(str(archive), str(dest))


def _find_content_root(extracted: Path, strip: str, verbose: bool) -> Path:
    entries = list(extracted.iterdir())
    if strip == "yes":
        if len(entries) == 1 and entries[0].is_dir():
            return entries[0]
        raise ValueError("--strip 要求压缩包解开后只有一个顶层目录，实际不满足")
    if strip == "auto" and len(entries) == 1 and entries[0].is_dir():
        if verbose:
            print(f"[信息] 自动进入压缩包内的顶层目录: {entries[0].name}")
        return entries[0]
    return extracted


def update_from_archive(archive_path, dst_dir, *, indent=2,
                        strip="auto", verbose=True, strip_color=False) -> dict:
    archive = Path(archive_path)
    if not archive.is_file():
        raise FileNotFoundError(f"压缩包不存在: {archive}")

    with tempfile.TemporaryDirectory(prefix="update_src_") as tmp:
        tmp_path = Path(tmp)
        if verbose:
            print(f"[信息] 解压到临时目录: {tmp_path}")
        _extract(archive, tmp_path)

        for junk in ("__MACOSX", ".DS_Store"):
            p = tmp_path / junk
            if p.exists():
                shutil.rmtree(p) if p.is_dir() else p.unlink()

        root = _find_content_root(tmp_path, strip, verbose)
        return update_dir(root, dst_dir, indent=indent, verbose=verbose,
                          strip_color=strip_color)


# ---------------- CLI ----------------

def main():
    raw = sys.argv[1:]
    args = [a for a in raw if not a.startswith("--")]
    flags = {a for a in raw if a.startswith("--")}

    if len(args) not in (1, 2):
        print("用法:")
        print("  python json_update.py <甲目录或压缩包> <乙目录> [选项]")
        print("  python json_update.py <目录> [选项]        # 用该目录更新自身（原地模式）")
        print("选项: --strip | --no-strip   --indent=N   --strip-color")
        sys.exit(1)

    indent = 2
    for a in raw:
        if a.startswith("--indent="):
            indent = int(a.split("=", 1)[1])

    strip = "auto"
    if "--strip" in flags:
        strip = "yes"
    elif "--no-strip" in flags:
        strip = "no"

    strip_color = "--strip-color" in flags

    src_arg = Path(args[0])
    is_archive_src = src_arg.is_file() and is_archive(src_arg)

    if len(args) == 1:
        # 单参数 = 原地模式
        if is_archive_src:
            print(f"[错误] 只给一个压缩包参数时无法确定目标目录: {src_arg}",
                  file=sys.stderr)
            sys.exit(2)
        if not src_arg.is_dir():
            print(f"[错误] 单参数模式要求是目录: {src_arg}", file=sys.stderr)
            sys.exit(2)
        dst_dir = str(src_arg)
    else:
        dst_dir = args[1]

    if is_archive_src:
        update_from_archive(src_arg, dst_dir, indent=indent, strip=strip,
                            strip_color=strip_color)
    elif src_arg.is_dir():
        update_dir(src_arg, dst_dir, indent=indent, strip_color=strip_color)
    else:
        print(f"[错误] 源既不是目录也不是支持的压缩包: {src_arg}",
              file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()