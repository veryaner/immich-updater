"""
Upload handler module for monitoring folders and uploading/updating assets in Immich.
"""
import math
import os
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple, TYPE_CHECKING
from datetime import datetime

from immich_client import ImmichClient
from utils import compile_patterns, guess_dt_from_filename, to_iso_z, merge_time_from_source

if TYPE_CHECKING:  # pragma: no cover - type checking only
    from state_store import StateStoreManager

DEFAULT_EXTENSIONS = [
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".bmp",
    ".tiff",
    ".tif",
    ".webp",
    ".mp4",
    ".mov",
    ".avi",
    ".mkv",
    ".webm",
    ".m4v",
    ".3gp",
    ".flv",
]


def _iter_media_files(folder_path: str, extensions: Optional[List[str]] = None) -> Iterable[Path]:
    if extensions is None:
        extensions = DEFAULT_EXTENSIONS
    allowed = {ext.lower() for ext in extensions}
    root = Path(folder_path)
    if not root.exists() or not root.is_dir():
        return
    for dirpath, _, filenames in os.walk(root):
        for name in filenames:
            file_path = Path(dirpath) / name
            if file_path.suffix.lower() in allowed:
                yield file_path.resolve()


def _prepare_files_for_page(
    folder_path: str,
    state_manager: Optional["StateStoreManager"],
    page: int,
    page_size: int,
    extensions: Optional[List[str]] = None,
    force_reprocess: bool = False,
) -> Dict[str, Any]:
    folder_path = os.path.abspath(folder_path)
    store = state_manager.get_store(folder_path) if state_manager else None
    total_files = 0
    cached_skipped = 0
    pending_total = 0
    files_for_page: List[Dict[str, Any]] = []

    if store and not force_reprocess:
        known_total, pending_total = store.get_counts(folder_path)
        if pending_total > 0:
            total_files = known_total
            cached_skipped = max(known_total - pending_total, 0)
            total_pages = max(1, math.ceil(pending_total / page_size))
            current_page = max(1, min(page, total_pages))
            rows, _ = store.get_pending_page(folder_path, current_page, page_size)
            files_for_page = [
                {"path": row["path"], "size": row["size"], "mtime": row["mtime"]}
                for row in rows
            ]
            return {
                "files_for_page": files_for_page,
                "total_files": total_files,
                "pending_total": pending_total,
                "cached_skipped": cached_skipped,
                "current_page": current_page,
                "total_pages": total_pages,
                "store": store,
            }

    # Full rescan to update cache
    existing_paths: List[str] = []
    for file_path in _iter_media_files(folder_path, extensions):
        total_files += 1
        try:
            stat = file_path.stat()
            size = stat.st_size
            mtime = stat.st_mtime
        except FileNotFoundError:
            continue
        existing_paths.append(str(file_path))
        if store:
            needs_processing = store.record_file(str(file_path), size, mtime, force=force_reprocess)
            if not needs_processing:
                cached_skipped += 1
        else:
            files_for_page.append({"path": str(file_path), "size": size, "mtime": mtime})

    if store:
        store.prune_missing(folder_path, existing_paths)
        known_total, pending_total = store.get_counts(folder_path)
        total_files = max(total_files, known_total)
        cached_skipped = max(total_files - pending_total, 0)
        total_pages = max(1, math.ceil(pending_total / page_size)) if pending_total else 1
        current_page = max(1, min(page, total_pages))
        rows, _ = store.get_pending_page(folder_path, current_page, page_size)
        files_for_page = [
            {"path": row["path"], "size": row["size"], "mtime": row["mtime"]}
            for row in rows
        ]
    else:
        pending_total = len(files_for_page)
        total_pages = max(1, math.ceil(pending_total / page_size)) if pending_total else 1
        current_page = max(1, min(page, total_pages))
        start = (current_page - 1) * page_size
        end = start + page_size
        files_for_page = files_for_page[start:end]

    return {
        "files_for_page": files_for_page,
        "total_files": total_files,
        "pending_total": pending_total,
        "cached_skipped": cached_skipped,
        "current_page": current_page,
        "total_pages": total_pages if pending_total else 1,
        "store": store,
    }


def process_file_with_check_result(
    file_path: str,
    client: ImmichClient,
    exists: bool,
    asset_id: Optional[str],
    patterns: List[Tuple] = None,
    update_existing: bool = True,
    state_manager: Optional["StateStoreManager"] = None,
    checksum: Optional[str] = None,
    file_info: Optional[Dict[str, Any]] = None,
    folder_path: Optional[str] = None,
) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "file_path": file_path,
        "filename": Path(file_path).name,
        "status": "error",
        "asset_id": None,
        "upload_status": None,
        "error": None,
    }

    status = "error"
    upload_status: Optional[str] = None
    error_message: Optional[str] = None
    info_message: Optional[str] = None
    asset_id_out: Optional[str] = None

    size_hint = (file_info or {}).get("size")
    mtime_hint = (file_info or {}).get("mtime") or time.time()
    size = size_hint or 0
    mtime = mtime_hint

    try:
        file_path_obj = Path(file_path)
        if not file_path_obj.exists() or not file_path_obj.is_file():
            raise FileNotFoundError(f"File not found: {file_path}")
        stat = file_path_obj.stat()
        size = stat.st_size
        mtime = stat.st_mtime

        filename = file_path_obj.name
        file_created_iso = None
        file_modified_iso = None
        if patterns:
            guessed_dt = guess_dt_from_filename(filename, patterns)
            if guessed_dt:
                file_created_iso = to_iso_z(guessed_dt)
                file_modified_iso = file_created_iso

        if exists:
            if update_existing:
                if not asset_id:
                    existing_asset, _ = client.check_asset_exists(filename)
                    if existing_asset:
                        asset_id = existing_asset.get("id")
                if not asset_id:
                    raise RuntimeError("Asset exists but ID not available")

                if patterns and file_created_iso:
                    existing_asset, _ = client.check_asset_exists(filename)
                    if existing_asset:
                        exif = existing_asset.get("exifInfo") or {}
                        current_dt_str = None
                        if isinstance(exif, dict):
                            current_dt_str = exif.get("dateTimeOriginal")
                        if not current_dt_str:
                            current_dt_str = (
                                existing_asset.get("fileCreatedAt")
                                or existing_asset.get("localDateTime")
                                or ""
                            )
                        if current_dt_str:
                            try:
                                current_dt = datetime.fromisoformat(str(current_dt_str).replace("Z", "+00:00"))
                                guessed_dt = guess_dt_from_filename(filename, patterns)
                                if guessed_dt:
                                    guessed_dt = merge_time_from_source(guessed_dt, current_dt)
                                    file_created_iso = to_iso_z(guessed_dt)
                                    file_modified_iso = file_created_iso
                            except Exception:
                                pass

                if file_created_iso:
                    try:
                        client.update_asset_datetime(
                            asset_id,
                            date_time_original_iso=file_created_iso,
                            file_created_at_iso=file_created_iso,
                            file_modified_at_iso=file_modified_iso,
                        )
                        status = "updated"
                        asset_id_out = asset_id
                    except Exception as ex:
                        raise RuntimeError(f"Update failed: {ex}")
                else:
                    status = "skipped"
                    asset_id_out = asset_id
                    info_message = "Asset exists but no update needed"
            else:
                status = "skipped"
                asset_id_out = asset_id
                info_message = "Asset already exists"
        else:
            uploaded_asset, upload_error = client.upload_asset(
                file_path,
                file_created_at=file_created_iso,
                file_modified_at=file_modified_iso,
            )
            if upload_error:
                raise RuntimeError(upload_error)
            if not uploaded_asset:
                raise RuntimeError("Upload failed: No asset returned from server")
            asset_id_out = uploaded_asset.get("id")
            upload_status = uploaded_asset.get("status", "unknown")
            status = "uploaded"

    except Exception as ex:
        error_message = str(ex)
        status = "error"
    finally:
        if state_manager and folder_path:
            store_error = error_message if status == "error" else None
            state_manager.mark_result(folder_path, file_path, size, mtime, checksum, status, store_error)

    result["status"] = status
    result["asset_id"] = asset_id_out
    result["upload_status"] = upload_status
    if status == "error":
        result["error"] = error_message or "Unknown error"
    elif info_message:
        result["message"] = info_message

    return result


def process_folder_for_upload(
    folder_path: str,
    client: ImmichClient,
    patterns_text: str = "",
    update_existing: bool = True,
    extensions: Optional[List[str]] = None,
    bulk_check_chunk_size: int = 50,
    page: int = 1,
    page_size: int = 50,
    state_manager: Optional["StateStoreManager"] = None,
    force_reprocess: bool = False,
) -> Dict[str, Any]:
    prep = _prepare_files_for_page(
        folder_path,
        state_manager,
        page,
        page_size,
        extensions=extensions,
        force_reprocess=force_reprocess,
    )
    files_for_page = prep["files_for_page"]
    store = prep["store"]

    compiled_patterns = compile_patterns(patterns_text) if patterns_text.strip() else []
    results: Dict[str, Any] = {
        "total_files": prep["total_files"],
        "pending_total": prep["pending_total"],
        "cached_skipped": prep["cached_skipped"],
        "current_page": prep["current_page"],
        "total_pages": prep["total_pages"],
        "page_size": page_size,
        "uploaded": 0,
        "created": 0,
        "replaced": 0,
        "duplicate": 0,
        "updated": 0,
        "skipped": 0,
        "errors": 0,
        "results": [],
        "pending_remaining": prep["pending_total"],
    }

    if not files_for_page:
        return results

    file_paths = [info["path"] for info in files_for_page]
    bulk_results, checksum_map = client.check_bulk_upload_multiple(file_paths)

    for info in files_for_page:
        file_path = info["path"]
        exists, asset_id, check_error = bulk_results.get(file_path, (False, None, "No bulk result"))
        checksum = checksum_map.get(file_path)

        if state_manager and checksum:
            state_manager.set_checksum(folder_path, file_path, checksum)

        if check_error:
            error_result = {
                "file_path": file_path,
                "filename": Path(file_path).name,
                "status": "error",
                "asset_id": None,
                "upload_status": None,
                "error": f"Check existence failed: {check_error}",
            }
            results["results"].append(error_result)
            results["errors"] += 1
            if state_manager:
                stat_size = info.get("size", 0)
                stat_mtime = info.get("mtime", time.time())
                state_manager.mark_result(folder_path, file_path, stat_size, stat_mtime, checksum, "error", error_result["error"])
            continue

        file_result = process_file_with_check_result(
            file_path,
            client,
            exists=exists,
            asset_id=asset_id,
            patterns=compiled_patterns,
            update_existing=update_existing,
            state_manager=state_manager,
            checksum=checksum,
            file_info=info,
            folder_path=folder_path,
        )
        results["results"].append(file_result)

        status = file_result.get("status")
        if status == "uploaded":
            results["uploaded"] += 1
            upload_status = file_result.get("upload_status", "unknown")
            if upload_status == "created":
                results["created"] += 1
            elif upload_status == "replaced":
                results["replaced"] += 1
            elif upload_status == "duplicate":
                results["duplicate"] += 1
        elif status == "updated":
            results["updated"] += 1
        elif status == "skipped":
            results["skipped"] += 1
        elif status == "error":
            results["errors"] += 1

    if store:
        _, pending_after = store.get_counts(folder_path)
        results["pending_remaining"] = pending_after
    else:
        results["pending_remaining"] = max(results["pending_total"] - len(files_for_page) + results["errors"], 0)

    return results


def validate_folder_for_upload(
    folder_path: str,
    client: ImmichClient,
    patterns_text: str = "",
    update_existing: bool = True,
    extensions: Optional[List[str]] = None,
    bulk_check_chunk_size: int = 50,
    page: int = 1,
    page_size: int = 50,
    state_manager: Optional["StateStoreManager"] = None,
    force_reprocess: bool = False,
) -> Dict[str, Any]:
    prep = _prepare_files_for_page(
        folder_path,
        state_manager,
        page,
        page_size,
        extensions=extensions,
        force_reprocess=force_reprocess,
    )
    files_for_page = prep["files_for_page"]
    store = prep["store"]

    results: Dict[str, Any] = {
        "total_files": prep["total_files"],
        "pending_total": prep["pending_total"],
        "cached_skipped": prep["cached_skipped"],
        "current_page": prep["current_page"],
        "total_pages": prep["total_pages"],
        "page_size": page_size,
        "would_upload": 0,
        "would_update": 0,
        "would_skip": 0,
        "errors": 0,
        "file_details": [],
    }

    if not files_for_page:
        return results

    file_paths = [info["path"] for info in files_for_page]
    bulk_results, checksum_map = client.check_bulk_upload_multiple(file_paths)

    if state_manager:
        for path, checksum in checksum_map.items():
            if checksum:
                state_manager.set_checksum(folder_path, path, checksum)

    for info in files_for_page:
        file_path = info["path"]
        exists, asset_id, check_error = bulk_results.get(file_path, (False, None, "No bulk result"))
        detail = {
            "file_path": file_path,
            "filename": Path(file_path).name,
            "exists": exists,
            "asset_id": asset_id,
            "error": check_error,
        }
        if check_error:
            results["errors"] += 1
            detail["action"] = "error"
        elif exists:
            if update_existing:
                results["would_update"] += 1
                detail["action"] = "update"
            else:
                results["would_skip"] += 1
                detail["action"] = "skip"
        else:
            results["would_upload"] += 1
            detail["action"] = "upload"
        results["file_details"].append(detail)

    return results


def get_folder_stats(
    folder_path: str,
    state_manager: Optional["StateStoreManager"] = None,
    extensions: Optional[List[str]] = None,
    force_reprocess: bool = False,
) -> Dict[str, Any]:
    prep = _prepare_files_for_page(
        folder_path,
        state_manager,
        page=1,
        page_size=1,
        extensions=extensions,
        force_reprocess=force_reprocess,
    )
    return {
        "total_files": prep.get("total_files", 0),
        "pending_total": prep.get("pending_total", 0),
        "cached_skipped": prep.get("cached_skipped", 0),
    }

