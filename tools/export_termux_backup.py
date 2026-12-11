#!/usr/bin/env python3
"""Create a private, consistent ZIP backup for importing into Al-Muddhaa Android."""
import argparse, json, os, shutil, sqlite3, tempfile, zipfile
from pathlib import Path
from datetime import datetime

LICENSE_FILES = {
    ".clinic_id", ".clinic_registration.json", ".clinic_trial_state.json",
    ".device_id", ".license_device_id", "clinic_license.json",
    "clinic_trial_token.json", "license_client.json", "license_public.pem",
    "license_state.json",
}
DATA_DIRS = ("photos", "patient_photos", "patient_reports", "fonts")


def main():
    ap = argparse.ArgumentParser(description="Export a safe SQLite/attachments ZIP for Al-Muddhaa Android")
    ap.add_argument("--data-dir", default=os.environ.get("CLINIC_HOME", str(Path.home()/".termux"/"clinic")))
    ap.add_argument("--database", help="Exact database file path; if omitted, choose interactively")
    ap.add_argument("--output", help="Output ZIP path (default: current folder with timestamp)")
    args = ap.parse_args()
    data_dir = Path(args.data_dir).expanduser().resolve()
    if not data_dir.is_dir(): raise SystemExit(f"Data directory not found: {data_dir}")
    candidates = sorted([p for p in data_dir.iterdir() if p.is_file() and p.suffix.lower() in (".db", ".sqlite", ".sqlite3")], key=lambda p:p.stat().st_mtime, reverse=True)
    if args.database:
        db = Path(args.database).expanduser().resolve()
    else:
        if not candidates: raise SystemExit("No .db/.sqlite file found in the data directory")
        print("Available databases:")
        for i,p in enumerate(candidates,1): print(f"  {i}. {p.name} ({p.stat().st_size} bytes)")
        choice = input("Enter the number of the active clinic database: ").strip()
        if not choice.isdigit() or not 1 <= int(choice) <= len(candidates): raise SystemExit("Invalid selection")
        db = candidates[int(choice)-1]
    if not db.is_file(): raise SystemExit(f"Database not found: {db}")
    output = Path(args.output).expanduser() if args.output else Path.cwd()/f"almuddhaa_clinic_backup_{datetime.now():%Y%m%d_%H%M%S}.zip"
    output = output.resolve(); output.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="almuddhaa_backup_") as td:
        tmpdb=Path(td)/"clinic.db"
        src=sqlite3.connect(f"file:{db}?mode=ro",uri=True,timeout=30)
        dst=sqlite3.connect(tmpdb)
        try: src.backup(dst)
        finally: dst.close(); src.close()
        check=sqlite3.connect(tmpdb)
        try:
            integrity=check.execute("PRAGMA integrity_check").fetchone()[0]
            tables={r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally: check.close()
        if integrity.lower()!="ok" or not {"patients","sessions"}.issubset(tables):
            raise SystemExit("The selected file did not pass clinic database validation")
        manifest={"format":"almuddhaa-clinic-backup-v1","created_at":datetime.now().isoformat(timespec="seconds"),"database_original_name":db.name,"includes":[]}
        with zipfile.ZipFile(output,"w",compression=zipfile.ZIP_DEFLATED,compresslevel=6) as z:
            z.write(tmpdb,"clinic.db"); manifest["includes"].append("clinic.db")
            for dirname in DATA_DIRS:
                folder=data_dir/dirname
                if folder.is_dir():
                    for f in folder.rglob("*"):
                        if f.is_file(): z.write(f,Path(dirname)/f.relative_to(folder)); manifest["includes"].append(str(Path(dirname)/f.relative_to(folder)))
            for filename in LICENSE_FILES:
                f=data_dir/filename
                if f.is_file(): z.write(f,filename); manifest["includes"].append(filename)
            z.writestr("backup_manifest.json",json.dumps(manifest,ensure_ascii=False,indent=2))
    print(f"Backup created: {output}")
    print("Contains patient database and available photos/reports/fonts/license state files.")
    print("PRIVATE: do not upload this ZIP to GitHub or send it to anyone; it may contain patient and license data.")

if __name__ == "__main__": main()
