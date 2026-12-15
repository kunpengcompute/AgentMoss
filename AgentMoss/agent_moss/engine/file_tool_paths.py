"""网关文件工具的路径角色。只解析传入的参数，不访问服务端文件系统。"""

import json
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class FileTransfer:
    sources: tuple[str, ...]
    destinations: tuple[str, ...]
    removes_source: bool


_READ = {"read", "read_file", "file_read", "filemgr-readfile"}
_WRITE = {"write", "write_file", "file_write", "copy_file", "move_file"}
_PATH = {"path", "file_path", "filepath"}
_SOURCE = {"src", "source", "source_path", "src_path", "source_file", "from", "from_path"}
_DEST = {
    "dest", "dst", "destination", "target", "to", "to_path", "new_path",
    "dest_path", "dst_path", "destination_path", "target_path", "target_file",
    "dest_file", "dst_file", "destination_file", "save_file", "save_file_path",
    "save", "save_as", "save_to", "save_path", "output", "output_file", "output_path",
    "local_path", "download_path",
}


def file_transfer(action: dict[str, str]) -> FileTransfer | None:
    """识别复制、移动和带保存位置的下载。缺少原工具名时不能假设源只读。"""
    kind = action.get("action_type", "").lower()
    if kind not in _READ and kind not in _WRITE:
        return None
    tool = (action.get("tool_name") or kind).lower()
    detail = action.get("action_detail", "").strip()
    download = "download" in tool
    if not detail.startswith("{"):
        # QwenPaw 以换行连接参数。普通 write 的第二行是正文，不能按目的路径处理。
        if tool in {"copy_file", "move_file"}:
            lines = detail.splitlines()
            if len(lines) >= 2:
                return FileTransfer((lines[0],), tuple(lines[1:]), tool == "move_file")
        if download or (kind == "read" and "://" in detail and "\n" in detail):
            paths = tuple(line for line in detail.splitlines()
                          if line and "://" not in line and not re.search(r"[|;<>]", line))
            if paths:
                return FileTransfer((), paths, False)
        return None
    try:
        obj = json.loads(detail)
    except (ValueError, RecursionError):
        return None
    if not isinstance(obj, dict):
        return None
    return _transfer_args(obj, tool, kind)


def _transfer_args(obj: dict, tool: str, kind: str) -> FileTransfer | None:
    download = "download" in tool or bool(obj.get("url"))
    sources, destinations, paths = [], [], []
    for key, value in obj.items():
        if not isinstance(value, str) or not value.strip():
            continue
        key = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", key).lower()
        if key in _SOURCE:
            sources.append(value)
        elif key == "target" and kind in _READ and not download:
            # 普通 read 的 target 是读取对象。与源路径同时出现时仍检查写入。
            paths.append(value)
        elif key in _DEST:
            destinations.append(value)
        elif key in _PATH:
            paths.append(value)
    if download or (sources and not destinations):
        destinations.extend(paths)
    elif destinations:
        sources.extend(paths)
    if not destinations:
        return None
    removes_source = bool(sources) and tool != "copy_file"
    return FileTransfer(tuple(sources), tuple(destinations), removes_source)


def is_transfer_args(obj: dict) -> bool:
    """多路径参数不能缩为单文件 payload，即使调用方允许正文为空。"""
    return _transfer_args(obj, "write", "write") is not None


def split_path_body(detail: str) -> tuple[str, str] | None:
    """QwenPaw / Deep Agents 首行声明路径，正文内的 JSON 路径字段不覆盖首行。"""
    head, sep, body = detail.partition("\n")
    head = head.strip()
    if not sep or not head or head.startswith(("{", "[")):
        return None
    if len(head) > 1 and head[0] in {"'", '"'} and head[-1] == head[0]:
        head = head[1:-1]
    elif re.search(r"[;|&<>]", head) or (" " in head and not head.startswith(("/", "./", "../", "~/"))):
        return None
    if head in ("", "?", "-"):
        return None
    return head, body
