"""Prepare an SD card / folder with a CustomOtterControl-importable provisioning bundle."""

from __future__ import annotations

import datetime
import hashlib
import io
import json
import os
import subprocess
import urllib.request
import zipfile
from pathlib import Path

COLLABORA_FDROID_BASE = "https://www.collaboraoffice.com/downloads/fdroid/repo/"
COLLABORA_FDROID_INDEX_URL = COLLABORA_FDROID_BASE + "index-v1.jar"
COLLABORA_FDROID_FINGERPRINT = "573258C84E149B5F4D9299E7434B2B69A8410372921D4AE586BA91EC767892CC"
COLLABORA_PACKAGE = "com.collabora.libreoffice"


def resolve_collabora_fdroid_apk(arch: str = "arm64-v8a") -> dict:
    """Resolve the latest stable Collabora Office APK metadata from Collabora's official F-Droid repo."""
    req = urllib.request.Request(COLLABORA_FDROID_INDEX_URL, headers={"User-Agent": "VAU7OS-GUI-Installer"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = resp.read()
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        index = json.loads(zf.read("index-v1.json").decode("utf-8"))

    versions = index.get("packages", {}).get(COLLABORA_PACKAGE, [])
    if not versions:
        raise RuntimeError(f"Package '{COLLABORA_PACKAGE}' not found in Collabora F-Droid index.")

    # Prefer dedicated single-arch build (e.g. arm64-v8a ~260 MB) over universal (~840 MB)
    exact = [v for v in versions if v.get("nativecode") == [arch]]
    compatible = [v for v in versions if arch in (v.get("nativecode") or [])]
    candidates = exact or compatible or versions
    chosen = max(candidates, key=lambda v: int(v.get("versionCode", 0)))
    apk_name = chosen["apkName"]
    return {
        "package": COLLABORA_PACKAGE,
        "version_name": str(chosen.get("versionName", "?")),
        "version_code": int(chosen.get("versionCode", 0)),
        "apk_name": apk_name,
        "url": COLLABORA_FDROID_BASE + apk_name,
        "size": int(chosen.get("size", 0)),
        "hash_type": str(chosen.get("hashType", "sha256")).lower(),
        "hash": str(chosen.get("hash", "")).lower(),
        "nativecode": list(chosen.get("nativecode") or []),
    }


def download_collabora_fdroid_apk(dest_dir: Path, log, progress) -> tuple[Path, str]:
    """Download the official Collabora Office arm64-v8a APK directly from Collabora and verify SHA-256."""
    from . import device_ops as ops

    meta = resolve_collabora_fdroid_apk("arm64-v8a")
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / meta["apk_name"]
    log(
        f"Collabora Office {meta['version_name']} ({meta['size'] / (1024 * 1024):.1f} MB) "
        f"from official F-Droid repo: {meta['url']}"
    )
    if target.exists() and meta["hash_type"] == "sha256" and meta["hash"]:
        if sha256_file(target).lower() == meta["hash"]:
            log(f"Cached APK verified (SHA-256 match): {target.name}")
            progress(1.0, target.name)
            return target, meta["package"]
    ops.download_file(meta["url"], target, log, progress)
    if meta["hash_type"] == "sha256" and meta["hash"]:
        actual = sha256_file(target).lower()
        if actual != meta["hash"]:
            target.unlink(missing_ok=True)
            raise RuntimeError(f"SHA-256 mismatch for {target.name}: expected {meta['hash']}, got {actual}")
        log(f"SHA-256 verified against Collabora F-Droid index: {actual}")
    else:
        log("Warning: F-Droid index did not provide a SHA-256 digest; skipping hash compare.", "WARN")
    return target, meta["package"]


def resolve_github_release_apk(
    repo: str,
    package: str,
    prefer_substrings: tuple[str, ...] = ("arm64", "universal"),
) -> dict:
    """Resolve the latest APK asset from a GitHub repository's releases (including prereleases fallback)."""
    for endpoint in (f"https://api.github.com/repos/{repo}/releases/latest", f"https://api.github.com/repos/{repo}/releases"):
        req = urllib.request.Request(
            endpoint,
            headers={"User-Agent": "VAU7OS-GUI-Installer", "Accept": "application/vnd.github+json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=25) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and endpoint.endswith("/latest"):
                continue
            raise
        releases = [payload] if isinstance(payload, dict) else list(payload)
        for rel in releases:
            apks = [a for a in rel.get("assets", []) if str(a.get("name", "")).lower().endswith(".apk")]
            if not apks:
                continue
            chosen = None
            for sub in prefer_substrings:
                matches = [a for a in apks if sub.lower() in str(a.get("name", "")).lower()]
                if matches:
                    chosen = matches[0]
                    break
            if chosen is None:
                chosen = apks[0]
            return {
                "repo": repo,
                "package": package,
                "tag": str(rel.get("tag_name", "?")),
                "apk_name": str(chosen["name"]),
                "url": str(chosen["browser_download_url"]),
                "size": int(chosen.get("size", 0)),
            }
    raise RuntimeError(f"No APK asset found in GitHub releases for '{repo}'.")


def download_github_release_apk(
    repo: str,
    package: str,
    prefer_substrings: tuple[str, ...],
    dest_dir: Path,
    log,
    progress,
) -> tuple[Path, str]:
    """Download an official upstream APK from GitHub Releases into dest_dir."""
    from . import device_ops as ops

    meta = resolve_github_release_apk(repo, package, prefer_substrings)
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / meta["apk_name"]
    log(
        f"{repo} {meta['tag']} ({meta['size'] / (1024 * 1024):.1f} MB) -> {meta['url']}"
    )
    if target.exists() and meta["size"] > 0 and target.stat().st_size == meta["size"]:
        log(f"Cached APK ready: {target.name} (SHA-256 {sha256_file(target)[:16]}...)")
        progress(1.0, target.name)
        return target, meta["package"]
    ops.download_file(meta["url"], target, log, progress)
    log(f"SHA-256 of {target.name}: {sha256_file(target)}")
    return target, meta["package"]


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def detect_removable_drives() -> list[str]:
    drives: list[str] = []
    if os.name == "nt":
        ps = "Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=2' | ForEach-Object { $_.DeviceID + '\\' }"
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                                 capture_output=True, text=True, timeout=15).stdout
            drives = [ln.strip() for ln in out.splitlines() if ln.strip()]
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        user = os.environ.get("USER", "")
        for base in (f"/media/{user}", f"/run/media/{user}", "/mnt"):
            if os.path.isdir(base):
                for name in sorted(os.listdir(base)):
                    full = os.path.join(base, name)
                    if os.path.ismount(full):
                        drives.append(full)
    return drives


def build_sd_provisioning_bundle(
    target_dir: Path,
    bundle_name: str,
    apk_entries: list[dict],
    file_entries: list[dict],
    log,
    progress,
    extra_files: list[Path] | None = None,
) -> Path:
    """Write vau7os_bundle.zip (manifest v2, same schema as create_vau7os_bundle.py).

    apk_entries:  {"path": Path, "package": str, "mandatory": bool}
    file_entries: {"path": Path, "target_path": "/absolute/device/path", "overwrite": bool}
    """
    target_dir.mkdir(parents=True, exist_ok=True)
    apps_manifest, files_manifest, zip_items = [], [], []

    used: set[str] = set()
    for entry in apk_entries:
        p = Path(entry["path"])
        arc = p.name if p.name not in used else f"{len(used)}_{p.name}"
        used.add(arc)
        zip_items.append((p, f"apps/{arc}"))
        apps_manifest.append({
            "name": p.stem, "package": entry.get("package", ""), "file": f"apps/{arc}",
            "sha256": sha256_file(p), "mandatory": bool(entry.get("mandatory", True)),
        })

    for idx, entry in enumerate(file_entries):
        p = Path(entry["path"])
        target = entry["target_path"]
        if not target.startswith("/"):
            raise ValueError(f"Zielpfad muss absolut sein: {target}")
        children = sorted(c for c in p.rglob("*") if c.is_file()) if p.is_dir() else [p]
        for child in children:
            rel = child.relative_to(p).as_posix() if p.is_dir() else child.name
            src = f"files/{idx}/{rel}"
            zip_items.append((child, src))
            files_manifest.append({
                "description": f"{p.name}/{rel}" if p.is_dir() else p.name,
                "source": src,
                "target_path": f"{target.rstrip('/')}/{rel}" if p.is_dir() else target,
                "sha256": sha256_file(child),
                "overwrite": bool(entry.get("overwrite", True)),
            })

    manifest = {
        "version": 2,
        "bundle_name": bundle_name,
        "created_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "apps": apps_manifest,
        "files": files_manifest,
    }

    bundle = target_dir / "vau7os_bundle.zip"
    total = max(len(zip_items), 1)
    with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, indent=2) + "\n")
        for i, (src, arc) in enumerate(zip_items, 1):
            log(f"Packe {arc}")
            ctype = zipfile.ZIP_STORED if arc.endswith(".apk") else zipfile.ZIP_DEFLATED
            zf.write(src, arc, compress_type=ctype)
            progress(i / total, f"{i}/{total}")

    copied = []
    for extra in extra_files or []:
        dest = target_dir / Path(extra).name
        dest.write_bytes(Path(extra).read_bytes())
        copied.append(dest)
        log(f"Copied: {dest.name}")

    sums = [f"{sha256_file(bundle)}  {bundle.name}"] + [f"{sha256_file(c)}  {c.name}" for c in copied]
    (target_dir / "SHA256SUMS").write_text("\n".join(sums) + "\n", encoding="utf-8")

    (target_dir / "README_CUSTOMOTTER_IMPORT.txt").write_text(
        "VAU7OS Provisioning Bundle\n"
        "===========================\n"
        "1. Insert the SD card (or copy the folder) into the SHIFTphone 8 running VAU7OS.\n"
        "2. Open CustomOtterControl -> choose SD Card Import / Provisioning.\n"
        "3. Select vau7os_bundle.zip. The app verifies every file against the SHA-256 checksums\n"
        "   in manifest.json before installing apps or copying files.\n"
        "4. Apps marked 'mandatory' are treated as required updates.\n"
        f"\nBundle: {bundle_name}\nApps: {len(apps_manifest)}  Files: {len(files_manifest)}\n",
        encoding="utf-8",
    )
    log(f"Bundle ready: {bundle} ({bundle.stat().st_size} bytes)")
    return bundle


def inspect_ota_zip(ota_zip: Path) -> dict:
    """Validate an A/B OTA ZIP and extract key metadata from META-INF/com/android/metadata."""
    if not ota_zip.is_file():
        raise FileNotFoundError(f"OTA ZIP not found: {ota_zip}")
    if not zipfile.is_zipfile(ota_zip):
        raise ValueError(f"Not a valid ZIP archive: {ota_zip.name}")
    with zipfile.ZipFile(ota_zip, "r") as zf:
        names = set(zf.namelist())
        if "payload.bin" not in names or "payload_properties.txt" not in names:
            raise ValueError(
                f"{ota_zip.name} is missing payload.bin or payload_properties.txt (not an A/B OTA ZIP)."
            )
        pinfo = zf.getinfo("payload.bin")
        if pinfo.compress_type != zipfile.ZIP_STORED:
            raise ValueError(
                f"payload.bin inside {ota_zip.name} must be uncompressed (ZIP_STORED) for UpdateEngine streaming."
            )
        meta: dict[str, str] = {}
        if "META-INF/com/android/metadata" in names:
            raw_meta = zf.read("META-INF/com/android/metadata").decode("utf-8", errors="ignore")
            for line in raw_meta.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    meta[k.strip()] = v.strip()
        return {
            "filename": ota_zip.name,
            "size": ota_zip.stat().st_size,
            "payload_size": pinfo.file_size,
            "post_build": meta.get("post-build", ""),
            "post_timestamp": meta.get("post-timestamp", ""),
            "post_sdk_level": meta.get("post-sdk-level", ""),
            "security_patch": meta.get("post-security-patch-level", ""),
        }


def resolve_sd_ota_dir(target_dir: Path) -> Path:
    """Place staged OTAs under <SD>/vau7os/ota/ (avoiding double vau7os/vau7os)."""
    if target_dir.name.lower() == "vau7os":
        return target_dir / "ota"
    return target_dir / "vau7os" / "ota"


def stage_os_ota_to_sd(target_dir: Path, ota_zip: Path, log, progress) -> Path:
    """Copy a validated A/B OTA ZIP to <target_dir>/vau7os/ota/ with SHA256SUMS and ota_info.json."""
    meta = inspect_ota_zip(ota_zip)
    ota_dir = resolve_sd_ota_dir(target_dir)
    ota_dir.mkdir(parents=True, exist_ok=True)
    dest = ota_dir / "vau7os_otter-ota.zip"
    total = max(int(meta["size"]), 1)
    log(
        f"Staging OS OTA ({meta['size'] / (1024 * 1024):.1f} MB) -> {dest} "
        f"[patch={meta['security_patch'] or '?'}, ts={meta['post_timestamp'] or '?'}]"
    )
    h = hashlib.sha256()
    copied = 0
    with ota_zip.open("rb") as src, dest.open("wb") as out:
        while True:
            chunk = src.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
            h.update(chunk)
            copied += len(chunk)
            progress(min(copied / total, 1.0), f"OTA: {copied / (1024 * 1024):.0f}/{total / (1024 * 1024):.0f} MB")
    digest = h.hexdigest()
    (ota_dir / "SHA256SUMS").write_text(f"{digest}  {dest.name}\n", encoding="utf-8")
    info = {
        "filename": dest.name,
        "size": meta["size"],
        "sha256": digest,
        "post_build": meta["post_build"],
        "post_timestamp": meta["post_timestamp"],
        "security_patch": meta["security_patch"],
        "staged_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    (ota_dir / "ota_info.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    progress(1.0, f"{dest.name}: done")
    log(f"OS OTA ready on SD card: {dest} (sha256={digest[:16]}...)")
    return dest


def download_latest_ota_for_sd(dest_dir: Path, log, progress) -> Path:
    """Download the latest vau7os_otter-ota.zip (+ SHA256SUMS) from GitHub and verify SHA-256."""
    from . import device_ops as ops

    dest_dir.mkdir(parents=True, exist_ok=True)
    release = ops.fetch_release(None)
    tag = release.get("tag_name", "?")
    if release.get("prerelease"):
        log(f"Note: {tag} is a semi-tested pre-release.", "WARN")
    assets = {a["name"]: a for a in release.get("assets", [])}
    ota_name = "vau7os_otter-ota.zip"
    if ota_name not in assets:
        raise ops.OperationError(f"Release {tag} does not contain {ota_name}.")

    expected_sha = ""
    if "SHA256SUMS" in assets:
        sums_path = dest_dir / "SHA256SUMS"
        ops.download_file(assets["SHA256SUMS"]["browser_download_url"], sums_path, log, progress)
        for line in sums_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.strip().split()
            if len(parts) == 2 and parts[1].lstrip("*") == ota_name:
                expected_sha = parts[0].lower()
                break

    ota_path = dest_dir / ota_name
    size = int(assets[ota_name]["size"])
    if ota_path.is_file() and ota_path.stat().st_size == size and expected_sha:
        actual = sha256_file(ota_path).lower()
        if actual == expected_sha:
            log(f"Cached {ota_name} verified against SHA256SUMS ({tag}).")
            inspect_ota_zip(ota_path)
            progress(1.0, ota_name)
            return ota_path

    log(f"Downloading {ota_name} from {tag} ({size / (1024 * 1024):.1f} MB) ...")
    ops.download_file(assets[ota_name]["browser_download_url"], ota_path, log, progress)
    if expected_sha:
        actual = sha256_file(ota_path).lower()
        if actual != expected_sha:
            ota_path.unlink(missing_ok=True)
            raise ops.OperationError(f"SHA-256 mismatch for {ota_name}: expected {expected_sha}, got {actual}")
        log(f"SHA-256 verified for {ota_name}: {actual}")
    inspect_ota_zip(ota_path)
    return ota_path

