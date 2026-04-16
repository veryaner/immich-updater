import os
import threading
from typing import Optional

try:
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer
except Exception:  # pragma: no cover - watchdog may be unavailable
    FileSystemEventHandler = object  # type: ignore
    Observer = None


class FolderWatchService:
    """Monitor a folder and mark files as pending in the state store."""

    def __init__(self, folder_path: str, state_manager, recursive: bool = True) -> None:
        self._folder = os.path.abspath(folder_path)
        self._state_manager = state_manager
        self._recursive = recursive
        self._observer: Optional[Observer] = None
        self._lock = threading.Lock()

    @property
    def is_available(self) -> bool:
        return Observer is not None

    def start(self) -> None:
        if Observer is None:
            return
        with self._lock:
            if self._observer is not None:
                return
            handler = _WatchHandler(self._state_manager, self._folder)
            observer = Observer()
            observer.schedule(handler, self._folder, recursive=self._recursive)
            observer.daemon = True
            observer.start()
            self._observer = observer

    def stop(self) -> None:
        if Observer is None:
            return
        with self._lock:
            if self._observer is not None:
                self._observer.stop()
                self._observer.join(timeout=2.0)
                self._observer = None

    def restart(self, folder_path: str) -> None:
        new_root = os.path.abspath(folder_path)
        if new_root == self._folder and self._observer is not None:
            return
        self.stop()
        self._folder = new_root
        self.start()


class _WatchHandler(FileSystemEventHandler):
    def __init__(self, state_manager, folder_path: str) -> None:
        super().__init__()
        self._state_manager = state_manager
        self._folder = folder_path

    def on_created(self, event):  # type: ignore[override]
        if event.is_directory:
            return
        self._state_manager.mark_pending(self._folder, event.src_path)

    def on_modified(self, event):  # type: ignore[override]
        if event.is_directory:
            return
        self._state_manager.mark_pending(self._folder, event.src_path)

    def on_moved(self, event):  # type: ignore[override]
        if event.is_directory:
            return
        self._state_manager.remove(self._folder, event.src_path)
        self._state_manager.mark_pending(self._folder, event.dest_path)

    def on_deleted(self, event):  # type: ignore[override]
        if event.is_directory:
            return
        self._state_manager.remove(self._folder, event.src_path)
