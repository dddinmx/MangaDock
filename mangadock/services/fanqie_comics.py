# -*- coding: utf-8 -*-
"""Fanqie comic provider backed by the direct upstream client.

Previously this delegated everything to a private relay API (remote job ->
archive download). Since 2026-12-24 it talks to the Fanqie upstream
directly via :mod:`mangadock.services.fanqie_api` (real device registration
+ Argus/Ladon signing, ported from MangaDock-extensions) and downloads /
decrypts / packs chapters locally like the other providers.
"""
from __future__ import annotations

import os
import re
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urlparse

from mangadock.services.fanqie_api import FanqieApiError, get_client
from mangadock.services.library import (
    get_comic_directory,
    get_local_chapter_match_bases,
    is_safe_comic_name,
    is_existing_local_chapter,
    save_comic_description,
    save_comic_mapping,
)
from mangadock.services.tasks import finalize_task_status, get_task, is_task_cancel_requested, update_task
from mangadock.settings import COMIC_ROOT, COVER_ROOT
from mangadock.utils.cover_image import normalize_cover_bytes
from mangadock.utils.media import ensure_directory, sanitize_filename


FANQIE_COMIC_TASK_PREFIX = "fanqie-comic://"
FANQIE_COMIC_HOSTS = ("fanqienovel.com", "changdunovel.com")
BOOK_ID_RE = re.compile(r"\d{8,24}")


def comic_task_url(book_id: str) -> str:
    book_id = str(book_id or "").strip()
    if not BOOK_ID_RE.fullmatch(book_id):
        raise ValueError("无效的番茄漫画作品 ID")
    return f"{FANQIE_COMIC_TASK_PREFIX}{book_id}"


def is_fanqie_comic_target(value: str) -> bool:
    text = str(value or "").strip()
    if text.startswith(FANQIE_COMIC_TASK_PREFIX):
        return bool(BOOK_ID_RE.fullmatch(text[len(FANQIE_COMIC_TASK_PREFIX):]))
    if BOOK_ID_RE.fullmatch(text):
        return True
    try:
        host = (urlparse(text).hostname or "").lower()
    except ValueError:
        return False
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in FANQIE_COMIC_HOSTS)


def api_target_for(target: str) -> str:
    """剥掉内部任务前缀，得到可交给直连客户端解析的目标。

    统一入口会把用户粘贴的原始链接/ID 直接交给判定函数，其中可能已带
    ``fanqie-comic://`` 前缀（例如重放历史任务 URL），必须先剥离再解析。
    """
    text = str(target or "").strip()
    if text.startswith(FANQIE_COMIC_TASK_PREFIX):
        return text[len(FANQIE_COMIC_TASK_PREFIX):]
    return text


def load_fanqie_comic_source(target: str, client=None) -> dict:
    if not is_fanqie_comic_target(target):
        raise ValueError("请输入有效的番茄漫画链接或书籍 ID")
    data = (client or get_client()).resolve_resource(api_target_for(target), "comic")
    metadata = data.get("metadata") or {}
    chapters = data.get("chapters") or []
    book_id = str(metadata.get("book_id") or "")
    if not BOOK_ID_RE.fullmatch(book_id):
        raise ValueError("番茄 API 未返回有效作品 ID")
    if not chapters:
        raise ValueError("番茄漫画目录为空")
    normalized_chapters = []
    for index, item in enumerate(chapters, 1):
        if not isinstance(item, dict) or not str(item.get("id") or ""):
            continue
        title = str(item.get("title") or f"第{index}话")
        order = int(item.get("order") or index)
        normalized_chapters.append({
            "id": str(item["id"]),
            "item_id": str(item["id"]),
            "order": order,
            "title": title,
            "filename_base": sanitize_filename(
                str(item.get("filename_base") or f"{order:04d}_{title}")
            ),
        })
    if not normalized_chapters:
        raise ValueError("番茄漫画目录为空")
    return {
        "provider": "fanqie",
        "book_id": book_id,
        "title": sanitize_filename(str(metadata.get("title") or book_id)),
        "author": str(metadata.get("author") or "未知作者"),
        "description": str(metadata.get("description") or ""),
        "cover_url": str(metadata.get("cover_url") or ""),
        "declared_comic": bool(metadata.get("declared_comic")),
        "chapters": normalized_chapters,
        "source_url": comic_task_url(book_id),
    }


def _save_cover(comic_name: str, book_id: str, content: bytes | None = None) -> None:
    if content is None:
        content, _content_type = get_client().fetch_cover(book_id)
    if not content or len(content) > 8 * 1024 * 1024:
        raise ValueError("番茄漫画封面无效")
    os.makedirs(COVER_ROOT, exist_ok=True)
    cover_path = Path(COVER_ROOT) / f"{comic_name}.jpg"
    # 统一经封面转码写盘：源站返回 AVIF 等格式时 Pillow 直接 open 会失败，
    # 这里交给公共转换链处理（Pillow → 可选插件 → sips/ImageMagick/ffmpeg）。
    if not normalize_cover_bytes(content, str(cover_path)):
        raise ValueError("番茄漫画封面格式无法转码")
    # 超分缓存走后台线程（AI 引擎单张 7~11s），不阻塞入库/下载 worker
    try:
        from mangadock.utils.cover_enhance import request_hero_cover
        request_hero_cover(comic_name)
    except Exception:
        pass


def _persist_comic_metadata(task_id: str, folder: str, source: dict) -> None:
    save_comic_mapping(folder, source["source_url"])
    if source.get("description"):
        save_comic_description(folder, source["description"])
    try:
        _save_cover(folder, source["book_id"])
        update_task(task_id, log="封面已保存")
    except Exception as exc:
        update_task(task_id, log=f"封面下载失败，正文已正常入库：{exc}")


def _image_extension(content: bytes, content_type: str) -> str:
    if content.startswith(b"\x89PNG"):
        return ".png"
    if content.startswith(b"GIF8"):
        return ".gif"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return ".webp"
    if "png" in content_type:
        return ".png"
    if "webp" in content_type:
        return ".webp"
    if "gif" in content_type:
        return ".gif"
    return ".jpg"


def download_fanqie_chapter(source, chapter, folder, comic_format, task_id, client=None):
    """下载单个番茄章节：取图片列表 → 并发下载并解密 → 打包 CBZ/PDF。"""
    from mangadock.services.download import (
        finalize_downloaded_chapter,
        incomplete_chapter_reason,
        note_chapter_finalize,
    )

    client = client or get_client()
    save_dir = os.path.join(COMIC_ROOT, folder, chapter["filename_base"])
    ensure_directory(save_dir)
    try:
        if is_task_cancel_requested(task_id):
            return False, "任务已取消"
        encrypt_key, image_urls = client.fetch_chapter_pages(
            source["book_id"], chapter["item_id"]
        )
        if not image_urls:
            return False, f"章节 {chapter['title']} 未找到图片"

        def fetch_one(index_url):
            index, url = index_url
            content, content_type = client.download_page_image(url, encrypt_key)
            filename = f"{index:03d}{_image_extension(content, content_type)}"
            with open(os.path.join(save_dir, filename), "wb") as handle:
                handle.write(content)
            return index

        success_count = 0
        failed_count = 0
        with ThreadPoolExecutor(max_workers=5) as executor:
            futures = {
                executor.submit(fetch_one, (index, url)): index
                for index, url in enumerate(image_urls, 1)
            }
            for future in as_completed(futures):
                if is_task_cancel_requested(task_id):
                    executor.shutdown(wait=False, cancel_futures=True)
                    return False, "任务已取消"
                try:
                    future.result()
                    success_count += 1
                except Exception:
                    failed_count += 1

        incomplete_reason = incomplete_chapter_reason(success_count, len(image_urls))
        if incomplete_reason:
            return False, f"章节 {chapter['title']} 下载失败：{incomplete_reason}"
        if is_task_cancel_requested(task_id):
            return False, "任务已取消"
        success, message = finalize_downloaded_chapter(save_dir, comic_format)
        if not success:
            return False, message
        # 容忍缺页落盘的章节写 .incomplete 标记，更新时补回（与其它源一致）
        note_chapter_finalize(folder, chapter["filename_base"], failed_count)
        if failed_count:
            update_task(task_id, log=f"章节 {chapter['title']} 有 {failed_count} 张图片下载失败")
        return True, f"章节 {chapter['title']} 处理完成（{success_count}/{len(image_urls)} 张）"
    except FanqieApiError as exc:
        return False, f"章节 {chapter['title']} 下载失败：{exc}"
    except Exception as exc:
        return False, f"章节 {chapter['title']} 处理异常：{exc}"
    finally:
        shutil.rmtree(save_dir, ignore_errors=True)


def execute_fanqie_comic_task(task_id: str) -> bool:
    task = get_task(task_id)
    if not task:
        return False
    comic_lock = None
    try:
        update_task(task_id, status="running", progress_percent=1, log="正在直连番茄上游读取漫画信息")
        client = get_client()
        source = load_fanqie_comic_source(task.url, client=client)
        folder = task.comic_name if task.is_update and task.comic_name else source["title"]
        folder = sanitize_filename(folder or source["book_id"])
        if not is_safe_comic_name(folder):
            raise ValueError("漫画名称无效")
        from mangadock.services.groups import can_creator_download_comic
        if not can_creator_download_comic(folder, getattr(task, 'created_by_user_id', None)):
            raise ValueError("当前账号无权下载该漫画")
        if task.is_update:
            existing_comic_dir = get_comic_directory(folder)
            if not existing_comic_dir:
                raise ValueError(f"漫画目录不存在: {folder}")
            comic_dir = Path(existing_comic_dir)
        else:
            comic_dir = Path(COMIC_ROOT) / folder

        from mangadock.services.download import acquire_comic_write_lock
        comic_lock = acquire_comic_write_lock(folder)
        if comic_lock is None:
            update_task(
                task_id,
                status="pending",
                log="另一任务正在处理这本漫画，已退回队列等待",
            )
            return False

        update_task(task_id, comic_name=folder, url=source["source_url"], log=f"准备下载：《{source['title']}》")
        existing_match_bases = get_local_chapter_match_bases(folder)
        pending = [
            chapter for chapter in source["chapters"]
            if not is_existing_local_chapter(chapter, existing_match_bases)
        ]
        update_task(
            task_id,
            total_chapters=len(pending),
            completed_chapters=0,
            progress_percent=0,
            log=f"远端共 {len(source['chapters'])} 章，待下载 {len(pending)} 章",
        )
        comic_dir.mkdir(parents=True, exist_ok=True)
        _persist_comic_metadata(task_id, folder, source)
        if not pending:
            if is_task_cancel_requested(task_id):
                update_task(task_id, log="任务已取消")
                return False
            if not finalize_task_status(task_id, "completed", "当前漫画已是最新版本"):
                return False
            update_task(task_id, progress_percent=100)
            return True

        comic_format = 1 if int(task.comic_format or 2) == 1 else 2
        completed = 0
        failed_chapters = []
        for chapter in pending:
            if is_task_cancel_requested(task_id):
                update_task(task_id, log="任务已取消")
                return False
            update_task(task_id, log=f"开始处理章节: {chapter['title']}")
            success, message = download_fanqie_chapter(
                source, chapter, folder, comic_format, task_id, client=client
            )
            update_task(task_id, log=message)
            if not success:
                if message == "任务已取消":
                    update_task(task_id, log="任务已取消")
                    return False
                # 单章失败不再放大为整任务失败，最后汇总（与其它源一致）
                failed_chapters.append(chapter["title"])
                continue
            completed += 1
            update_task(
                task_id,
                completed_chapters=completed,
                progress_percent=int(completed / len(pending) * 100),
            )

        if is_task_cancel_requested(task_id):
            update_task(task_id, log="任务已取消")
            return False
        if failed_chapters:
            summary = ", ".join(failed_chapters[:10]) + ("…" if len(failed_chapters) > 10 else "")
            if not finalize_task_status(
                task_id, "error",
                f"任务结束：{len(pending) - len(failed_chapters)}/{len(pending)} 章成功，失败章节: {summary}",
            ):
                update_task(task_id, log="任务已取消，终态保持 cancelled")
            return False
        if not finalize_task_status(task_id, "completed", "番茄漫画已入库，可直接开始阅读"):
            update_task(task_id, log="任务已取消，终态保持 cancelled")
            return False
        update_task(
            task_id,
            completed_chapters=completed,
            total_chapters=len(pending),
            progress_percent=100,
        )
        return True
    except Exception as exc:
        if is_task_cancel_requested(task_id):
            update_task(task_id, log="任务已取消")
            return False
        finalize_task_status(task_id, "error", f"番茄漫画任务失败：{exc}")
        return False
    finally:
        if comic_lock is not None:
            from mangadock.services.download import release_comic_write_lock
            release_comic_write_lock(comic_lock)
