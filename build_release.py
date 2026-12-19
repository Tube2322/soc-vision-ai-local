"""Build clean deployment ZIP and manifest.json for SOC Vision AI — Local Edition.
Packages ONLY the whitelisted runtime files (UPDATABLE_FILES) — never config.json, DBs, or __pycache__.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import zipfile
from datetime import datetime, timezone

ROOT_DIR = os.path.dirname(os.path.abspath(__file__))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from config_manager import APP_VERSION
from updater import UPDATABLE_FILES

ZIP_PREFIX = "SOC-Vision-AI-Local"
DEFAULT_GITHUB_REPO = "Tube2322/soc-vision-ai-local"


def build_release(zip_url="", notes="", repo=DEFAULT_GITHUB_REPO):
    dist_dir = os.path.join(ROOT_DIR, "dist")
    os.makedirs(dist_dir, exist_ok=True)
    zip_path = os.path.join(dist_dir, "SOC-Vision-AI-Local.zip")
    manifest_path = os.path.join(dist_dir, "manifest.json")

    files_sorted = sorted(UPDATABLE_FILES)
    missing = [rel for rel in files_sorted if not os.path.isfile(os.path.join(ROOT_DIR, *rel.split("/")))]
    if missing:
        raise FileNotFoundError(f"Missing runtime files: {', '.join(missing)}")

    tmp_zip = zip_path + ".tmp"
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel in files_sorted:
            src = os.path.join(ROOT_DIR, *rel.split("/"))
            arcname = f"{ZIP_PREFIX}/{rel}"
            zf.write(src, arcname)
    os.replace(tmp_zip, zip_path)

    with open(zip_path, "rb") as f:
        zip_bytes = f.read()
    sha256 = hashlib.sha256(zip_bytes).hexdigest().lower()

    manifest = {
        "version": APP_VERSION,
        "zip_url": zip_url or f"https://github.com/{repo}/releases/latest/download/SOC-Vision-AI-Local.zip",
        "sha256": sha256,
        "notes": notes or f"SOC Vision AI Local Edition v{APP_VERSION}",
        "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    tmp_manifest = manifest_path + ".tmp"
    with open(tmp_manifest, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    os.replace(tmp_manifest, manifest_path)

    print(f"Built {zip_path} ({len(files_sorted)} files, {len(zip_bytes):,} bytes)")
    print(f"SHA-256: {sha256}")
    print(f"Manifest: {manifest_path} (version={APP_VERSION})")
    return zip_path, manifest_path, sha256


def publish_github_release(zip_path, manifest_path, repo=DEFAULT_GITHUB_REPO, notes=""):
    tag = f"v{APP_VERSION}"
    view = subprocess.run(
        ["gh", "release", "view", tag, "--repo", repo],
        capture_output=True,
        text=True,
    )
    if view.returncode == 0:
        cmd = ["gh", "release", "upload", tag, zip_path, manifest_path, "--repo", repo, "--clobber"]
        action = "Uploaded assets to"
    else:
        rel_notes = notes or f"SOC Vision AI Local Edition v{APP_VERSION}"
        cmd = [
            "gh", "release", "create", tag, zip_path, manifest_path,
            "--repo", repo,
            "--title", f"SOC Vision AI Local v{APP_VERSION}",
            "--notes", rel_notes,
        ]
        action = "Created"
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"gh release failed: {(res.stderr or res.stdout).strip()}")
    print(f"{action} GitHub Release {repo}@{tag}")
    if res.stdout.strip():
        print(res.stdout.strip())


def main():
    ap = argparse.ArgumentParser(description="Build SOC-Vision-AI-Local.zip + manifest.json")
    ap.add_argument("--zip-url", default="", help="Download URL for SOC-Vision-AI-Local.zip in manifest.json")
    ap.add_argument("--notes", default="", help="Short release notes for manifest.json")
    ap.add_argument("--repo", default=DEFAULT_GITHUB_REPO, help="GitHub repo (owner/name) for default URL & publish")
    ap.add_argument("--publish", action="store_true", help="Publish ZIP + manifest.json to GitHub Releases via gh CLI")
    args = ap.parse_args()
    zip_path, manifest_path, _ = build_release(zip_url=args.zip_url, notes=args.notes, repo=args.repo)
    if args.publish:
        publish_github_release(zip_path, manifest_path, repo=args.repo, notes=args.notes)


if __name__ == "__main__":
    main()
