import os
import json
import html
import threading
import time
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional, Tuple
from urllib.parse import quote

from flask import Flask, request, Response, redirect, url_for, jsonify
from dotenv import load_dotenv

from immich_client import ImmichClient
from utils import compile_patterns, guess_dt_from_filename, to_iso_z, merge_time_from_source
from upload_handler import process_folder_for_upload, validate_folder_for_upload, get_folder_stats
from state_store import StateStoreManager
from watch_service import FolderWatchService


# ---------- .env loading ----------
def _load_env() -> Dict[str, Any]:
    loaded_from = None
    here_env = os.path.join(os.path.dirname(__file__), ".env")
    if os.path.exists(here_env):
        load_dotenv(here_env, override=False)
        loaded_from = here_env
    else:
        load_dotenv()
        loaded_from = os.getenv("_DOTENV_FILE", "auto")

    # Optional patterns: JSON array of [regex, strftime] pairs
    patterns_raw = os.getenv("FILENAME_PATTERNS_JSON", "")
    try:
        patterns_from_env = json.loads(patterns_raw) if patterns_raw else []
    except Exception:
        patterns_from_env = []

    # Upload interval in seconds (0 = disabled)
    upload_interval = os.getenv("UPLOAD_INTERVAL_SECONDS", "0")
    try:
        upload_interval = int(upload_interval)
    except (ValueError, TypeError):
        upload_interval = 0

    # Bulk check chunk size (number of files to check at once)
    bulk_check_chunk_size = os.getenv("UPLOAD_BULK_CHECK_CHUNK_SIZE", "50")
    try:
        bulk_check_chunk_size = int(bulk_check_chunk_size)
    except (ValueError, TypeError):
        bulk_check_chunk_size = 50

    # Upload page size (number of files per page)
    upload_page_size = os.getenv("UPLOAD_PAGE_SIZE", "50")
    try:
        upload_page_size = int(upload_page_size)
    except (ValueError, TypeError):
        upload_page_size = 50

    enable_watch = str(os.getenv("ENABLE_FOLDER_WATCH", "1")).strip().lower() not in ("0", "false", "no")

    dashboard_min = os.getenv("DASHBOARD_MIN_PHOTOS_PER_DAY", "100")
    try:
        dashboard_min = int(dashboard_min)
    except (ValueError, TypeError):
        dashboard_min = 100

    dashboard_max_pages = os.getenv("DASHBOARD_MAX_PAGES", "500")
    try:
        dashboard_max_pages = int(dashboard_max_pages)
    except (ValueError, TypeError):
        dashboard_max_pages = 500

    return {
        "IMMICH_BASE_URL": os.getenv("IMMICH_BASE_URL"),
        "IMMICH_API_KEY": os.getenv("IMMICH_API_KEY"),
        "IMMICH_VERIFY_SSL": os.getenv("IMMICH_VERIFY_SSL", "1"),
        "DEFAULT_TAG_NAME": os.getenv("DEFAULT_TAG_NAME", ""),
        "FILENAME_PATTERNS": patterns_from_env,  # list[[regex, fmt], ...]
        "UPLOAD_FOLDER_PATH": os.getenv("UPLOAD_FOLDER_PATH", ""),
        "UPLOAD_INTERVAL_SECONDS": upload_interval,
        "UPLOAD_BULK_CHECK_CHUNK_SIZE": bulk_check_chunk_size,
        "UPLOAD_PAGE_SIZE": upload_page_size,
        "ENABLE_FOLDER_WATCH": enable_watch,
        "DASHBOARD_MIN_PHOTOS_PER_DAY": dashboard_min,
        "DASHBOARD_MAX_PAGES": dashboard_max_pages,
        "_LOADED_FROM": loaded_from,
    }


CFG = _load_env()
app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)
CACHE_DIR = os.path.join(DATA_DIR, "cache")
STATE_MANAGER = StateStoreManager(CACHE_DIR)
FOLDER_WATCH: Optional[FolderWatchService] = None
ACTIVE_FOLDER_PATH = CFG.get("UPLOAD_FOLDER_PATH") or ""
AUTO_STATUS: Dict[str, Any] = {
    "folder": ACTIVE_FOLDER_PATH,
    "last_run": None,
    "uploaded": 0,
    "created": 0,
    "replaced": 0,
    "duplicate": 0,
    "updated": 0,
    "skipped": 0,
    "errors": 0,
    "pending_remaining": None,
    "pending_start": None,
    "total_files": None,
}


def _build_pagination_html(
    current_page: int,
    total_pages: int,
    folder_path: str,
    patterns_text: str,
    update_existing: bool,
    page_size: int,
    action: str  # "validate" or "upload"
) -> str:
    """Build pagination controls HTML."""
    if total_pages <= 1:
        return ""
    
    pagination_html = "<div style='margin: 16px 0; padding: 12px; background: #f3f4f6; border-radius: 4px;'>"
    pagination_html += "<strong>Page " + str(current_page) + " of " + str(total_pages) + "</strong>"
    pagination_html += "<div style='margin-top: 8px;'>"
    
    # Build form for pagination
    base_url = "/validate-folder" if action == "validate" else "/upload-folder"
    
    # Previous button
    if current_page > 1:
        pagination_html += (
            "<form method='POST' action='" + base_url + "' style='display: inline-block; margin-right: 8px;'>"
            "<input type='hidden' name='folder_path' value='" + html.escape(folder_path, quote=True) + "'>"
            "<input type='hidden' name='patterns' value='" + html.escape(patterns_text, quote=True) + "'>"
            "<input type='hidden' name='update_existing' value='" + ("1" if update_existing else "0") + "'>"
            "<input type='hidden' name='page_size' value='" + str(page_size) + "'>"
            "<input type='hidden' name='page' value='" + str(current_page - 1) + "'>"
            "<button type='submit' style='padding: 6px 12px;'>Previous</button>"
            "</form>"
        )
    else:
        pagination_html += "<button disabled style='padding: 6px 12px; margin-right: 8px; opacity: 0.5;'>Previous</button>"
    
    # Page number buttons (show up to 5 pages around current)
    start_page = max(1, current_page - 2)
    end_page = min(total_pages, current_page + 2)
    
    if start_page > 1:
        pagination_html += (
            "<form method='POST' action='" + base_url + "' style='display: inline-block; margin-right: 4px;'>"
            "<input type='hidden' name='folder_path' value='" + html.escape(folder_path, quote=True) + "'>"
            "<input type='hidden' name='patterns' value='" + html.escape(patterns_text, quote=True) + "'>"
            "<input type='hidden' name='update_existing' value='" + ("1" if update_existing else "0") + "'>"
            "<input type='hidden' name='page_size' value='" + str(page_size) + "'>"
            "<input type='hidden' name='page' value='1'>"
            "<button type='submit' style='padding: 6px 10px;'>1</button>"
            "</form>"
        )
        if start_page > 2:
            pagination_html += "<span style='margin: 0 4px;'>...</span>"
    
    for p in range(start_page, end_page + 1):
        if p == current_page:
            pagination_html += "<span style='padding: 6px 10px; background: #3b82f6; color: white; border-radius: 4px; margin-right: 4px;'>" + str(p) + "</span>"
        else:
            pagination_html += (
                "<form method='POST' action='" + base_url + "' style='display: inline-block; margin-right: 4px;'>"
                "<input type='hidden' name='folder_path' value='" + html.escape(folder_path, quote=True) + "'>"
                "<input type='hidden' name='patterns' value='" + html.escape(patterns_text, quote=True) + "'>"
                "<input type='hidden' name='update_existing' value='" + ("1" if update_existing else "0") + "'>"
                "<input type='hidden' name='page_size' value='" + str(page_size) + "'>"
                "<input type='hidden' name='page' value='" + str(p) + "'>"
                "<button type='submit' style='padding: 6px 10px;'>" + str(p) + "</button>"
                "</form>"
            )
    
    if end_page < total_pages:
        if end_page < total_pages - 1:
            pagination_html += "<span style='margin: 0 4px;'>...</span>"
        pagination_html += (
            "<form method='POST' action='" + base_url + "' style='display: inline-block; margin-right: 8px;'>"
            "<input type='hidden' name='folder_path' value='" + html.escape(folder_path, quote=True) + "'>"
            "<input type='hidden' name='patterns' value='" + html.escape(patterns_text, quote=True) + "'>"
            "<input type='hidden' name='update_existing' value='" + ("1" if update_existing else "0") + "'>"
            "<input type='hidden' name='page_size' value='" + str(page_size) + "'>"
            "<input type='hidden' name='page' value='" + str(total_pages) + "'>"
            "<button type='submit' style='padding: 6px 10px;'>" + str(total_pages) + "</button>"
            "</form>"
        )
    
    # Next button
    if current_page < total_pages:
        pagination_html += (
            "<form method='POST' action='" + base_url + "' style='display: inline-block;'>"
            "<input type='hidden' name='folder_path' value='" + html.escape(folder_path, quote=True) + "'>"
            "<input type='hidden' name='patterns' value='" + html.escape(patterns_text, quote=True) + "'>"
            "<input type='hidden' name='update_existing' value='" + ("1" if update_existing else "0") + "'>"
            "<input type='hidden' name='page_size' value='" + str(page_size) + "'>"
            "<input type='hidden' name='page' value='" + str(current_page + 1) + "'>"
            "<button type='submit' style='padding: 6px 12px;'>Next</button>"
            "</form>"
        )
    else:
        pagination_html += "<button disabled style='padding: 6px 12px; opacity: 0.5;'>Next</button>"
    
    pagination_html += "</div></div>"
    return pagination_html


def _ensure_folder_watch(folder_path: str) -> None:
    global FOLDER_WATCH, ACTIVE_FOLDER_PATH
    if not folder_path:
        ACTIVE_FOLDER_PATH = ACTIVE_FOLDER_PATH or ""
        return
    ACTIVE_FOLDER_PATH = os.path.abspath(folder_path)
    if not CFG.get("ENABLE_FOLDER_WATCH", True):
        return
    if not os.path.isdir(ACTIVE_FOLDER_PATH):
        print(f"[FOLDER-WATCH] Skipping: path does not exist (e.g. not mounted in Docker): {ACTIVE_FOLDER_PATH}")
        return
    STATE_MANAGER.get_store(ACTIVE_FOLDER_PATH)
    service = FOLDER_WATCH
    if service is None:
        service = FolderWatchService(ACTIVE_FOLDER_PATH, STATE_MANAGER)
        FOLDER_WATCH = service
    if getattr(service, "is_available", False):
        service.restart(ACTIVE_FOLDER_PATH)
    AUTO_STATUS["folder"] = ACTIVE_FOLDER_PATH


if CFG.get("ENABLE_FOLDER_WATCH", True) and ACTIVE_FOLDER_PATH:
    _ensure_folder_watch(ACTIVE_FOLDER_PATH)
    stats = get_folder_stats(ACTIVE_FOLDER_PATH, STATE_MANAGER)
    AUTO_STATUS.update({
        "folder": ACTIVE_FOLDER_PATH,
        "pending_remaining": stats.get("pending_total"),
        "pending_start": stats.get("pending_total"),
        "total_files": stats.get("total_files"),
    })


def _drain_folder_chunks(
    folder_path: str,
    client: ImmichClient,
    patterns_text: str,
    bulk_check_chunk_size: int,
    page_size: int,
    update_existing: bool,
    force_reprocess: bool,
) -> Dict[str, int]:
    aggregate = {
        "uploaded": 0,
        "created": 0,
        "replaced": 0,
        "duplicate": 0,
        "updated": 0,
        "skipped": 0,
        "errors": 0,
        "pending_remaining": None,
        "pending_start": None,
        "total_files": None,
    }
    prev_pending = None
    loops = 0

    while True:
        results = process_folder_for_upload(
            folder_path,
            client,
            patterns_text=patterns_text,
            update_existing=update_existing,
            bulk_check_chunk_size=bulk_check_chunk_size,
            page=1,
            page_size=page_size,
            state_manager=STATE_MANAGER,
            force_reprocess=force_reprocess if loops == 0 else False,
        )
        loops += 1

        if aggregate["total_files"] is None:
            aggregate["total_files"] = results.get("total_files")
        if aggregate["pending_start"] is None:
            aggregate["pending_start"] = results.get("pending_total")

        aggregate["uploaded"] += results.get("uploaded", 0)
        aggregate["created"] += results.get("created", 0)
        aggregate["replaced"] += results.get("replaced", 0)
        aggregate["duplicate"] += results.get("duplicate", 0)
        aggregate["updated"] += results.get("updated", 0)
        aggregate["skipped"] += results.get("skipped", 0)
        aggregate["errors"] += results.get("errors", 0)
        aggregate["pending_remaining"] = results.get("pending_remaining")

        pending_remaining = results.get("pending_remaining")
        if not results.get("results"):
            break
        if pending_remaining is None or pending_remaining <= 0:
            break
        if prev_pending is not None and pending_remaining >= prev_pending:
            break
        prev_pending = pending_remaining
        time.sleep(0.05)

    if aggregate["pending_start"] is None:
        aggregate["pending_start"] = aggregate["pending_remaining"]
    return aggregate


def mk_client() -> ImmichClient:
    base_url = CFG.get("IMMICH_BASE_URL") or ""
    api_key = CFG.get("IMMICH_API_KEY") or ""
    verify_ssl = str(CFG.get("IMMICH_VERIFY_SSL", "1")).strip() not in ("0", "false", "False")
    return ImmichClient(base_url=base_url, api_key=api_key, verify_ssl=verify_ssl)


def _parse_calendar_day_range(day_raw: str) -> Optional[Tuple[str, str]]:
    """Return (takenAfter, takenBefore) ISO UTC for that calendar day, or None if invalid."""
    s = (day_raw or "").strip()
    if not s:
        return None
    try:
        d = datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None
    start = datetime(d.year, d.month, d.day, tzinfo=timezone.utc)
    end = start.replace(hour=23, minute=59, second=59, microsecond=999000)
    return (
        start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        end.strftime("%Y-%m-%dT%H:%M:%S.999Z"),
    )


def _asset_day_key(a: Dict[str, Any]) -> Optional[str]:
    """UTC calendar date YYYY-MM-DD from EXIF / file times."""
    exif = a.get("exifInfo") or {}
    dt_str = None
    if isinstance(exif, dict):
        dto = exif.get("dateTimeOriginal")
        if dto:
            dt_str = dto if isinstance(dto, str) else str(dto)
    if not dt_str:
        ldt = a.get("localDateTime")
        if ldt:
            dt_str = ldt if isinstance(ldt, str) else str(ldt)
    if not dt_str:
        fc = a.get("fileCreatedAt")
        if fc:
            dt_str = fc if isinstance(fc, str) else str(fc)
    if not dt_str:
        return None
    try:
        dt = datetime.fromisoformat(str(dt_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%d")
    except Exception:
        return None


def _aggregate_days_global(
    client: ImmichClient,
    max_pages: int,
    page_size: int = 1000,
) -> Tuple[Dict[str, int], bool]:
    counts: Dict[str, int] = {}
    truncated = False
    for page in range(1, max_pages + 1):
        assets, _ = client.search_assets(page=page, size=page_size)
        if not assets:
            break
        for a in assets:
            dk = _asset_day_key(a)
            if dk:
                counts[dk] = counts.get(dk, 0) + 1
        if len(assets) < page_size:
            break
        if page == max_pages:
            truncated = True
    return counts, truncated


def _collect_asset_ids_for_global_day(
    client: ImmichClient,
    day_yyyy_mm_dd: str,
    max_pages: int,
    page_size: int = 1000,
) -> Tuple[List[str], bool]:
    """All asset IDs whose calendar day (UTC) matches, using paginated global search."""
    want = day_yyyy_mm_dd.strip()[:10]
    dr = _parse_calendar_day_range(want)
    if not dr:
        return [], False
    taken_after, taken_before = dr
    ids: List[str] = []
    truncated = False
    for page in range(1, max_pages + 1):
        assets, _ = client.search_assets(
            page=page,
            size=page_size,
            taken_after=taken_after,
            taken_before=taken_before,
        )
        if not assets:
            break
        for a in assets:
            if _asset_day_key(a) == want:
                aid = a.get("id")
                if aid:
                    ids.append(str(aid))
        if len(assets) < page_size:
            break
        if page == max_pages:
            truncated = True
    return ids, truncated


def _build_dashboard_days_inner_html(
    client: ImmichClient,
    min_day_count: int,
    max_pages: int,
    file_contains: str,
    limit: int,
    patterns_text: str,
) -> str:
    day_counts, dash_truncated = _aggregate_days_global(client, max_pages)
    hot_days = sorted(
        [(d, c) for d, c in day_counts.items() if c > min_day_count],
        key=lambda x: (-x[1], x[0]),
    )
    if not hot_days:
        cap_note = (
            " There may be more data on the server: increase <code>DASHBOARD_MAX_PAGES</code> in .env."
            if dash_truncated
            else ""
        )
        if not day_counts:
            return "<p class='muted'>No photos found or date metadata could not be read.</p>"
        return "<p class='muted'>No day exceeds " + str(min_day_count) + " photos." + cap_note + "</p>"

    per_col = 18
    col_parts: List[str] = []
    for start in range(0, len(hot_days), per_col):
        chunk = hot_days[start:start + per_col]
        rows: List[str] = []
        for dkey, cnt in chunk:
            link_qs = (
                "tag="
                + "&day=" + quote(dkey, safe="")
                + "&file=" + quote(file_contains, safe="")
                + "&limit=" + str(limit)
                + "&min_day=" + str(min_day_count)
                + "&patterns=" + quote(patterns_text, safe="")
                + "&filter=0"
            )
            rows.append(
                "<tr><td class='mono'>" + html.escape(dkey) + "</td>"
                "<td class='right'><strong>" + str(cnt) + "</strong></td>"
                "<td class='action-links'><a href='/ui/search?" + link_qs + "' onclick='markDashPreserve();'>Filter this day</a>"
                " · <a href='#' onclick='return tagDay(" + json.dumps(dkey) + ");'>Tag day</a></td></tr>"
            )
        col_parts.append(
            "<div class='dashboard-col'><table><thead><tr><th>Day (UTC)</th><th class='right'>Count</th><th>Actions</th>"
            "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
        )
    return "<div class='dashboard-columns'>" + "".join(col_parts) + "</div>"


def _build_dashboard_days_block_html(
    client: ImmichClient,
    min_day_count: int,
    max_pages: int,
    file_contains: str,
    limit: int,
    patterns_text: str,
) -> str:
    return (
        "<div class='dashboard-scroll'>"
        + _build_dashboard_days_inner_html(
            client, min_day_count, max_pages, file_contains, limit, patterns_text
        )
        + "</div>"
    )


# ---------- tiny HTML helpers ----------
def _page(body: str, title: str = "Immich Updater") -> str:
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='color-scheme' content='dark'>"
        "<title>" + html.escape(title) + "</title>"
        "<style>"
        ":root{--bg:#0d1117;--surface:#161b22;--border:#30363d;--text:#e6edf3;--muted:#8b949e;"
        "--accent:#58a6ff;--accent-dim:#388bfd66;--good:#3fb950;--warn:#d29922;}"
        "body{font-family:ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,Arial;margin:0;padding:20px;"
        "background:var(--bg);color:var(--text);line-height:1.5;}"
        ".app-header{margin-bottom:20px;padding-bottom:16px;border-bottom:1px solid var(--border);}"
        ".app-header h1{margin:0 0 8px 0;font-size:1.75rem;font-weight:650;letter-spacing:-0.02em;}"
        ".nav-links a{color:var(--accent);text-decoration:none;margin-right:12px;}"
        ".nav-links a:hover{text-decoration:underline;}"
        ".meta{font-size:14px;margin:12px 0;}"
        ".bar{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:12px;}"
        "input[type=text],input[type=number],input[type=date],textarea{padding:8px 10px;border-radius:6px;"
        "border:1px solid var(--border);background:var(--surface);color:var(--text);}"
        "button{padding:8px 14px;cursor:pointer;border-radius:6px;border:1px solid var(--border);"
        "background:var(--surface);color:var(--text);}"
        "button:hover{background:#21262d;border-color:var(--muted);}"
        "table{border-collapse:collapse;width:100%;margin-top:14px;font-size:14px;}"
        "th,td{border:1px solid var(--border);padding:10px;}"
        "th{background:var(--surface);text-align:left;font-weight:600;}"
        "tr:hover td{background:#1c2128;}"
        ".dashboard-section{margin:24px 0;padding:16px;background:var(--surface);border-radius:8px;border:1px solid var(--border);}"
        ".dashboard-section h2{margin:0 0 8px 0;font-size:1.1rem;}"
        ".dashboard-hint{font-size:13px;color:var(--muted);margin:0 0 12px 0;}"
        ".split-layout{display:flex;gap:16px;align-items:flex-start;}"
        ".left-pane{flex:0 0 42%;min-width:360px;}"
        ".right-pane{flex:1 1 58%;min-width:420px;}"
        ".panel{padding:16px;background:var(--surface);border-radius:8px;border:1px solid var(--border);}"
        ".panel h2{margin:0 0 8px 0;font-size:1.1rem;}"
        ".results-table-wrap{max-height:640px;overflow:auto;border:1px solid var(--border);border-radius:8px;}"
        ".dashboard-scroll{max-height:460px;overflow:auto;border:1px solid var(--border);border-radius:8px;padding:10px;background:var(--bg);}"
        ".dashboard-loading{display:flex;align-items:center;gap:12px;padding:28px 16px;color:var(--muted);justify-content:center;}"
        ".spin{width:20px;height:20px;border:2px solid var(--border);border-top-color:var(--accent);border-radius:50%;"
        "animation:dashspin .75s linear infinite;flex-shrink:0;}"
        "@keyframes dashspin{to{transform:rotate(360deg)}}"
        ".dashboard-columns{display:flex;gap:12px;align-items:flex-start;min-width:max-content;}"
        ".dashboard-col{min-width:340px;}"
        ".dashboard-col table{margin-top:0;font-size:13px;}"
        ".dashboard-toolbar{display:flex;flex-wrap:wrap;gap:12px;align-items:flex-end;margin-bottom:12px;padding-bottom:12px;border-bottom:1px solid var(--border);}"
        ".dashboard-active-day{font-size:13px;margin:0 0 10px 0;color:var(--muted);}"
        ".results-head{display:flex;flex-wrap:wrap;align-items:flex-end;justify-content:space-between;gap:12px;margin-bottom:10px;}"
        ".results-head h2{margin:0;}"
        ".action-links a{margin-right:10px;}"
        ".field-md{width:11rem;}"
        ".field-sm{width:6rem;}"
        ".notice{margin:10px 0 14px 0;padding:10px 12px;border-radius:8px;border:1px solid var(--border);font-size:13px;}"
        ".notice-success{background:#0f2d1f;border-color:#1f6f43;color:#b7f7cf;}"
        ".notice-error{background:#34161d;border-color:#7f1d1d;color:#fecaca;}"
        ".notice-info{background:#132236;border-color:#1e3a5f;color:#bfdbfe;}"
        "@media (max-width: 1200px){.split-layout{flex-direction:column;}.left-pane,.right-pane{min-width:0;flex:1 1 auto;}}"
        ".muted{color:var(--muted)}"
        ".mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:13px;}"
        ".right{text-align:right}.good{color:var(--good)}"
        ".warn{color:var(--warn)}"
        "details summary{cursor:pointer;color:var(--accent);}"
        "pre.mono{background:var(--bg);padding:12px;border-radius:6px;overflow:auto;border:1px solid var(--border);}"
        "label{color:var(--muted);font-size:13px;}"
        "</style></head><body>"
        + body +
        "</body></html>"
    )


def _asset_row(a: Dict[str, Any], guessed_iso: Optional[str]) -> str:
    asset_id = html.escape(a.get("id", ""))
    fname = html.escape(a.get("originalFileName", ""))
    exif = a.get("exifInfo") or {}
    current_iso = None
    if isinstance(exif, dict):
        dto = exif.get("dateTimeOriginal")
        if dto:
            current_iso = dto if isinstance(dto, str) else str(dto)
    if not current_iso:
        current_iso = a.get("fileCreatedAt") or a.get("localDateTime") or ""
    current_iso = html.escape(current_iso or "")

    guessed_cell = "<span class='muted'>-</span>"
    if guessed_iso:
        guessed_cell = "<span class='good'>" + html.escape(guessed_iso) + "</span>"

    return (
        "<tr>"
        "<td class='mono'>" + asset_id + "</td>"
        "<td>" + fname + "</td>"
        "<td class='mono'>" + current_iso + "</td>"
        "<td class='mono'>" + guessed_cell + "</td>"
        "</tr>"
    )


# ---------- routes ----------
@app.get("/health")
def health() -> Response:
    return Response("OK", status=200)


@app.get("/")
def root() -> Response:
    return redirect(url_for("ui_search"))


@app.get("/whoami")
def whoami() -> Response:
    client = mk_client()
    info = client.whoami()
    payload = {
        "env": {"loaded_from": CFG.get("_LOADED_FROM"), "base_url": CFG.get("IMMICH_BASE_URL")},
        "whoami": info,
    }
    return app.response_class(response=json.dumps(payload, indent=2), status=200, mimetype="application/json")


@app.get("/ui/search")
def ui_search() -> Response:
    if "tag" in request.args:
        tag_name = (request.args.get("tag") or "").strip()
    else:
        tag_name = (CFG.get("DEFAULT_TAG_NAME") or "").strip()
    file_contains = (request.args.get("file") or "").strip()
    limit = int(request.args.get("limit") or "200")
    day_input = (request.args.get("day") or "").strip()
    min_day_raw = (request.args.get("min_day") or "").strip()
    if min_day_raw:
        try:
            min_day_count = max(1, int(min_day_raw))
        except (ValueError, TypeError):
            min_day_count = int(CFG.get("DASHBOARD_MIN_PHOTOS_PER_DAY", 100))
    else:
        min_day_count = int(CFG.get("DASHBOARD_MIN_PHOTOS_PER_DAY", 100))

    patterns_text = request.args.get("patterns", "")
    if not patterns_text:
        env_lines = []
        for pair in (CFG.get("FILENAME_PATTERNS") or []):
            if isinstance(pair, (list, tuple)) and pair:
                regex = str(pair[0])
                if len(pair) > 1 and pair[1]:
                    regex += f"::fmt={pair[1]}"
                env_lines.append(regex)
        patterns_text = "\n".join(env_lines)
    filter_flag = (request.args.get("filter") or "0") == "1"
    notice_text = (request.args.get("notice") or "").strip()
    notice_level = (request.args.get("notice_level") or "info").strip().lower()

    day_range = _parse_calendar_day_range(day_input) if day_input else None
    day_error = ""
    if day_input and day_range is None:
        day_error = "Invalid day: use YYYY-MM-DD (no default value)."

    taken_after: Optional[str] = None
    taken_before: Optional[str] = None
    if day_range:
        taken_after, taken_before = day_range

    if not CFG.get("IMMICH_BASE_URL") or not CFG.get("IMMICH_API_KEY"):
        body = (
            "<header class='app-header'><h1>Immich Updater</h1>"
            "<nav class='nav-links'><a href='/ui/search'>Search</a> · <a href='/ui/upload'>Upload</a></nav></header>"
            "<p class='muted'>Loaded from: <span class='mono'>" + html.escape(str(CFG.get('_LOADED_FROM'))) + "</span></p>"
            "<p><strong>Missing configuration.</strong> Set <code>IMMICH_BASE_URL</code> and <code>IMMICH_API_KEY</code> in .env</p>"
        )
        return Response(_page(body), status=200)

    client = mk_client()

    tag_uuid = ""
    if tag_name:
        tag_uuid = client.get_tag_id_by_name(tag_name) or ""

    assets: List[Dict[str, Any]] = []
    debug_payload: Dict[str, Any] = {}
    if not day_input or day_range:
        if tag_name:
            if tag_uuid:
                assets, debug_payload = client.search_assets_by_tag(
                    tag_id=tag_uuid,
                    page=1,
                    size=limit,
                    filename_contains=file_contains or None,
                    taken_after=taken_after,
                    taken_before=taken_before,
                )
            else:
                debug_payload = {"warning": f"Tag '{tag_name}' not found"}
        else:
            assets, debug_payload = client.search_assets(
                page=1,
                size=limit,
                taken_after=taken_after,
                taken_before=taken_before,
            )

    if file_contains:
        fc_lower = file_contains.lower()
        assets = [a for a in assets if fc_lower in (a.get("originalFileName") or "").lower()]

    if day_range and day_input:
        want_day = day_input[:10]
        assets = [a for a in assets if _asset_day_key(a) == want_day]

    compiled = compile_patterns(patterns_text) if patterns_text.strip() else []

    visible_assets: List[Dict[str, Any]] = []
    for a in assets:
        fname = a.get("originalFileName", "") or ""
        guessed = guess_dt_from_filename(fname, compiled) if compiled else None

        if guessed:
            exif = a.get("exifInfo") or {}
            current_dt_str = None
            if isinstance(exif, dict):
                current_dt_str = exif.get("dateTimeOriginal")
            if not current_dt_str:
                current_dt_str = a.get("fileCreatedAt") or a.get("localDateTime") or ""

            current_dt = None
            if current_dt_str:
                try:
                    current_dt = datetime.fromisoformat(str(current_dt_str).replace("Z", "+00:00"))
                except Exception:
                    pass

            if current_dt:
                guessed = merge_time_from_source(guessed, current_dt)

        a["_guessed_iso"] = to_iso_z(guessed) if guessed else None
        if not filter_flag:
            visible_assets.append(a)
        else:
            if a["_guessed_iso"]:
                visible_assets.append(a)

    count_visible = len(visible_assets)

    tag_esc = html.escape(tag_name, quote=True)
    file_esc = html.escape(file_contains, quote=True)
    day_esc = html.escape(day_input, quote=True)
    min_day_esc = html.escape(str(min_day_count), quote=True)
    ptxt_hidden = html.escape(patterns_text or "", quote=True)
    filter_val = "1" if filter_flag else "0"

    max_pages = int(CFG.get("DASHBOARD_MAX_PAGES", 500))
    inline_dashboard = (request.args.get("inline_dashboard") or "").strip() == "1"
    if inline_dashboard:
        dashboard_content_html = _build_dashboard_days_block_html(
            client, min_day_count, max_pages, file_contains, limit, patterns_text
        )
        dashboard_async_script = ""
    else:
        dashboard_content_html = (
            "<div id='dashboard-days-mount' class='dashboard-scroll' style='min-height:72px;'>"
            "<div class='dashboard-loading' id='dashboard-days-loading'>"
            "<span class='spin' aria-hidden='true'></span><span>Loading days…</span></div></div>"
        )
        dashboard_async_script = (
            "<noscript><p class='muted'><a href='/ui/search?"
            + html.escape(
                "tag=" + quote(tag_name, safe="")
                + "&file=" + quote(file_contains, safe="")
                + "&day=" + quote(day_input, safe="")
                + "&limit=" + str(limit)
                + "&min_day=" + str(min_day_count)
                + "&patterns=" + quote(patterns_text, safe="")
                + "&filter=" + filter_val
                + "&inline_dashboard=1",
                quote=True,
            )
            + "'>Load days table</a> (requires JavaScript for the default fast page).</p></noscript>"
        )

    dashboard_script = (
        "<script>"
        "function syncMinDay(){"
        "var src=document.getElementById('dashboard_min_day_input');"
        "if(!src)return;"
        "var v=src.value;"
        "document.querySelectorAll('input.min-day-sync').forEach(function(el){el.value=v;});"
        "}"
        "function syncCarryFields(){"
        "syncMinDay();"
        "var ta=document.querySelector('form.search-main-form textarea[name=\\\"patterns\\\"]');"
        "if(!ta)return;"
        "var pv=ta.value;"
        "document.querySelectorAll('input.carry-patterns').forEach(function(el){el.value=pv;});"
        "}"
        "function markDashPreserve(){"
        "try{"
        "var m=document.getElementById('dashboard-days-mount');"
        "if(m&&m.innerHTML)sessionStorage.setItem('immich_dash_html',m.innerHTML);"
        "sessionStorage.setItem('immich_dash_skip','1');"
        "}catch(e){}"
        "}"
        "function tagDay(d){"
        "syncCarryFields();"
        "var inp=document.getElementById('dashboard_tag_for_day');"
        "if(!inp||!inp.value.trim()){alert('Enter a tag name in \"Tag name for \\u201cTag day\\u201d links\" in the left panel.');return false;}"
        "if(!confirm('Tag all photos on '+d+' with tag \"'+inp.value.trim()+'\"?'))return false;"
        "document.getElementById('tagDayFormDay').value=d;"
        "document.getElementById('tagDayFormTag').value=inp.value.trim();"
        "document.getElementById('tagDayForm').submit();"
        "return false;"
        "}"
    )
    if not inline_dashboard:
        dashboard_script += (
            "function loadDashboardDays(){"
            "var mount=document.getElementById('dashboard-days-mount');"
            "if(!mount)return;"
            "mount.innerHTML=\"<div class='dashboard-loading' id='dashboard-days-loading'>"
            "<span class='spin' aria-hidden='true'></span><span>Loading days…</span></div>\";"
            "var tag=(document.querySelector('form.search-main-form input[name=\\\"tag\\\"]')||{}).value||'';"
            "var file=(document.querySelector('form.search-main-form input[name=\\\"file\\\"]')||{}).value||'';"
            "var minEl=document.getElementById('dashboard_min_day_input');"
            "var minDay=minEl?parseInt(minEl.value,10)||0:100;"
            "var limEl=document.querySelector('.right-pane input[name=\\\"limit\\\"]');"
            "var lim=limEl?parseInt(limEl.value,10)||500:500;"
            "var filEl=document.querySelector('form.search-main-form input[name=\\\"filter\\\"]');"
            "var flt=filEl?filEl.value:'0';"
            "var ta=document.querySelector('form.search-main-form textarea[name=\\\"patterns\\\"]');"
            "var pat=ta?ta.value:'';"
            "fetch('/api/dashboard-days',{method:'POST',headers:{'Content-Type':'application/json'},"
            "body:JSON.stringify({tag:tag,file:file,min_day:minDay,limit:lim,filter:flt,patterns:pat})})"
            ".then(function(r){return r.json();})"
            ".then(function(data){"
            "if(data.ok){mount.innerHTML=data.html;try{sessionStorage.setItem('immich_dash_html',data.html);}catch(e){}}"
            "else{mount.innerHTML=\"<p class='warn'>\"+(data.error||'Load failed')+\"</p>\";}"
            "})"
            ".catch(function(){mount.innerHTML=\"<p class='warn'>Failed to load days.</p>\";});"
            "}"
            "document.addEventListener('DOMContentLoaded',function(){"
            "syncCarryFields();"
            "var md=document.getElementById('dashboard_min_day_input');"
            "if(md)md.addEventListener('input',syncMinDay);"
            "var mount=document.getElementById('dashboard-days-mount');"
            "var params=new URLSearchParams(window.location.search);"
            "if(params.has('notice')){"
            "try{sessionStorage.removeItem('immich_dash_skip');}catch(e){}"
            "loadDashboardDays();"
            "}else if(sessionStorage.getItem('immich_dash_skip')==='1'){"
            "try{"
            "sessionStorage.removeItem('immich_dash_skip');"
            "var h=sessionStorage.getItem('immich_dash_html');"
            "if(h&&mount){mount.innerHTML=h;}else{loadDashboardDays();}"
            "}catch(e){loadDashboardDays();}"
            "}else{"
            "loadDashboardDays();"
            "}"
            "var b=document.getElementById('btn-refresh-dashboard');"
            "if(b)b.addEventListener('click',loadDashboardDays);"
            "});"
        )
    else:
        dashboard_script += "document.addEventListener('DOMContentLoaded',function(){syncCarryFields();var md=document.getElementById('dashboard_min_day_input');if(md)md.addEventListener('input',syncMinDay);});"
    dashboard_script += "</script>"

    day_warn = ("<p class='warn'>" + html.escape(day_error) + "</p>") if day_error else ""
    if notice_text:
        level_class = "notice-info"
        if notice_level == "success":
            level_class = "notice-success"
        elif notice_level == "error":
            level_class = "notice-error"
        notice_html = "<div class='notice " + level_class + "'>" + html.escape(notice_text) + "</div>"
    else:
        notice_html = ""

    clear_day_href = (
        "/ui/search?tag=" + quote(tag_name, safe="")
        + "&file=" + quote(file_contains, safe="")
        + "&limit=" + str(limit)
        + "&min_day=" + str(min_day_count)
        + "&patterns=" + quote(patterns_text, safe="")
        + "&filter=" + filter_val
    )
    active_day_line = (
        "<p class='dashboard-active-day'>Active day filter (search results): <strong class='mono'>"
        + (html.escape(day_input[:10]) if day_input else "— none —")
        + "</strong>"
        + (
            " · <a href='" + html.escape(clear_day_href, quote=True) + "' onclick='markDashPreserve();'>Clear day</a>"
            if day_input
            else ""
        )
        + "</p>"
    )
    dashboard_section = (
        "<section class='panel'>"
        "<h2>Days with many photos (global)</h2>"
        "<div class='dashboard-toolbar'>"
        "<div><label>Photos/day threshold</label><br>"
        "<input class='field-sm' type='number' id='dashboard_min_day_input' min='1' max='100000' value='" + min_day_esc + "' "
        "title='Used for this heatmap only. Click Refresh days after changing.'></div>"
        + (
            "<button type='button' class='bar' style='margin:0;align-self:flex-end;' id='btn-refresh-dashboard'>Refresh days</button>"
            if not inline_dashboard
            else ""
        )
        + "</div>"
        "<div style='margin-bottom:12px;'><label>Tag name for “Tag day” links</label><br>"
        "<input class='field-md' type='text' id='dashboard_tag_for_day' value='" + tag_esc + "' placeholder='e.g. toupdate'></div>"
        "<p class='dashboard-hint'>Days with <strong>more than</strong> the threshold above (independent of search tag), "
        "using EXIF/file date in UTC. Default comes from <code>DASHBOARD_MIN_PHOTOS_PER_DAY</code> in .env. "
        "Use <strong>Filter this day</strong> in the table to load that day into search results.</p>"
        + dashboard_content_html
        + dashboard_async_script +
        "<form id='tagDayForm' method='POST' action='/tag-day' style='display:none;'>"
        "<input type='hidden' name='day' id='tagDayFormDay' value=''>"
        "<input type='hidden' name='tag_to_apply' id='tagDayFormTag' value=''>"
        "<input type='hidden' name='tag' value='" + tag_esc + "'>"
        "<input type='hidden' name='file' value='" + file_esc + "'>"
        "<input type='hidden' name='min_day' class='min-day-sync' value='" + min_day_esc + "'>"
        "<input type='hidden' name='limit' value='" + str(limit) + "'>"
        "<input type='hidden' name='patterns' class='carry-patterns' value='" + ptxt_hidden + "'>"
        "<input type='hidden' name='filter' value='" + filter_val + "'>"
        "</form>"
        + dashboard_script +
        "</section>"
    )

    ptxt_area = html.escape(patterns_text or "", quote=False)
    patterns_block = (
        "<details style='margin-top:12px;'><summary>Search payload (debug)</summary>"
        "<pre class='mono'>" + html.escape(json.dumps(debug_payload, indent=2)) + "</pre>"
        "</details>"
        "<p style='margin:12px 0 6px 0;'>Patterns (regex, one per line):</p>"
        "<textarea name='patterns' rows='5' style='width:100%;max-width:52rem;box-sizing:border-box;'>" + ptxt_area + "</textarea>"
        "<div class='bar' style='margin-top:8px;align-items:center;'>"
        "<button type='submit' name='filter' value='1'>Filter</button>"
        "<button type='submit' name='filter' value='0'>Clear pattern filter</button>"
        "</div>"
    )

    rows = []
    for a in visible_assets:
        rows.append(_asset_row(a, a.get("_guessed_iso")))
    if not rows:
        rows.append("<tr><td colspan='4' class='muted'>No results.</td></tr>")

    table_html = (
        "<table><thead><tr>"
        "<th>ID</th><th>Filename</th><th>Current datetime</th><th>Guessed datetime</th>"
        "</tr></thead><tbody>"
        + "".join(rows) +
        "</tbody></table>"
    )

    header_block = (
        "<header class='app-header'>"
        "<h1>Immich Updater</h1>"
        "<nav class='nav-links'><a href='/ui/search'>Search</a> · <a href='/ui/upload'>Upload</a></nav>"
        "</header>"
    )

    meta_info = (
        "<p class='meta muted'>URL: <span class='mono'>" + html.escape(str(CFG.get("IMMICH_BASE_URL"))) + "</span>"
        " · Tag UUID: <span class='mono'>" + html.escape(tag_uuid or "—") + "</span>"
        " · Config: <span class='mono'>" + html.escape(str(CFG.get("_LOADED_FROM"))) + "</span></p>"
        + day_warn +
        "<p><strong>" + str(count_visible) + "</strong> item(s) in table.</p>"
    )

    search_main_form = (
        "<form method='GET' action='/ui/search' class='search-main-form' "
        "style='margin-bottom:12px;' onsubmit='syncCarryFields();markDashPreserve();'>"
        "<div class='bar' style='align-items:flex-end;flex-wrap:wrap;gap:12px;margin-bottom:4px;'>"
        "<div><label>Tag (optional)</label><br>"
        "<input class='field-md' type='text' name='tag' value='" + tag_esc + "' placeholder='empty = all assets'></div>"
        "<div><label>File contains</label><br>"
        "<input class='field-md' type='text' name='file' value='" + file_esc + "' placeholder='substring'></div>"
        "<div><label>Day (YYYY-MM-DD)</label><br>"
        "<input class='field-md' type='text' name='day' value='" + day_esc + "' placeholder='empty = all days' autocomplete='off'></div>"
        "<div><label>Result limit</label><br>"
        "<input class='field-sm' type='number' name='limit' min='1' max='5000' value='" + str(limit) + "'></div>"
        "<input type='hidden' name='min_day' class='min-day-sync' value='" + min_day_esc + "'>"
        "<input type='hidden' name='filter' value='" + filter_val + "'>"
        "<div style='align-self:flex-end;'><button type='submit'>Search</button></div>"
        "</div>"
        + patterns_block +
        "</form>"
        "<form method='POST' action='/update-all' style='margin:0 0 12px 0;display:flex;gap:12px;align-items:flex-end;flex-wrap:wrap;' "
        "onsubmit='syncCarryFields(); return confirm(\"Update ALL visible assets?\");'>"
        "<input type='hidden' name='tag' value='" + tag_esc + "'>"
        "<input type='hidden' name='file' value='" + file_esc + "'>"
        "<input type='hidden' name='day' value='" + day_esc + "'>"
        "<input type='hidden' name='min_day' class='min-day-sync' value='" + min_day_esc + "'>"
        "<input type='hidden' name='limit' value='" + str(limit) + "'>"
        "<input type='hidden' name='patterns' class='carry-patterns' value='" + ptxt_hidden + "'>"
        "<input type='hidden' name='filter' value='" + filter_val + "'>"
        "<button type='submit'>Update ALL (" + str(count_visible) + ")</button>"
        "</form>"
    )
    results_section = (
        "<section class='panel'>"
        "<div class='results-head'>"
        "<h2>Search results</h2>"
        "</div>"
        + active_day_line +
        search_main_form +
        meta_info +
        "<div class='results-table-wrap'>" + table_html + "</div>"
        "</section>"
    )

    body = (
        header_block
        + notice_html
        + "<div class='split-layout'>"
        + "<div class='left-pane'>" + dashboard_section + "</div>"
        + "<div class='right-pane'>" + results_section + "</div>"
        + "</div>"
    )
    return Response(_page(body), status=200)


@app.post("/api/dashboard-days")
def api_dashboard_days() -> Any:
    if not CFG.get("IMMICH_BASE_URL") or not CFG.get("IMMICH_API_KEY"):
        return jsonify(ok=False, error="Missing IMMICH_BASE_URL or IMMICH_API_KEY"), 200
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        payload = {}
    try:
        min_day = int(payload.get("min_day") or CFG.get("DASHBOARD_MIN_PHOTOS_PER_DAY", 100))
    except (ValueError, TypeError):
        min_day = int(CFG.get("DASHBOARD_MIN_PHOTOS_PER_DAY", 100))
    min_day = max(1, min_day)
    try:
        limit = int(payload.get("limit") or 200)
    except (ValueError, TypeError):
        limit = 200
    limit = max(1, min(limit, 5000))
    file_contains = (payload.get("file") or "").strip() if isinstance(payload.get("file"), str) else ""
    patterns_raw = payload.get("patterns")
    patterns_text = patterns_raw if isinstance(patterns_raw, str) else ""

    max_pages = int(CFG.get("DASHBOARD_MAX_PAGES", 500))
    try:
        client = mk_client()
        inner = _build_dashboard_days_inner_html(
            client, min_day, max_pages, file_contains, limit, patterns_text
        )
        return jsonify(ok=True, html=inner)
    except Exception as ex:
        return jsonify(ok=False, error=str(ex)), 200


# ---------- bulk update ----------
@app.post("/update-all")
def update_all() -> Response:
    tag_name = (request.form.get("tag") or "").strip()
    file_contains = (request.form.get("file") or "").strip()
    day_form = (request.form.get("day") or "").strip()
    min_day_form = (request.form.get("min_day") or "").strip()
    limit = int(request.form.get("limit") or "200")
    patterns_text = request.form.get("patterns") or ""
    filter_back = (request.form.get("filter") or "0").strip()

    min_back = min_day_form or str(CFG.get("DASHBOARD_MIN_PHOTOS_PER_DAY", 100))

    def _update_all_redirect(notice_level: str, notice_msg: str) -> Response:
        back_qs = (
            "tag=" + quote(tag_name, safe="") +
            "&file=" + quote(file_contains, safe="") +
            "&day=" + quote(day_form, safe="") +
            "&min_day=" + quote(min_back, safe="") +
            "&limit=" + str(limit) +
            "&patterns=" + quote(patterns_text, safe="") +
            "&filter=" + quote(filter_back, safe="")
        )
        back_qs += "&notice_level=" + quote(notice_level, safe="")
        back_qs += "&notice=" + quote(notice_msg, safe="")
        return redirect("/ui/search?" + back_qs)

    if not patterns_text.strip():
        return _update_all_redirect(
            "error",
            "Bulk update did not run: Patterns is empty. Add regex lines under Search results, click Search, then try Update ALL again. "
            "Nothing was changed in Immich.",
        )

    compiled = compile_patterns(patterns_text)
    if not compiled:
        return _update_all_redirect(
            "error",
            "Bulk update did not run: no valid regex lines in Patterns (invalid or empty lines are skipped at compile time). "
            "Fix the Patterns field, Search, then try again. Nothing was changed in Immich.",
        )

    day_range_up = _parse_calendar_day_range(day_form) if day_form else None
    taken_after_u: Optional[str] = None
    taken_before_u: Optional[str] = None
    if day_range_up:
        taken_after_u, taken_before_u = day_range_up

    client = mk_client()
    tag_uuid = client.get_tag_id_by_name(tag_name) if tag_name else None

    updated = 0
    skipped = 0
    errors: List[str] = []

    assets: List[Dict[str, Any]] = []
    debug_payload = {}
    if not day_form or day_range_up:
        if tag_name:
            if tag_uuid:
                assets, debug_payload = client.search_assets_by_tag(
                    tag_id=tag_uuid,
                    page=1,
                    size=limit,
                    filename_contains=file_contains or None,
                    taken_after=taken_after_u,
                    taken_before=taken_before_u,
                )
        else:
            assets, debug_payload = client.search_assets(
                page=1,
                size=limit,
                taken_after=taken_after_u,
                taken_before=taken_before_u,
            )

    if file_contains:
        fc_u = file_contains.lower()
        assets = [a for a in assets if fc_u in (a.get("originalFileName") or "").lower()]

    if day_range_up and day_form:
        want_u = day_form[:10]
        assets = [a for a in assets if _asset_day_key(a) == want_u]

    for a in assets:
        fname = a.get("originalFileName", "") or ""
        guess_dt = guess_dt_from_filename(fname, compiled)
        if not guess_dt:
            skipped += 1
            if tag_uuid:
                try:
                    client.remove_tag_from_asset(a.get("id", ""), tag_uuid)
                except Exception as tag_ex:
                    errors.append(f"{a.get('id','?')}: (skipped) Tag removal failed: {tag_ex}")
            continue

        # Merge time from current datetime if guessed has no time component
        exif = a.get("exifInfo") or {}
        current_dt_str = None
        if isinstance(exif, dict):
            current_dt_str = exif.get("dateTimeOriginal")
        if not current_dt_str:
            current_dt_str = a.get("fileCreatedAt") or a.get("localDateTime") or ""
        
        # Parse current datetime if available
        if current_dt_str:
            try:
                current_dt = datetime.fromisoformat(str(current_dt_str).replace('Z', '+00:00'))
                guess_dt = merge_time_from_source(guess_dt, current_dt)
            except Exception:
                pass
        
        new_iso = to_iso_z(guess_dt)
        try:
            client.update_asset_datetime(
                a.get("id", ""),
                date_time_original_iso=new_iso,
                file_created_at_iso=new_iso,
                file_modified_at_iso=new_iso,
            )
            # Remove the tag used for search after successful update
            if tag_uuid:
                try:
                    client.remove_tag_from_asset(a.get("id", ""), tag_uuid)
                except Exception as tag_ex:
                    # Log tag removal error but don't fail the update
                    errors.append(f"{a.get('id','?')}: Tag removal failed: {tag_ex}")
            updated += 1
        except Exception as ex:
            errors.append(f"{a.get('id','?')}: {ex}")

    notice_msg = "Bulk update: updated " + str(updated) + ", skipped " + str(skipped)
    if errors:
        notice_msg += ", errors " + str(len(errors))

    if errors:
        notice_level = "error"
    elif updated > 0:
        notice_level = "success"
    elif skipped > 0:
        notice_level = "info"
        notice_msg += (
            ". Skipped means no date could be guessed from the filename, so datetimes were not updated in Immich."
            + (
                " The search tag was removed from those assets so they drop out of this tagged queue."
                if tag_name
                else " Adjust Patterns (named groups year/month/day or ::fmt=), or change Tag / Day / File contains and Search again."
            )
        )
    else:
        notice_level = "info"
        notice_msg += ". No assets were loaded for update (check Tag name exists, Day filter, and File contains)."

    return _update_all_redirect(notice_level, notice_msg)


@app.post("/tag-day")
def tag_day() -> Response:
    day_form = (request.form.get("day") or "").strip()
    tag_to_apply = (request.form.get("tag_to_apply") or "").strip()
    tag_filter = (request.form.get("tag") or "").strip()
    file_contains = (request.form.get("file") or "").strip()
    min_day_form = (request.form.get("min_day") or "").strip()
    limit = int(request.form.get("limit") or "200")
    patterns_text = request.form.get("patterns") or ""
    filter_flag = (request.form.get("filter") or "0") == "1"

    def _redirect_with_notice(msg: str, level: str) -> Response:
        mq = (
            "tag=" + quote(tag_filter, safe="") +
            "&file=" + quote(file_contains, safe="") +
            "&day=" + quote(day_form, safe="") +
            "&min_day=" + quote(min_day_form or str(CFG.get("DASHBOARD_MIN_PHOTOS_PER_DAY", 100)), safe="") +
            "&limit=" + str(limit) +
            "&patterns=" + quote(patterns_text, safe="") +
            "&filter=" + ("1" if filter_flag else "0") +
            "&notice_level=" + quote(level, safe="") +
            "&notice=" + quote(msg, safe="")
        )
        return redirect("/ui/search?" + mq)

    if not tag_to_apply:
        return _redirect_with_notice("Please provide a tag name for Tag day.", "error")
    dr = _parse_calendar_day_range(day_form)
    if not day_form or dr is None:
        return _redirect_with_notice("Invalid or missing day for Tag day.", "error")

    client = mk_client()
    max_pages = int(CFG.get("DASHBOARD_MAX_PAGES", 500))
    try:
        ids, truncated = _collect_asset_ids_for_global_day(client, day_form[:10], max_pages)
    except Exception as ex:
        return _redirect_with_notice("Tag day failed: " + str(ex), "error")

    if not ids:
        return _redirect_with_notice("No assets found for that day.", "error")

    errors: List[str] = []
    applied = 0
    chunk = 150
    try:
        tag_id = client.get_or_create_tag_id(tag_to_apply)
        for i in range(0, len(ids), chunk):
            part = ids[i : i + chunk]
            if client.add_tag_to_assets(tag_id, part):
                applied += len(part)
            else:
                errors.append("Batch " + str(i // chunk + 1) + ": tag API failed")
    except Exception as ex:
        return _redirect_with_notice("Tag day failed: " + str(ex), "error")

    notice_level = "success" if not errors and applied == len(ids) else ("error" if applied == 0 else "info")
    notice_msg = (
        "Tag day " + day_form[:10] + ": tagged " + str(applied) + " of " + str(len(ids))
        + " with '" + tag_to_apply + "'"
    )
    if truncated:
        notice_msg += " (list may be incomplete: DASHBOARD_MAX_PAGES)"
    if errors:
        notice_msg += " — " + "; ".join(errors[:3])
    return _redirect_with_notice(notice_msg, notice_level)


@app.post("/tag-visible")
def tag_visible() -> Response:
    tag_filter = (request.form.get("tag") or "").strip()
    file_contains = (request.form.get("file") or "").strip()
    day_form = (request.form.get("day") or "").strip()
    min_day_form = (request.form.get("min_day") or "").strip()
    tag_to_apply = (request.form.get("tag_to_apply") or "").strip()
    limit = int(request.form.get("limit") or "200")
    patterns_text = request.form.get("patterns") or ""
    filter_flag = (request.form.get("filter") or "0") == "1"

    if not tag_to_apply:
        back_qs = (
            "tag=" + quote(tag_filter, safe="") +
            "&file=" + quote(file_contains, safe="") +
            "&day=" + quote(day_form, safe="") +
            "&min_day=" + quote(min_day_form or str(CFG.get("DASHBOARD_MIN_PHOTOS_PER_DAY", 100)), safe="") +
            "&limit=" + str(limit) +
            "&patterns=" + quote(patterns_text, safe="") +
            "&filter=" + ("1" if filter_flag else "0")
        )
        back_qs += "&notice_level=error"
        back_qs += "&notice=" + quote("Please provide a tag name to apply.", safe="")
        return redirect("/ui/search?" + back_qs)

    day_range = _parse_calendar_day_range(day_form) if day_form else None
    if day_form and day_range is None:
        back_qs = (
            "tag=" + quote(tag_filter, safe="") +
            "&file=" + quote(file_contains, safe="") +
            "&day=" + quote(day_form, safe="") +
            "&min_day=" + quote(min_day_form or str(CFG.get("DASHBOARD_MIN_PHOTOS_PER_DAY", 100)), safe="") +
            "&limit=" + str(limit) +
            "&patterns=" + quote(patterns_text, safe="") +
            "&filter=" + ("1" if filter_flag else "0")
        )
        back_qs += "&notice_level=error"
        back_qs += "&notice=" + quote("Invalid day format. Use YYYY-MM-DD.", safe="")
        return redirect("/ui/search?" + back_qs)

    taken_after: Optional[str] = None
    taken_before: Optional[str] = None
    if day_range:
        taken_after, taken_before = day_range

    client = mk_client()
    tag_uuid = client.get_tag_id_by_name(tag_filter) if tag_filter else None
    assets: List[Dict[str, Any]] = []
    if tag_filter:
        if tag_uuid:
            assets, _ = client.search_assets_by_tag(
                tag_id=tag_uuid,
                page=1,
                size=limit,
                filename_contains=file_contains or None,
                taken_after=taken_after,
                taken_before=taken_before,
            )
    else:
        assets, _ = client.search_assets(
            page=1,
            size=limit,
            taken_after=taken_after,
            taken_before=taken_before,
        )

    if file_contains:
        fc = file_contains.lower()
        assets = [a for a in assets if fc in (a.get("originalFileName") or "").lower()]

    if day_range and day_form:
        want_day = day_form[:10]
        assets = [a for a in assets if _asset_day_key(a) == want_day]

    compiled = compile_patterns(patterns_text) if patterns_text.strip() else []
    if filter_flag:
        filtered_assets: List[Dict[str, Any]] = []
        for a in assets:
            fname = a.get("originalFileName", "") or ""
            guessed = guess_dt_from_filename(fname, compiled) if compiled else None
            if guessed:
                filtered_assets.append(a)
        assets = filtered_assets

    asset_ids = [a.get("id", "") for a in assets if a.get("id")]
    applied = 0
    errors: List[str] = []
    created_tag_id: Optional[str] = None
    if asset_ids:
        try:
            created_tag_id = client.get_or_create_tag_id(tag_to_apply)
            ok = client.add_tag_to_assets(created_tag_id, asset_ids)
            if ok:
                applied = len(asset_ids)
            else:
                errors.append("Failed to apply tag to assets with this Immich version.")
        except Exception as ex:
            errors.append(str(ex))

    back_qs = (
        "tag=" + quote(tag_filter, safe="") +
        "&file=" + quote(file_contains, safe="") +
        "&day=" + quote(day_form, safe="") +
        "&min_day=" + quote(min_day_form or str(CFG.get("DASHBOARD_MIN_PHOTOS_PER_DAY", 100)), safe="") +
        "&limit=" + str(limit) +
        "&patterns=" + quote(patterns_text, safe="") +
        "&filter=" + ("1" if filter_flag else "0")
    )
    notice_level = "success" if not errors else "error"
    notice_msg = (
        "Tag visible: tag '" + tag_to_apply + "', matched " + str(len(asset_ids))
        + ", applied " + str(applied)
    )
    if errors:
        notice_msg += ", errors " + str(len(errors))
    back_qs += "&notice_level=" + quote(notice_level, safe="")
    back_qs += "&notice=" + quote(notice_msg, safe="")
    return redirect("/ui/search?" + back_qs)


# ---------- folder upload ----------
@app.get("/ui/upload")
def ui_upload() -> Response:
    """Display upload interface."""
    # Get default folder path from config (used as initial value in textbox only)
    # The actual folder path used for processing comes from the form textbox value
    folder_path = ACTIVE_FOLDER_PATH or CFG.get("UPLOAD_FOLDER_PATH") or ""
    notice = request.args.get("notice")

    # Load patterns from .env if available
    patterns_text = ""
    env_lines = []
    for pair in (CFG.get("FILENAME_PATTERNS") or []):
        if isinstance(pair, (list, tuple)) and pair:
            regex = str(pair[0])
            if len(pair) > 1 and pair[1]:
                regex += f"::fmt={pair[1]}"
            env_lines.append(regex)
    patterns_text = "\n".join(env_lines)
    
    # Check if automatic upload is enabled
    upload_interval = CFG.get("UPLOAD_INTERVAL_SECONDS", 0)
    auto_upload_status = ""
    if upload_interval > 0:
        auto_upload_status = (
            "<p style='background: #ecfdf5; padding: 8px; border-left: 3px solid #10b981; margin: 8px 0;'>"
            "<strong>Automatic upload enabled:</strong> Processing folder every " + str(upload_interval) + " seconds"
            "</p>"
        )
    else:
        auto_upload_status = (
            "<p style='background: #fef3c7; padding: 8px; border-left: 3px solid #f59e0b; margin: 8px 0;'>"
            "<strong>Automatic upload disabled:</strong> Set <code>UPLOAD_INTERVAL_SECONDS</code> in .env to enable"
            "</p>"
        )
    auto_status_data = {
        "folder": AUTO_STATUS.get("folder") or "-",
        "total_files": AUTO_STATUS.get("total_files"),
        "pending_start": AUTO_STATUS.get("pending_start"),
        "uploaded": AUTO_STATUS.get("uploaded", 0),
        "updated": AUTO_STATUS.get("updated", 0),
        "skipped": AUTO_STATUS.get("skipped", 0),
        "errors": AUTO_STATUS.get("errors", 0),
        "created": AUTO_STATUS.get("created", 0),
        "replaced": AUTO_STATUS.get("replaced", 0),
        "duplicate": AUTO_STATUS.get("duplicate", 0),
        "pending_remaining": AUTO_STATUS.get("pending_remaining"),
        "last_run": AUTO_STATUS.get("last_run"),
    }
    last_run_local = (
        auto_status_data["last_run"].astimezone().strftime("%Y-%m-%d %H:%M:%S")
        if auto_status_data["last_run"]
        else "-"
    )
    auto_upload_status += (
        "<div id='auto-status' style='background: #eef2ff; padding: 8px; border-left: 3px solid #6366f1; margin: 8px 0;'"
        " data-folder='" + html.escape(str(auto_status_data["folder"])) + "'"
        " data-total-files='" + html.escape(str(auto_status_data["total_files"])) + "'"
        " data-pending-start='" + html.escape(str(auto_status_data["pending_start"])) + "'"
        " data-uploaded='" + html.escape(str(auto_status_data["uploaded"])) + "'"
        " data-updated='" + html.escape(str(auto_status_data["updated"])) + "'"
        " data-skipped='" + html.escape(str(auto_status_data["skipped"])) + "'"
        " data-errors='" + html.escape(str(auto_status_data["errors"])) + "'"
        " data-created='" + html.escape(str(auto_status_data["created"])) + "'"
        " data-replaced='" + html.escape(str(auto_status_data["replaced"])) + "'"
        " data-duplicate='" + html.escape(str(auto_status_data["duplicate"])) + "'"
        " data-pending-remaining='" + html.escape(str(auto_status_data["pending_remaining"])) + "'"
        " data-last-run='" + html.escape(last_run_local) + "'>"
        "<strong>Last auto run:</strong> <span class='auto-last-run'>" + last_run_local + "</span><br>"
        "Folder: <span class='mono auto-folder'>" + html.escape(str(auto_status_data["folder"])) + "</span><br>"
        "Total files: <span class='auto-total'>" + html.escape(str(auto_status_data["total_files"])) + "</span>, "
        "Pending before run: <span class='auto-pending-start'>" + html.escape(str(auto_status_data["pending_start"])) + "</span><br>"
        "Uploaded: <span class='auto-uploaded'>" + html.escape(str(auto_status_data["uploaded"])) + "</span>, "
        "Updated: <span class='auto-updated'>" + html.escape(str(auto_status_data["updated"])) + "</span>, "
        "Skipped: <span class='auto-skipped'>" + html.escape(str(auto_status_data["skipped"])) + "</span>, "
        "Errors: <span class='auto-errors'>" + html.escape(str(auto_status_data["errors"])) + "</span><br>"
        "Created: <span class='auto-created'>" + html.escape(str(auto_status_data["created"])) + "</span>, "
        "Replaced: <span class='auto-replaced'>" + html.escape(str(auto_status_data["replaced"])) + "</span>, "
        "Duplicate: <span class='auto-duplicate'>" + html.escape(str(auto_status_data["duplicate"])) + "</span><br>"
        "Pending remaining: <span class='auto-pending'>" + html.escape(str(auto_status_data["pending_remaining"])) + "</span>"
        "</div>"
    )
    
    body = (
        "<h2>Upload Assets from Folder</h2>"
        "<p><a href='/ui/search'>Search</a> | <a href='/ui/upload'>Upload</a></p>"
        + auto_upload_status +
        ("<p style='background: #e0f2fe; padding: 8px; border-left: 3px solid #0284c7; margin: 8px 0;'>"
         + html.escape(notice) + "</p>" if notice else "") +
        "<p style='color: #6b7280; font-size: 12px;'>"
        "Default folder (from .env): <span class='mono'>" + html.escape(CFG.get("UPLOAD_FOLDER_PATH") or "Not configured") + "</span><br>"
        "<strong>Note:</strong> The folder path in the textbox below takes precedence over the default."
        "</p>"
        "<form id='upload-form' method='POST' action='/upload-folder'>"
        "<input type='hidden' name='page' value='1'>"
        "<div style='margin: 16px 0;'>"
        "<label><strong>Folder path:</strong> (this value will be used for processing)</label><br>"
        "<input type='text' name='folder_path' value='" + html.escape(folder_path, quote=True) + "' "
        "placeholder='C:\\path\\to\\folder or /path/to/folder' style='width: 500px; padding: 6px; margin-top: 4px;'>"
        "</div>"
        "<div style='margin: 16px 0;'>"
        "<label>Patterns (regex; one per line):</label><br>"
        "<textarea name='patterns' rows='5' cols='80' style='padding: 6px; margin-top: 4px;'>" 
        + html.escape(patterns_text or "", quote=False) + "</textarea>"
        "</div>"
        "<div style='margin: 16px 0;'>"
        "<label><input type='checkbox' name='update_existing' value='1' checked> "
        "Update existing assets (extract datetime from filename)</label>"
        "</div>"
        "<div style='margin: 16px 0;'>"
        "<label><input type='checkbox' name='force_reprocess' value='1'> "
        "Force reprocess (ignore cached results)</label>"
        "</div>"
        "<div style='margin: 16px 0;'>"
        "<label>Page size (files per page):</label><br>"
        "<input type='number' name='page_size' value='" + str(CFG.get("UPLOAD_PAGE_SIZE", 50)) + "' "
        "min='1' max='500' style='width: 100px; padding: 6px; margin-top: 4px;'>"
        "<span style='margin-left: 8px; color: #6b7280; font-size: 12px;'>"
        "(smaller values = faster processing per page)</span>"
        "</div>"
        "<div style='margin: 16px 0;'>"
        "<button type='submit' formaction='/set-folder' formmethod='POST' style='padding: 8px 16px; margin-right: 8px;'>Update Folder</button>"
        "<button type='submit' style='padding: 8px 16px; margin-right: 8px;' onclick='return confirm(\"Process page 1 of files in folder?\")'>Upload</button>"
        "<button type='button' id='validate-btn' "
        "style='padding: 8px 16px; background-color: #3b82f6; color: white; border: none; cursor: pointer;'>Validate</button>"
        "</div>"
        "</form>"
        "<form id='validate-form' method='POST' action='/validate-folder' style='display: none;'>"
        "<input type='text' name='folder_path' id='validate_folder_path'>"
        "<textarea name='patterns' id='validate_patterns'></textarea>"
        "<input type='hidden' name='update_existing' id='validate_update_existing'>"
        "<input type='number' name='page_size' id='validate_page_size'>"
        "<input type='hidden' name='page' value='1' id='validate_page'>"
        "<input type='hidden' name='force_reprocess' id='validate_force_reprocess' value='0'>"
        "</form>"
        "<script>"
        "(function() {"
        "  var validateBtn = document.getElementById('validate-btn');"
        "  validateBtn.addEventListener('click', function() {"
        "    var mainForm = document.querySelector('form[action=\"/upload-folder\"]');"
        "    var validateForm = document.getElementById('validate-form');"
        "    validateForm.querySelector('#validate_folder_path').value = mainForm.querySelector('input[name=\"folder_path\"]').value;"
        "    validateForm.querySelector('#validate_patterns').value = mainForm.querySelector('textarea[name=\"patterns\"]').value;"
        "    var updateCheckbox = mainForm.querySelector('input[name=\"update_existing\"]');"
        "    validateForm.querySelector('#validate_update_existing').value = updateCheckbox && updateCheckbox.checked ? '1' : '0';"
        "    var pageSize = mainForm.querySelector('input[name=\"page_size\"]').value;"
        "    validateForm.querySelector('#validate_page_size').value = pageSize || '50';"
        "    var forceReprocess = mainForm.querySelector('input[name=\"force_reprocess\"]');"
        "    validateForm.querySelector('#validate_force_reprocess').value = forceReprocess && forceReprocess.checked ? '1' : '0';"
        "    validateForm.submit();"
        "  });"
        "  setInterval(async function() {"
        "    try {"
        "      const res = await fetch('/auto-status');"
        "      if (!res.ok) return;"
        "      const data = await res.json();"
        "      const container = document.getElementById('auto-status');"
        "      if (!container) return;"
        "      const opts = container.dataset;"
        "      opts.folder = data.folder || '-';"
        "      opts.totalFiles = data.total_files;"
        "      opts.pendingStart = data.pending_start;"
        "      opts.uploaded = data.uploaded;"
        "      opts.updated = data.updated;"
        "      opts.skipped = data.skipped;"
        "      opts.errors = data.errors;"
        "      opts.created = data.created;"
        "      opts.replaced = data.replaced;"
        "      opts.duplicate = data.duplicate;"
        "      opts.pendingRemaining = data.pending_remaining;"
        "      opts.lastRun = data.last_run_local || '-';"
        "      container.querySelector('.auto-last-run').textContent = opts.lastRun;"
        "      container.querySelector('.auto-folder').textContent = opts.folder;"
        "      container.querySelector('.auto-total').textContent = data.total_files;"
        "      container.querySelector('.auto-pending-start').textContent = data.pending_start;"
        "      container.querySelector('.auto-uploaded').textContent = data.uploaded;"
        "      container.querySelector('.auto-updated').textContent = data.updated;"
        "      container.querySelector('.auto-skipped').textContent = data.skipped;"
        "      container.querySelector('.auto-errors').textContent = data.errors;"
        "      container.querySelector('.auto-created').textContent = data.created;"
        "      container.querySelector('.auto-replaced').textContent = data.replaced;"
        "      container.querySelector('.auto-duplicate').textContent = data.duplicate;"
        "      container.querySelector('.auto-pending').textContent = data.pending_remaining;"
        "    } catch (err) {"
        "      console.warn('Failed to refresh auto status', err);"
        "    }"
        "  }, 10000);"
        "})();"
        "</script>"
        "<p><a href='/ui/search'>Back to Search</a></p>"
    )
    return Response(_page(body, "Upload Assets"), status=200)


@app.post("/set-folder")
def set_folder() -> Response:
    folder_path = request.form.get("folder_path", "").strip()
    if not folder_path:
        return redirect(url_for("ui_upload", notice="Please provide a folder path."))
    _ensure_folder_watch(folder_path)
    if request.form.get("force_reprocess") == "1":
        STATE_MANAGER.reset_folder(folder_path)
    stats = get_folder_stats(folder_path, STATE_MANAGER)
    AUTO_STATUS.update({
        "folder": ACTIVE_FOLDER_PATH,
        "last_run": None,
        "uploaded": 0,
        "created": 0,
        "replaced": 0,
        "duplicate": 0,
        "updated": 0,
        "skipped": 0,
        "errors": 0,
        "pending_remaining": stats.get("pending_total"),
        "pending_start": stats.get("pending_total"),
        "total_files": stats.get("total_files"),
    })
    threading.Thread(target=run_automatic_upload, daemon=True).start()
    return redirect(url_for("ui_upload", notice="Folder updated."))


@app.get("/auto-status")
def get_auto_status() -> Response:
    status = AUTO_STATUS.copy()
    last_run = status.get("last_run")
    if last_run:
        status["last_run_iso"] = last_run.astimezone().isoformat()
        status["last_run_local"] = last_run.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    else:
        status["last_run_iso"] = None
        status["last_run_local"] = None
    return jsonify(status)


@app.post("/validate-folder")
def validate_folder() -> Response:
    """Validate folder and show summary without uploading."""
    # Get folder path from form first (master value), fallback to config only if empty
    folder_path = request.form.get("folder_path", "").strip()
    if not folder_path:
        folder_path = CFG.get("UPLOAD_FOLDER_PATH") or ""
    
    if not folder_path:
        body = (
            "<h3>Error</h3>"
            "<p>No folder path specified. Set <code>UPLOAD_FOLDER_PATH</code> in .env or provide it in the form.</p>"
            "<p><a href='/ui/upload'>Back to Upload</a></p>"
        )
        return Response(_page(body, "Validation Error"), status=400)
    
    patterns_text = request.form.get("patterns", "").strip()
    update_existing = request.form.get("update_existing") == "1"

    force_reprocess = request.form.get("force_reprocess") == "1"

    if folder_path:
        _ensure_folder_watch(folder_path)
        STATE_MANAGER.get_store(folder_path)
    if force_reprocess:
        STATE_MANAGER.reset_folder(folder_path)
 
    # Get pagination parameters
    try:
        page = int(request.form.get("page", "1"))
    except (ValueError, TypeError):
        page = 1
    try:
        page_size = int(request.form.get("page_size", str(CFG.get("UPLOAD_PAGE_SIZE", 50))))
    except (ValueError, TypeError):
        page_size = CFG.get("UPLOAD_PAGE_SIZE", 50)
    
    client = mk_client()
    
    # Validate folder
    try:
        bulk_check_chunk_size = CFG.get("UPLOAD_BULK_CHECK_CHUNK_SIZE", 50)
        results = validate_folder_for_upload(
            folder_path,
            client,
            patterns_text=patterns_text,
            update_existing=update_existing,
            bulk_check_chunk_size=bulk_check_chunk_size,
            page=page,
            page_size=page_size,
            state_manager=STATE_MANAGER,
            force_reprocess=force_reprocess
        )
        
        # Build summary HTML
        total = results['total_files']
        pending_total = results.get('pending_remaining', results.get('pending_total', 0))
        cached_total = results.get('cached_skipped', 0)
        current_page = results['current_page']
        total_pages = results['total_pages']
        would_upload = results['would_upload']
        would_update = results['would_update']
        would_skip = results['would_skip']
        errors = results['errors']
        
        summary_html = (
            "<h3>Validation Summary</h3>"
            "<p><strong>Total files found:</strong> " + str(total) + "</p>"
            "<p><strong>Pending files needing action:</strong> " + str(pending_total) + "</p>"
            "<p><strong>Cached/unchanged files:</strong> " + str(cached_total) + "</p>"
            "<p><strong>Page:</strong> " + str(current_page) + " of " + str(total_pages) +
            " (showing " + str(len(results.get('file_details', []))) + " files on this page)</p>"
        )
        
        # Add pagination controls
        summary_html += _build_pagination_html(
            current_page, total_pages, folder_path, patterns_text, update_existing, page_size, "validate"
        )
        
        if update_existing:
            summary_html += (
                "<p><strong>Files that would be uploaded (new):</strong> <span class='good'>" + str(would_upload) + "</span></p>"
                "<p><strong>Files that would be updated (existing):</strong> <span style='color: #3b82f6;'>" + str(would_update) + "</span></p>"
            )
        else:
            summary_html += (
                "<p><strong>Files that would be uploaded (new):</strong> <span class='good'>" + str(would_upload) + "</span></p>"
                "<p><strong>Files that would be skipped (existing):</strong> <span style='color: #6b7280;'>" + str(would_skip) + "</span></p>"
            )
        
        if errors > 0:
            summary_html += (
                "<p><strong>Errors:</strong> <span class='bad'>" + str(errors) + "</span></p>"
            )
        
        # Show file details (collapsible)
        if results.get('file_details'):
            summary_html += (
                "<details style='margin-top: 16px;'>"
                "<summary style='cursor: pointer; padding: 8px; background: #f3f4f6; border-radius: 4px;'>"
                "<strong>View file details (" + str(len(results['file_details'])) + " files)</strong>"
                "</summary>"
                "<div style='margin-top: 8px; max-height: 400px; overflow-y: auto;'>"
                "<table style='width: 100%; border-collapse: collapse; font-size: 12px;'>"
                "<thead>"
                "<tr style='background: #f9fafb;'>"
                "<th style='padding: 6px; text-align: left; border: 1px solid #e5e7eb;'>Filename</th>"
                "<th style='padding: 6px; text-align: left; border: 1px solid #e5e7eb;'>Action</th>"
                "<th style='padding: 6px; text-align: left; border: 1px solid #e5e7eb;'>Status</th>"
                "</tr>"
                "</thead>"
                "<tbody>"
            )
            
            for detail in results['file_details']:
                action = detail.get('action', 'unknown')
                filename = html.escape(detail.get('filename', 'unknown'))
                
                if action == 'upload':
                    action_text = '<span class="good">Upload</span>'
                elif action == 'update':
                    action_text = '<span style="color: #3b82f6;">Update</span>'
                elif action == 'skip':
                    action_text = '<span style="color: #6b7280;">Skip</span>'
                else:
                    action_text = '<span class="bad">Error</span>'
                
                status_text = ""
                if detail.get('error'):
                    status_text = html.escape(detail['error'])
                elif detail.get('exists'):
                    status_text = "Exists (asset ID: " + html.escape(str(detail.get('asset_id', 'N/A'))) + ")"
                else:
                    status_text = "New file"
                
                summary_html += (
                    "<tr>"
                    "<td style='padding: 6px; border: 1px solid #e5e7eb;'>" + filename + "</td>"
                    "<td style='padding: 6px; border: 1px solid #e5e7eb;'>" + action_text + "</td>"
                    "<td style='padding: 6px; border: 1px solid #e5e7eb;'>" + status_text + "</td>"
                    "</tr>"
                )
            
            summary_html += (
                "</tbody>"
                "</table>"
                "</div>"
                "</details>"
            )
        
        summary_html += (
            "<p style='margin-top: 16px;'>"
            "<a href='/ui/upload' style='margin-right: 8px;'>Back to Upload</a>"
            "<a href='/ui/search'>Go to Search</a>"
            "</p>"
        )
        
        # Add pagination controls at bottom too
        summary_html += _build_pagination_html(
            current_page, total_pages, folder_path, patterns_text, update_existing, page_size, "validate"
        )
        
        return Response(_page(summary_html, "Validation Results"), status=200)
        
    except Exception as ex:
        error_body = (
            "<h3>Validation Error</h3>"
            "<p class='bad'>" + html.escape(str(ex)) + "</p>"
            "<p><a href='/ui/upload'>Back to Upload</a></p>"
        )
        return Response(_page(error_body, "Validation Error"), status=500)


@app.post("/upload-folder")
def upload_folder() -> Response:
    """Process folder and upload/update assets."""
    # Get folder path from form first (master value), fallback to config only if empty
    folder_path = request.form.get("folder_path", "").strip()
    if not folder_path:
        folder_path = CFG.get("UPLOAD_FOLDER_PATH") or ""
    
    if not folder_path:
        body = (
            "<h3>Error</h3>"
            "<p>No folder path specified. Set <code>UPLOAD_FOLDER_PATH</code> in .env or provide it in the form.</p>"
            "<p><a href='/ui/upload'>Back to Upload</a></p>"
        )
        return Response(_page(body, "Upload Error"), status=400)
    
    patterns_text = request.form.get("patterns", "").strip()
    update_existing = request.form.get("update_existing") == "1"

    force_reprocess = request.form.get("force_reprocess") == "1"

    if folder_path:
        _ensure_folder_watch(folder_path)
        STATE_MANAGER.get_store(folder_path)
    if force_reprocess:
        STATE_MANAGER.reset_folder(folder_path)
 
    # Get pagination parameters
    try:
        page = int(request.form.get("page", "1"))
    except (ValueError, TypeError):
        page = 1
    try:
        page_size = int(request.form.get("page_size", str(CFG.get("UPLOAD_PAGE_SIZE", 50))))
    except (ValueError, TypeError):
        page_size = CFG.get("UPLOAD_PAGE_SIZE", 50)
    
    client = mk_client()
    
    # Process folder
    try:
        bulk_check_chunk_size = CFG.get("UPLOAD_BULK_CHECK_CHUNK_SIZE", 50)
        results = process_folder_for_upload(
            folder_path,
            client,
            patterns_text=patterns_text,
            update_existing=update_existing,
            bulk_check_chunk_size=bulk_check_chunk_size,
            page=page,
            page_size=page_size,
            state_manager=STATE_MANAGER,
            force_reprocess=force_reprocess
        )

        aggregate = {
            "uploaded": results.get("uploaded", 0),
            "created": results.get("created", 0),
            "replaced": results.get("replaced", 0),
            "duplicate": results.get("duplicate", 0),
            "updated": results.get("updated", 0),
            "skipped": results.get("skipped", 0),
            "errors": results.get("errors", 0),
            "pending_start": results.get("pending_total"),
        }
        pending_remaining = results.get("pending_remaining")
        prev_pending = results.get("pending_total")

        loops = 0
        while pending_remaining and pending_remaining > 0:
            next_results = process_folder_for_upload(
                folder_path,
                client,
                patterns_text=patterns_text,
                update_existing=update_existing,
                bulk_check_chunk_size=bulk_check_chunk_size,
                page=1,
                page_size=page_size,
                state_manager=STATE_MANAGER,
                force_reprocess=False
            )
            loops += 1
            aggregate["uploaded"] += next_results.get("uploaded", 0)
            aggregate["created"] += next_results.get("created", 0)
            aggregate["replaced"] += next_results.get("replaced", 0)
            aggregate["duplicate"] += next_results.get("duplicate", 0)
            aggregate["updated"] += next_results.get("updated", 0)
            aggregate["skipped"] += next_results.get("skipped", 0)
            aggregate["errors"] += next_results.get("errors", 0)

            pending_remaining = next_results.get("pending_remaining")
            if not next_results.get("results"):
                break
            if pending_remaining is None or pending_remaining <= 0:
                break
            if prev_pending is not None and pending_remaining >= prev_pending:
                break
            prev_pending = pending_remaining
 
        # Build results HTML
        total_files = aggregate.get('total_files') or results['total_files']
        pending_before = aggregate.get('pending_start', results.get('pending_total', 0))
        pending_remaining = aggregate.get('pending_remaining', pending_before)
        cached_total = results.get('cached_skipped', 0)
        current_page = results['current_page']
        total_pages = results['total_pages']
        
        results_html = (
            "<h3>Upload Results</h3>"
            "<p><strong>Total files:</strong> " + str(total_files) + "</p>"
            "<p><strong>Pending files before run:</strong> " + str(pending_before) + "</p>"
            "<p><strong>Pending files remaining:</strong> " + str(pending_remaining) + "</p>"
            "<p><strong>Cached/unchanged files:</strong> " + str(cached_total) + "</p>"
            "<p><strong>Page:</strong> " + str(current_page) + " of " + str(total_pages) +
            " (processed " + str(len(results.get('results', []))) + " files on this page; total chunks processed: " + str(loops + 1) + ")</p>"
        )
        
        # Add pagination controls
        results_html += _build_pagination_html(
            current_page, total_pages, folder_path, patterns_text, update_existing, page_size, "upload"
        )
        
        results_html += (
            "<p><strong>Uploaded (this run):</strong> <span class='good'>" + str(aggregate['uploaded']) + "</span></p>"
        )
        
        # Show status breakdown if available
        if aggregate['created'] > 0 or aggregate['replaced'] > 0 or aggregate['duplicate'] > 0:
            results_html += (
                "<p style='margin-left: 20px;'>"
                "  <strong>Status breakdown:</strong><br>"
                "  • <span class='good'>Created:</span> " + str(aggregate['created']) + "<br>"
                "  • <span style='color: #f59e0b;'>Replaced:</span> " + str(aggregate['replaced']) + "<br>"
                "  • <span style='color: #6b7280;'>Duplicate:</span> " + str(aggregate['duplicate']) + "<br>"
                "</p>"
            )
 
        results_html += (
            "<p><strong>Updated:</strong> <span class='good'>" + str(aggregate['updated']) + "</span></p>"
            "<p><strong>Skipped:</strong> " + str(aggregate['skipped']) + "</p>"
            "<p><strong>Errors:</strong> " + str(aggregate['errors']) + "</p>"
        )
        
        # Show detailed results table
        if results['results']:
            results_html += "<h4>Detailed Results</h4>"
            results_html += "<table style='width: 100%; border-collapse: collapse; margin-top: 10px;'>"
            results_html += (
                "<thead><tr style='background: #f6f6f6;'>"
                "<th style='padding: 8px; border: 1px solid #ddd; text-align: left;'>Filename</th>"
                "<th style='padding: 8px; border: 1px solid #ddd; text-align: left;'>Status</th>"
                "<th style='padding: 8px; border: 1px solid #ddd; text-align: left;'>Asset ID</th>"
                "</tr></thead><tbody>"
            )
            
            for file_result in results['results']:
                filename = file_result.get('filename', 'Unknown')
                status = file_result.get('status', 'unknown')
                upload_status = file_result.get('upload_status', '')
                asset_id = file_result.get('asset_id', '')
                error = file_result.get('error', '')
                message = file_result.get('message')
 
                # Determine status display
                if status == 'uploaded':
                    if upload_status == 'created':
                        status_display = "<span class='good'>Created</span>"
                    elif upload_status == 'replaced':
                        status_display = "<span style='color: #f59e0b;'>Replaced</span>"
                    elif upload_status == 'duplicate':
                        status_display = "<span style='color: #6b7280;'>Duplicate</span>"
                    else:
                        status_display = "<span class='good'>Uploaded</span>"
                elif status == 'error':
                    status_display = "<span style='color: #dc2626;'>Error</span>"
                elif status == 'skipped':
                    status_display = "<span style='color: #6b7280;'>Skipped</span>"
                else:
                    status_display = status
 
                results_html += (
                    "<tr>"
                    "<td style='padding: 8px; border: 1px solid #ddd;'><span class='mono'>" + html.escape(filename) + "</span></td>"
                    "<td style='padding: 8px; border: 1px solid #ddd;'>" + status_display
                )
                if error:
                    results_html += "<br><small style='color: #991b1b;'>" + html.escape(error[:200]) + "</small>"
                elif message:
                    results_html += "<br><small style='color: #6b7280;'>" + html.escape(message[:200]) + "</small>"
                results_html += "</td>"
                results_html += (
                    "<td style='padding: 8px; border: 1px solid #ddd;'>"
                    + html.escape(asset_id or "-")
                    + "</td>"
                )
                results_html += "</tr>"
            
            results_html += "</tbody></table>"
        
        # Show errors if any
        error_results = [r for r in results['results'] if r['status'] == 'error']
        if error_results:
            errors_html = "<h4>Errors (" + str(len(error_results)) + ")</h4>"
            if len(error_results) > 10:
                errors_html += "<details><summary>Show all errors</summary>"
            errors_html += "<ul style='list-style: none; padding-left: 0;'>"
            for err in error_results:
                error_msg = err.get('error', 'Unknown error') or 'Unknown error'
                errors_html += (
                    "<li style='margin: 8px 0; padding: 8px; background: #fef2f2; border-left: 3px solid #dc2626;'>"
                    "<strong><span class='mono'>" + html.escape(err['filename']) + "</span></strong><br>"
                    "<span style='color: #991b1b;'>" + html.escape(error_msg) + "</span>"
                    "</li>"
                )
            errors_html += "</ul>"
            if len(error_results) > 10:
                errors_html += "</details>"
            results_html += errors_html
        
        # Add pagination controls at bottom
        if total_pages > 1:
            results_html += _build_pagination_html(
                current_page, total_pages, folder_path, patterns_text, update_existing, page_size, "upload"
            )
        
        body = results_html + "<p><a href='/ui/upload'>Back to Upload</a></p>"
        return Response(_page(body, "Upload Results"), status=200)
        
    except Exception as ex:
        body = (
            "<h3>Error</h3>"
            "<p>Error processing folder: <span class='mono'>" + html.escape(str(ex)) + "</span></p>"
            "<p><a href='/ui/upload'>Back to Upload</a></p>"
        )
        return Response(_page(body, "Upload Error"), status=500)


# ---------- automatic upload timer ----------
def run_automatic_upload():
    """Run automatic upload process in background thread."""
    interval = CFG.get("UPLOAD_INTERVAL_SECONDS", 0)
    folder_path = ACTIVE_FOLDER_PATH or CFG.get("UPLOAD_FOLDER_PATH", "")
    
    if interval <= 0:
        return  # Automatic upload disabled
    
    if not folder_path:
        print(f"[AUTO-UPLOAD] Skipping: UPLOAD_FOLDER_PATH not configured")
        return
    
    try:
        _ensure_folder_watch(folder_path)
        print(f"[AUTO-UPLOAD] Starting automatic upload from: {folder_path}")
 
        # Load patterns from config
        patterns_text = ""
        env_lines = []
        for pair in (CFG.get("FILENAME_PATTERNS") or []):
            if isinstance(pair, (list, tuple)) and pair:
                regex = str(pair[0])
                if len(pair) > 1 and pair[1]:
                    regex += f"::fmt={pair[1]}"
                env_lines.append(regex)
        patterns_text = "\n".join(env_lines)
 
        # Create client and process folder
        client = mk_client()
        bulk_check_chunk_size = CFG.get("UPLOAD_BULK_CHECK_CHUNK_SIZE", 50)
        page_size = CFG.get("UPLOAD_PAGE_SIZE", 50)
        STATE_MANAGER.get_store(folder_path)
        aggregate = _drain_folder_chunks(
            folder_path,
            client,
            patterns_text,
            bulk_check_chunk_size,
            page_size,
            update_existing=True,
            force_reprocess=False,
        )
 
        AUTO_STATUS.update({
            "folder": folder_path,
            "last_run": datetime.now(timezone.utc),
            **aggregate,
        })
 
        print(f"[AUTO-UPLOAD] Completed: {aggregate['uploaded']} uploaded, "
              f"{aggregate['created']} created, {aggregate['replaced']} replaced, "
              f"{aggregate['duplicate']} duplicate, {aggregate['errors']} errors, "
              f"pending remaining: {aggregate['pending_remaining']}")
 
    except Exception as ex:
        print(f"[AUTO-UPLOAD] Error: {str(ex)}")
    finally:
        # Schedule next run
        if interval > 0:
            timer = threading.Timer(interval, run_automatic_upload)
            timer.daemon = True
            timer.start()


def start_automatic_upload_timer():
    """Start the automatic upload timer if enabled."""
    interval = CFG.get("UPLOAD_INTERVAL_SECONDS", 0)
    if interval > 0:
        folder_path = CFG.get("UPLOAD_FOLDER_PATH", "")
        if folder_path:
            print(f"[AUTO-UPLOAD] Automatic upload enabled: every {interval} seconds")
            print(f"[AUTO-UPLOAD] Monitoring folder: {folder_path}")
            # Start first run after a short delay
            timer = threading.Timer(5.0, run_automatic_upload)
            timer.daemon = True
            timer.start()
        else:
            print(f"[AUTO-UPLOAD] Warning: UPLOAD_INTERVAL_SECONDS is set but UPLOAD_FOLDER_PATH is not configured")


if __name__ == "__main__":
    print("IMMICH_BASE_URL:", CFG.get("IMMICH_BASE_URL"))
    print("Loaded from:", CFG.get("_LOADED_FROM"))
    
    # Start automatic upload timer if enabled
    start_automatic_upload_timer()
    
    app.run(host="0.0.0.0", port=5000, debug=True)
