import time
from django.core.management.base import BaseCommand
from siteoptapp.file_watcher import start_directory_watcher
from siteoptapp.file_events import notify_directory_changed


class Command(BaseCommand):
    help = "Watch project files for changes"

    def handle(self, *args, **options):
        def notify(directory):
            self.stdout.write(f"Directory changed: {directory}")
            notify_directory_changed(directory)
        observer, handler = start_directory_watcher("/app/work_container", notify)
        self.stdout.write("Watching /app/work_container")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            handler.stop()
            observer.stop()
            observer.join()
