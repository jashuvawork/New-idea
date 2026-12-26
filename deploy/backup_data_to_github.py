#!/usr/bin/env python3
"""Copy every file under the server's data folder to the private backup repo (AWS shutdown, Dec 2026).

Run on the EC2 server by .github/workflows/backup-data-ec2.yml (no SSH needed):

  prepare  list what is on disk (sizes per folder, radar ZIPs with SHA-256, free disk),
           make a one-off SSH key on the server and print only its PUBLIC half, so the
           owner's private repo can accept a push from this server (deploy key).
  push     pack every file into .tar.xz parts under 95 MB, write a manifest, push them to
           jashuvawork/nexusquant-backup under server-data/<date>/, then delete the key.

Never copied: .env files, keys and certificates, and any file whose text holds a login
token or API secret (listed by name in the manifest). Radar ZIPs already in the backup
repo with the same SHA-256 are listed but not copied twice. Read-only on the data: the
running bot, its settings and its files are not touched.
"""

from __future__ import annotations

import hashlib
import io
import json
import lzma
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))
BASE = Path(os.environ.get("NQ_BACKUP_BASE") or "/opt/nexusquant")
ROOTS = [BASE / "data", BASE / "daily-capital.book"]
KEY = Path(os.environ.get("NQ_BACKUP_KEY") or "/root/.ssh/nq_backup_ed25519")
REPO = "jashuvawork/nexusquant-backup"
WORK = Path(os.environ.get("NQ_BACKUP_WORK") or "/var/tmp/nq-backup-work")
PART_BYTES = 95 * 1024 * 1024
PUSH_BYTES = 900 * 1024 * 1024
SKIP_NAMES = re.compile(r"(^\.env|\.env$|\.pem$|\.key$|\.p12$|id_rsa|id_ed25519|credentials)", re.I)
SECRET = re.compile(
    rb"(access_?token|refresh_?token|api_?secret|client_?secret|aws_secret|"
    rb"authorization\"?\s*[:=]\s*\"?bearer|UPSTOX_API_SECRET|SYNC_KEY)",
    re.I,
)
SCAN_LIMIT = 64 * 1024 * 1024


def log(msg: str) -> None:
    print(msg, flush=True)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def all_files() -> list[Path]:
    out: list[Path] = []
    for root in ROOTS:
        if root.is_file():
            out.append(root)
        elif root.is_dir():
            for dirpath, _dirs, files in os.walk(root):
                for name in files:
                    p = Path(dirpath) / name
                    if p.is_file() and not p.is_symlink():
                        out.append(p)
    return sorted(out)


def has_secret(path: Path) -> bool:
    try:
        if path.suffix.lower() == ".zip":
            with zipfile.ZipFile(path) as z:
                for info in z.infolist():
                    with z.open(info) as member:
                        tail = b""
                        while True:
                            chunk = member.read(8 << 20)
                            if not chunk:
                                break
                            if SECRET.search(tail + chunk):
                                return True
                            tail = chunk[-64:]
            return False
        if path.stat().st_size > SCAN_LIMIT:
            with path.open("rb") as f:
                while True:
                    chunk = f.read(8 << 20)
                    if not chunk:
                        return False
                    if SECRET.search(chunk):
                        return True
        return bool(SECRET.search(path.read_bytes()))
    except zipfile.BadZipFile:
        return bool(SECRET.search(path.read_bytes()))


def git(*args: str, cwd: Path | None = None) -> str:
    env = dict(os.environ)
    env["GIT_SSH_COMMAND"] = (
        f"ssh -i {KEY} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20"
    )
    r = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {r.stderr.strip()[-400:]}")
    return r.stdout


def reachable(host: str, port: int) -> bool:
    import socket

    try:
        with socket.create_connection((host, port), timeout=8):
            return True
    except OSError:
        return False


def prepare() -> None:
    files = all_files()
    total = sum(p.stat().st_size for p in files)
    per_dir: dict[str, list[int]] = {}
    for p in files:
        rel = p.relative_to(BASE)
        top = "/".join(rel.parts[:3]) if len(rel.parts) > 3 else "/".join(rel.parts[:-1]) or str(rel)
        n = per_dir.setdefault(top, [0, 0])
        n[0] += 1
        n[1] += p.stat().st_size
    log(f"FILES {len(files)} TOTAL_MB {total / 1e6:.1f}")
    for k, (n, b) in sorted(per_dir.items(), key=lambda kv: -kv[1][1])[:60]:
        log(f"DIR {k} files={n} mb={b / 1e6:.1f}")
    zips = [p for p in files if p.name.startswith("radar-") and p.suffix == ".zip"]
    log(f"RADAR_ZIPS {len(zips)} first={zips[0].name if zips else '-'} last={zips[-1].name if zips else '-'}")
    du = shutil.disk_usage(WORK.parent if WORK.parent.exists() else "/")
    log(f"FREE_DISK_MB {du.free / 1e6:.0f}")
    log(f"GITHUB_22 {reachable('github.com', 22)} GITHUB_443 {reachable('ssh.github.com', 443)}")
    KEY.parent.mkdir(mode=0o700, exist_ok=True)
    if not KEY.exists():
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "nq-backup-ec2", "-f", str(KEY)],
            check=True,
        )
    log("PUBKEY " + KEY.with_suffix(".pub").read_text().strip())


def push() -> None:
    if not KEY.exists():
        raise SystemExit("no backup key on this server: run the prepare step first")
    stamp = datetime.now(IST).strftime("%Y-%m-%d")
    if WORK.exists():
        shutil.rmtree(WORK)
    WORK.mkdir(parents=True)
    remote = f"git@github.com:{REPO}.git"
    if not reachable("github.com", 22):
        remote = f"ssh://git@ssh.github.com:443/{REPO}.git"
    remote = os.environ.get("NQ_BACKUP_REMOTE") or remote  # tests only
    repo = WORK / "repo"
    git("clone", "--depth", "1", "--filter=blob:none", remote, str(repo))
    git("config", "user.name", "NexusQuant EC2 backup", cwd=repo)
    git("config", "user.email", "nq-backup@localhost", cwd=repo)
    known: dict[str, str] = {}
    try:
        manifest = json.loads((repo / "radar" / "manifest.json").read_text())
        # {"radar-2026-11-02": {"zipSha256": ..., "zipBytes": ...}, ...}
        for day, row in (manifest.items() if isinstance(manifest, dict) else []):
            if isinstance(row, dict) and row.get("zipSha256"):
                known[f"{day}.zip"] = str(row["zipSha256"])
    except Exception as exc:  # the manifest only saves re-copying; never fatal
        log(f"WARN radar manifest unreadable: {exc}")

    files = all_files()
    entries, skipped, already, copy = [], [], [], []
    for p in files:
        rel = str(p.relative_to(BASE))
        size = p.stat().st_size
        if SKIP_NAMES.search(p.name):
            skipped.append({"path": rel, "why": "secret file type"})
            continue
        if p.name in known and size > 0 and sha256(p) == known[p.name]:
            already.append(rel)
            continue
        if has_secret(p):
            skipped.append({"path": rel, "why": "holds a token or secret"})
            continue
        copy.append(p)
        entries.append({"path": rel, "bytes": size, "sha256": sha256(p)})

    out = repo / "server-data" / stamp
    out.mkdir(parents=True, exist_ok=True)
    raw = WORK / "data.tar"
    with tarfile.open(raw, "w") as tar:
        for p in copy:
            tar.add(p, arcname=str(p.relative_to(BASE)), recursive=False)
    xz = WORK / "data.tar.xz"
    with raw.open("rb") as src, lzma.open(xz, "wb", preset=6) as dst:
        shutil.copyfileobj(src, dst, 8 << 20)
    raw.unlink()
    parts = []
    with xz.open("rb") as f:
        i = 0
        while True:
            chunk = f.read(PART_BYTES)
            if not chunk:
                break
            name = f"data.tar.xz.part{i:03d}"
            (out / name).write_bytes(chunk)
            parts.append({"file": name, "bytes": len(chunk), "sha256": hashlib.sha256(chunk).hexdigest()})
            i += 1
    whole = sha256(xz)
    xz.unlink()
    manifest_out = {
        "takenAtIst": datetime.now(IST).isoformat(timespec="seconds"),
        "source": "EC2 /opt/nexusquant/data + daily-capital.book",
        "filesOnServer": len(files),
        "filesCopied": len(entries),
        "bytesCopied": sum(e["bytes"] for e in entries),
        "archiveSha256": whole,
        "parts": parts,
        "alreadyInRepo": already,
        "notCopied": skipped,
        "files": entries,
        "restore": "cat data.tar.xz.part* > data.tar.xz && sha256sum data.tar.xz && tar -xJf data.tar.xz",
    }
    (out / "MANIFEST.json").write_text(json.dumps(manifest_out, indent=1))
    (out / "README.md").write_text(
        f"# Server data, {stamp}\n\n"
        "Every file from the AWS server's data folder (`/opt/nexusquant/data`) and the daily capital book, "
        "taken before the AWS shutdown.\n\n"
        "Restore:\n\n```bash\ncat data.tar.xz.part* > data.tar.xz\nsha256sum data.tar.xz   # must match archiveSha256 in MANIFEST.json\n"
        "tar -xJf data.tar.xz     # recreates data/... and daily-capital.book\n```\n\n"
        "`MANIFEST.json` lists every file with its size and SHA-256, the radar ZIPs already in `radar/` "
        "(same SHA-256, not copied twice), and files left out because they hold a token or secret.\n"
    )
    batch: list[str] = ["MANIFEST.json", "README.md"]
    batch_bytes = 0
    n_push = 0

    def _commit_push(names: list[str]) -> None:
        nonlocal n_push
        git("add", *[f"server-data/{stamp}/{n}" for n in names], cwd=repo)
        n_push += 1
        git("commit", "-q", "-m", f"Server data backup {stamp} (part {n_push})", cwd=repo)
        git("push", "-q", "origin", "HEAD:main", cwd=repo)

    for part in parts:
        if batch and batch_bytes + part["bytes"] > PUSH_BYTES:
            _commit_push(batch)
            batch, batch_bytes = [], 0
        batch.append(part["file"])
        batch_bytes += part["bytes"]
    if batch:
        _commit_push(batch)
    log(
        f"PUSHED commits={n_push} filesCopied={len(entries)} mb={manifest_out['bytesCopied'] / 1e6:.1f} "
        f"parts={len(parts)} alreadyInRepo={len(already)} notCopied={len(skipped)}"
    )
    for s in skipped[:40]:
        log(f"NOT_COPIED {s['path']} ({s['why']})")
    shutil.rmtree(WORK, ignore_errors=True)
    for k in (KEY, KEY.with_suffix(".pub")):
        try:
            k.unlink()
        except FileNotFoundError:
            pass
    log("KEY_DELETED")


if __name__ == "__main__":
    step = sys.argv[1] if len(sys.argv) > 1 else ""
    t0 = time.time()
    if step == "prepare":
        prepare()
    elif step == "push":
        push()
    else:
        raise SystemExit("usage: backup_data_to_github.py prepare|push")
    log(f"DONE {step} in {time.time() - t0:.0f}s")
