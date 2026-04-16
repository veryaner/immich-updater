import hashlib
import json
import os
import tempfile
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple


class StateStore:
    """JSON-backed cache of folder file states."""

    def __init__(self, file_path: str, autosave: bool = True) -> None:
        self.file_path = file_path
        self.autosave = autosave
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        self._lock = threading.Lock()
        self._data: Dict[str, Dict[str, Dict[str, Any]]] = {"files": {}}
        self._load()

    # ---------- helpers ----------

    def _load(self) -> None:
        if not os.path.exists(self.file_path):
            return
        try:
            with open(self.file_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("files"), dict):
                self._data = data
        except Exception:
            # Corrupted file; rename and start fresh
            corrupted_path = self.file_path + ".corrupted"
            try:
                os.replace(self.file_path, corrupted_path)
            except Exception:
                pass
            self._data = {"files": {}}

    def _save(self) -> None:
        fd, tmp_path = tempfile.mkstemp(prefix="state_", suffix=".json", dir=os.path.dirname(self.file_path))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2)

            for attempt in range(5):
                try:
                    os.replace(tmp_path, self.file_path)
                    break
                except OSError as exc:
                    if attempt == 4:
                        raise
                    time.sleep(0.1 * (attempt + 1))
            else:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
        except Exception:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise

    def _maybe_save(self) -> None:
        if self.autosave:
            self._save()

    @staticmethod
    def _norm(path: str) -> str:
        return os.path.abspath(path)

    @staticmethod
    def _starts_with(path: str, folder: str) -> bool:
        path = StateStore._norm(path)
        folder = StateStore._norm(folder)
        if os.name == "nt":
            return path.lower() == folder.lower() or path.lower().startswith(folder.lower() + "\\")
        return path == folder or path.startswith(folder + "/")

    def _get_entry(self, path: str, create: bool = False) -> Optional[Dict[str, Any]]:
        files = self._data.setdefault("files", {})
        entry = files.get(path)
        if entry is None and create:
            entry = {
                "path": path,
                "size": 0,
                "mtime": 0.0,
                "checksum": None,
                "status": "pending",
                "needs_processing": 1,
                "last_processed": 0.0,
                "last_error": None,
            }
            files[path] = entry
        return entry

    # ---------- scanning ----------

    def record_file(self, path: str, size: int, mtime: float, force: bool = False) -> bool:
        norm = self._norm(path)
        with self._lock:
            entry = self._get_entry(norm, create=True)
            needs_processing = False
            if force or entry is None:
                needs_processing = True
            elif entry.get("needs_processing", 1) == 1:
                needs_processing = True
            elif entry.get("size") != size or abs(entry.get("mtime", 0.0) - mtime) > 1e-6:
                needs_processing = True

            entry["size"] = size
            entry["mtime"] = mtime
            if needs_processing:
                entry["needs_processing"] = 1
                entry["status"] = "pending"
            else:
                entry.setdefault("needs_processing", 0)

            self._maybe_save()
            return needs_processing

    def get_pending_page(self, folder_path: str, page: int, page_size: int) -> Tuple[List[Dict[str, Any]], int]:
        norm_folder = self._norm(folder_path)
        with self._lock:
            entries = [
                entry
                for entry in self._data.get("files", {}).values()
                if entry.get("needs_processing", 0) == 1 and self._starts_with(entry["path"], norm_folder)
            ]
            entries.sort(key=lambda e: e.get("mtime", 0.0))
            total = len(entries)
            if total == 0:
                return [], 0
            start = max(0, (page - 1) * page_size)
            end = start + page_size
            page_entries = entries[start:end]
            return page_entries, total

    def get_counts(self, folder_path: str) -> Tuple[int, int]:
        norm_folder = self._norm(folder_path)
        with self._lock:
            files = [entry for entry in self._data.get("files", {}).values() if self._starts_with(entry["path"], norm_folder)]
            known = len(files)
            pending = sum(1 for entry in files if entry.get("needs_processing", 0) == 1)
            return known, pending

    def prune_missing(self, folder_path: str, existing_paths: Iterable[str]) -> None:
        existing_norm = {self._norm(p) for p in existing_paths}
        norm_folder = self._norm(folder_path)
        with self._lock:
            files = self._data.get("files", {})
            to_remove = [path for path in files if self._starts_with(path, norm_folder) and path not in existing_norm]
            for path in to_remove:
                files.pop(path, None)
            if to_remove:
                self._maybe_save()

    # ---------- pending management ----------

    def mark_pending(self, path: str, size: Optional[int] = None, mtime: Optional[float] = None) -> None:
        norm = self._norm(path)
        if not os.path.exists(norm):
            self.remove(norm)
            return
        if size is None or mtime is None:
            stat = os.stat(norm)
            size = stat.st_size
            mtime = stat.st_mtime
        self.record_file(norm, size, mtime, force=True)

    def mark_result(
        self,
        path: str,
        size: int,
        mtime: float,
        checksum: Optional[str],
        status: str,
        error: Optional[str] = None,
    ) -> None:
        norm = self._norm(path)
        with self._lock:
            entry = self._get_entry(norm, create=True)
            entry["size"] = size
            entry["mtime"] = mtime
            entry["checksum"] = checksum
            entry["status"] = status
            entry["needs_processing"] = 0 if status != "error" else 1
            entry["last_processed"] = time.time()
            entry["last_error"] = error
            self._maybe_save()

    def reset_folder(self, folder_path: str) -> None:
        norm_folder = self._norm(folder_path)
        with self._lock:
            for entry in self._data.get("files", {}).values():
                if self._starts_with(entry["path"], norm_folder):
                    entry["needs_processing"] = 1
                    entry["status"] = "pending"
                    entry["last_error"] = None
            self._maybe_save()

    def remove(self, path: str) -> None:
        norm = self._norm(path)
        with self._lock:
            if self._data.get("files", {}).pop(norm, None) is not None:
                self._maybe_save()

    # ---------- utilities ----------

    def set_checksum(self, path: str, checksum: Optional[str]) -> None:
        norm = self._norm(path)
        with self._lock:
            entry = self._get_entry(norm, create=True)
            entry["checksum"] = checksum
            self._maybe_save()

    def close(self) -> None:
        with self._lock:
            if not self.autosave:
                self._save()


class StateStoreManager:
    """Manage per-folder state stores."""

    def __init__(self, cache_dir: str) -> None:
        self.cache_dir = cache_dir
        os.makedirs(self.cache_dir, exist_ok=True)
        self._stores: Dict[str, StateStore] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _norm(path: str) -> str:
        return StateStore._norm(path)

    def _file_for(self, folder_path: str) -> str:
        norm = self._norm(folder_path)
        digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()
        return os.path.join(self.cache_dir, f"state_{digest}.json")

    def get_store(self, folder_path: str) -> StateStore:
        norm = self._norm(folder_path)
        with self._lock:
            store = self._stores.get(norm)
            if store is None:
                store = StateStore(self._file_for(norm))
                self._stores[norm] = store
            return store

    def record_file(self, folder_path: str, path: str, size: int, mtime: float, force: bool = False) -> bool:
        return self.get_store(folder_path).record_file(path, size, mtime, force)

    def get_pending_page(self, folder_path: str, page: int, page_size: int) -> Tuple[List[Dict[str, Any]], int]:
        return self.get_store(folder_path).get_pending_page(folder_path, page, page_size)

    def get_counts(self, folder_path: str) -> Tuple[int, int]:
        return self.get_store(folder_path).get_counts(folder_path)

    def prune_missing(self, folder_path: str, existing_paths: Iterable[str]) -> None:
        self.get_store(folder_path).prune_missing(folder_path, existing_paths)

    def mark_pending(self, folder_path: str, path: str, size: Optional[int] = None, mtime: Optional[float] = None) -> None:
        self.get_store(folder_path).mark_pending(path, size=size, mtime=mtime)

    def mark_result(
        self,
        folder_path: str,
        path: str,
        size: int,
        mtime: float,
        checksum: Optional[str],
        status: str,
        error: Optional[str] = None,
    ) -> None:
        self.get_store(folder_path).mark_result(path, size, mtime, checksum, status, error)

    def reset_folder(self, folder_path: str) -> None:
        self.get_store(folder_path).reset_folder(folder_path)

    def remove(self, folder_path: str, path: str) -> None:
        self.get_store(folder_path).remove(path)

    def set_checksum(self, folder_path: str, path: str, checksum: Optional[str]) -> None:
        self.get_store(folder_path).set_checksum(path, checksum)

    def close_all(self) -> None:
        with self._lock:
            for store in self._stores.values():
                store.close()
            self._stores.clear()
