"""Optional WeChat record discovery and Baidu Netdisk backup.

The WeChat database is encrypted and is never decrypted here.  This module
only remembers the storage location, builds a local archive of the readable
records folder, and uploads that archive when the user has supplied their own
Baidu Netdisk access token in settings.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import zipfile
from pathlib import Path
from typing import Callable

import requests

BAIDU_UPLOAD = "https://pan.baidu.com/rest/2.0/xpan/file"
BLOCK_SIZE = 4 * 1024 * 1024


def _is_storage(path: Path) -> bool:
    if not path.is_dir():
        return False
    markers = ("db_storage", "msg", "all_users", "FileStorage", "Msg")
    return any((path / marker).exists() for marker in markers)


def detect_storage() -> Path | None:
    """Find a local WeChat storage directory without opening any database."""
    candidates: list[Path] = []
    home = Path.home()
    for name in ("xwechat_files", "WeChat Files", "WeChatFiles"):
        candidates.append(home / "Documents" / name)
        candidates.append(home / "Desktop" / name)

    try:
        import winreg

        for root, subkey in (
            (winreg.HKEY_CURRENT_USER, r"Software\Tencent\WeChat"),
            (winreg.HKEY_CURRENT_USER, r"Software\Tencent\Weixin"),
        ):
            try:
                with winreg.OpenKey(root, subkey) as key:
                    for value_name in ("FileSavePath", "SavePath", "XWeChatFilesPath"):
                        try:
                            value, _ = winreg.QueryValueEx(key, value_name)
                        except OSError:
                            continue
                        if not value:
                            continue
                        p = Path(str(value)).expanduser()
                        if p.name in ("WeChat Files", "xwechat_files"):
                            candidates.append(p)
                        else:
                            candidates.extend((p / "WeChat Files", p / "xwechat_files"))
            except OSError:
                continue
    except Exception:
        pass

    seen: set[str] = set()
    for candidate in candidates:
        try:
            resolved = str(candidate.resolve())
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        if _is_storage(candidate):
            return candidate
    return None


def create_backup(
    source: Path,
    destination: Path,
    include_media: bool = False,
    on_progress: Callable[[str], None] | None = None,
    stop_event: threading.Event | None = None,
) -> Path:
    """Archive the records folder; skip caches but keep the record data."""
    if not source.is_dir():
        raise RuntimeError("微信记录目录不存在")
    destination.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    archive = destination / f"微信记录_{stamp}.zip"
    skip_names = {"cache", "temp", "tmp", "crash", "log", "logs", ".tmp"}
    core_dirs = {"db_storage", "business", "config", "resource", "all_users"}
    files: list[Path] = []
    for base, dirs, names in os.walk(source):
        dirs[:] = [d for d in dirs if d.lower() not in skip_names and not d.startswith(".")]
        for name in names:
            if name.endswith((".tmp", "~")) or name.startswith("~$"):
                continue
            p = Path(base) / name
            try:
                if not p.is_file():
                    continue
                rel = p.relative_to(source)
                if not include_media and not any(part in core_dirs for part in rel.parts):
                    continue
                files.append(p)
            except (OSError, ValueError):
                continue
    total = len(files)
    if on_progress:
        extra = "（含聊天图片和文件）" if include_media else "（核心记录库）"
        on_progress(f"正在打包微信记录{extra}，共 {total} 个文件…")
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
        for index, path in enumerate(files, 1):
            if stop_event is not None and stop_event.is_set():
                raise RuntimeError("已停止备份")
            try:
                arcname = path.relative_to(source).as_posix()
                zf.write(path, arcname)
            except (OSError, ValueError):
                continue
            if on_progress and (index % 100 == 0 or index == total):
                on_progress(f"正在打包… {index}/{total}")
    return archive


class BaiduPanClient:
    """Minimal Baidu Netdisk xpan uploader using a user-supplied token."""

    def __init__(self, access_token: str, remote_dir: str):
        self.token = access_token.strip()
        self.remote_dir = (remote_dir or "/华华备份/微信").strip()
        if not self.remote_dir.startswith("/"):
            self.remote_dir = "/" + self.remote_dir
        self.session = requests.Session()

    def validate(self) -> None:
        if not self.token:
            raise RuntimeError("还没有填写百度网盘 API")
        r = self.session.get(
            "https://pan.baidu.com/rest/2.0/xpan/nas",
            params={"method": "uinfo", "access_token": self.token},
            timeout=30,
        )
        if r.status_code >= 400:
            raise RuntimeError(f"百度网盘接口失败（{r.status_code}）")
        try:
            body = r.json()
        except ValueError:
            raise RuntimeError("百度网盘返回了无法解析的内容")
        errno = body.get("errno")
        if errno not in (None, 0):
            if errno in (20017, 110, 111):
                raise RuntimeError("百度网盘 API 无效或已过期，请重新填写 access_token")
            raise RuntimeError(str(body.get("show_msg") or body.get("errmsg") or body))

    def _post(self, method: str, data: dict, files=None, params: dict | None = None) -> dict:
        params = {"method": method, "access_token": self.token, **(params or {})}
        r = self.session.post(
            BAIDU_UPLOAD,
            params=params,
            data=data,
            files=files,
            timeout=(30, 600),
        )
        if r.status_code >= 400:
            raise RuntimeError(f"百度网盘接口失败（{r.status_code}）")
        try:
            body = r.json()
        except ValueError:
            raise RuntimeError("百度网盘返回了无法解析的内容")
        if body.get("errno") not in (None, 0):
            raise RuntimeError(str(body.get("errmsg") or body.get("error") or body))
        return body

    def ensure_dir(self) -> None:
        cur = ""
        for part in [x for x in self.remote_dir.split("/") if x]:
            cur += "/" + part
            try:
                self._post(
                    "create",
                    {
                        "path": cur,
                        "isdir": "1",
                        "size": "0",
                        "block_list": json.dumps([]),
                    },
                )
            except RuntimeError:
                # Existing directories return a non-zero errno; continue.
                continue

    def upload(
        self,
        local: Path,
        remote_name: str | None = None,
        on_progress: Callable[[str], None] | None = None,
    ) -> str:
        if not self.token:
            raise RuntimeError("还没有填写百度网盘 access_token")
        if not local.is_file():
            raise RuntimeError("备份文件不存在")
        name = remote_name or local.name
        remote = f"{self.remote_dir.rstrip('/')}/{name}"
        self.ensure_dir()
        size = local.stat().st_size
        if size > 4 * 1024 * 1024 * 1024:
            raise RuntimeError("备份文件超过 4 GB，百度网盘单文件接口无法稳定上传；请关闭“包含聊天媒体”后重试")
        blocks: list[str] = []
        with local.open("rb") as f:
            while True:
                chunk = f.read(BLOCK_SIZE)
                if not chunk:
                    break
                blocks.append(hashlib.md5(chunk).hexdigest())
        if on_progress:
            on_progress("正在创建百度网盘上传任务…")
        pre = self._post(
            "precreate",
            {
                "path": remote,
                "size": str(size),
                "isdir": "0",
                "autoinit": "1",
                "block_list": json.dumps(blocks),
                "rtype": "3",
            },
        )
        upload_id = pre.get("uploadid")
        if not upload_id:
            raise RuntimeError("百度网盘没有返回 uploadid")
        total = max(1, len(blocks))
        with local.open("rb") as f:
            for index in range(total):
                if on_progress:
                    on_progress(f"正在上传到百度网盘… {index + 1}/{total}")
                f.seek(index * BLOCK_SIZE)
                chunk = f.read(BLOCK_SIZE)
                self._post(
                    "superfile2",
                    {},
                    files={
                        "file": (
                            f"part{index}",
                            chunk,
                            "application/octet-stream",
                        )
                    },
                    params={
                        "uploadid": str(upload_id),
                        "path": remote,
                        "partidx": str(index),
                    },
                )
        if on_progress:
            on_progress("正在完成百度网盘文件…")
        self._post(
            "create",
            {
                "path": remote,
                "size": str(size),
                "isdir": "0",
                "uploadid": str(upload_id),
                "block_list": json.dumps(blocks),
            },
        )
        return remote
