"""Android entry point for the Al-Muddhaa standalone application."""
import os
import sys
import threading
import traceback
from pathlib import Path

_server_thread = None


def start_server(data_dir):
    """Start the clinic's Python HTTP server once, inside the Android app process."""
    global _server_thread
    data = Path(data_dir) / "clinicdata"
    data.mkdir(parents=True, exist_ok=True)
    os.environ["ANDROID_APP"] = "1"
    os.environ["CLINIC_HOME"] = str(data)
    os.environ["CLINIC_DB_PATH"] = str(data / "clinic.db")
    os.environ["PYTHONUNBUFFERED"] = "1"
    log_path = data / "android_startup.log"

    # Seed only the non-secret sample configuration. Never overwrite user data.
    sample = Path(__file__).with_name("license_client.json.example")
    target = data / "license_client.json"
    if sample.exists() and not target.exists():
        target.write_text(sample.read_text(encoding="utf-8"), encoding="utf-8")

    def run():
        try:
            with log_path.open("a", encoding="utf-8") as log:
                log.write("\n--- Al-Muddhaa Android startup ---\n")
                sys.stdout = log
                sys.stderr = log
                import clinic_server
                clinic_server.main()
        except BaseException:
            with log_path.open("a", encoding="utf-8") as log:
                traceback.print_exc(file=log)

    if _server_thread and _server_thread.is_alive():
        return "already_running"
    _server_thread = threading.Thread(target=run, name="ClinicHttpServer", daemon=True)
    _server_thread.start()
    return "started"
