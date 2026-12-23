import threading
from pathlib import Path

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer


class DirectoryChangeHandler(FileSystemEventHandler):
    def __init__(self, notify_callback, debounce_seconds=0.5):
        super().__init__()
        self.notify_callback = notify_callback
        self.debounce_seconds = debounce_seconds
        self._timers = {}
        self._lock = threading.Lock()

    def on_any_event(self, event):
        if event.is_directory:
            return
        if event.event_type not in {"created", "modified", "deleted", "moved"}:
            return
        directories = {str(Path(event.src_path).parent)}
        if event.event_type == "moved":
            directories.add(str(Path(event.dest_path).parent))
        for directory in directories:
            self._schedule_notification(directory)

    def _schedule_notification(self, directory):
        with self._lock:
            previous_timer = self._timers.pop(directory, None)
            if previous_timer is not None:
                previous_timer.cancel()

            timer = threading.Timer(
                self.debounce_seconds,
                self._notify,
                args=(directory,),
            )
            timer.daemon = True
            self._timers[directory] = timer
            timer.start()

    def _notify(self, directory):
        with self._lock:
            self._timers.pop(directory, None)
        self.notify_callback(directory)

    def stop(self):
        with self._lock:
            for timer in self._timers.values():
                timer.cancel()
            self._timers.clear()


def start_directory_watcher(directory, notify_callback):
    handler = DirectoryChangeHandler(notify_callback)
    observer = Observer()
    observer.schedule(handler, directory, recursive=True)
    observer.start()
    return observer, handler
