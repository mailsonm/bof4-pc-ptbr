#!/usr/bin/env python3
"""Build Breath_of_Fire_IV_PTBR_Manual_v2.0.0.zip locally and optionally upload to Nexus Mods v3 API."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import struct
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
PATCHER_DIR = REPO_ROOT / "patcher"
if str(PATCHER_DIR) not in sys.path:
    sys.path.insert(0, str(PATCHER_DIR))

from patcher import BoF4Patcher  # noqa: E402

DEFAULT_GAME_DIR = "/home/mailson/Games/breath-of-fire-iv/drive_c/GOG Games/Breath of Fire IV"
DEFAULT_OUTPUT_ZIP = (
    "/home/mailson/.gemini/antigravity/scratch/bof4-nexus-mod/nexus_release/"
    "Breath_of_Fire_IV_PTBR_Manual_v2.0.0.zip"
)
DEFAULT_FILE_ID = "8328780"
DEFAULT_VERSION = "2.0.0"
DEFAULT_CATEGORY = "optional"
API_BASE = "https://api.nexusmods.com/v3"

MANUAL_DESCRIPTION = (
    "Manual drop-in package with 305 patched PT-BR v2.0.0 .DAT files (no .exe). "
    "For full BOF4.exe VWF accent spacing & menu patches, use the main Patcher."
)


def _verify_v2_init_dat(init_path: Path) -> None:
    """Ensure DAT/INIT.DAT has the v2.0.0 extended 130-glyph 16x16 and 24x24 fonts."""
    if not init_path.is_file():
        raise FileNotFoundError(f"Missing INIT.DAT: {init_path}")

    raw = init_path.read_bytes()
    if len(raw) < 10 * 16:
        raise ValueError(f"INIT.DAT is too small ({len(raw)} bytes): {init_path}")

    _, sz8, tp8, dest8 = struct.unpack_from("<4I", raw, 8 * 16)
    _, sz9, tp9, dest9 = struct.unpack_from("<4I", raw, 9 * 16)

    expected_8 = (5, 0x1000, 130 * 128)
    expected_9 = (5, 0x1801, 130 * 288)
    if (tp8, dest8, sz8) != expected_8 or (tp9, dest9, sz9) != expected_9:
        raise ValueError(
            "DAT/INIT.DAT does not match v2.0.0 patched extended fonts "
            f"(got {(tp8, dest8, sz8)} and {(tp9, dest9, sz9)}, "
            f"expected {expected_8} and {expected_9})."
        )


def build_manual_zip(game_dir: Path, output_zip: Path) -> Path:
    """Package README.md and the 305 patched v2.0.0 .DAT files into output_zip (no .exe)."""
    pkg_path = PATCHER_DIR / "translation_v2.pkg"
    readme_path = REPO_ROOT / "README.md"
    dat_dir = game_dir / "DAT"

    if not readme_path.is_file():
        raise FileNotFoundError(f"Missing README.md at {readme_path}")
    if not dat_dir.is_dir():
        raise FileNotFoundError(f"Missing DAT directory at {dat_dir}")

    _verify_v2_init_dat(dat_dir / "INIT.DAT")

    patcher = BoF4Patcher(str(game_dir), pkg_path=str(pkg_path))
    meta = patcher.load_package()
    target_dats: List[str] = sorted(meta["dat_patches"].keys())

    missing = [name for name in target_dats if not (dat_dir / name).is_file()]
    if missing:
        raise FileNotFoundError(f"Missing {len(missing)} .DAT file(s), first: {missing[0]}")

    output_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(readme_path, arcname="README.md")
        for fname in target_dats:
            zf.write(dat_dir / fname, arcname=f"DAT/{fname}")

    size_mb = output_zip.stat().st_size / (1024 * 1024)
    print(f"Built {output_zip} ({len(target_dats) + 1} files: {len(target_dats)} DATs + README.md, {size_mb:.2f} MB)")
    return output_zip


def _api_request(
    path: str,
    api_key: str,
    method: str = "GET",
    payload: Dict[str, object] | None = None,
) -> Dict[str, object]:
    """Perform a JSON request against the Nexus Mods v3 API."""
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"{API_BASE}{path}",
        data=body,
        method=method,
        headers={
            "Content-Type": "application/json",
            "apikey": api_key,
            "User-Agent": "bof4-pc-ptbr/manual-uploader",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Nexus API {method} {path} failed ({exc.code}): {err_body}") from exc


def _upload_part(part_url: str, data: bytes, part_num: int, total_parts: int) -> Tuple[int, str]:
    """Upload one multipart chunk to its presigned S3 URL and return (part_num, etag)."""
    req = urllib.request.Request(
        part_url,
        data=data,
        method="PUT",
        headers={
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(data)),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            etag = resp.headers.get("ETag", "").replace('"', "")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Part {part_num}/{total_parts} failed ({exc.code}): {err_body}") from exc

    if not etag:
        raise RuntimeError(f"Missing ETag header for part {part_num}")
    print(f"Uploaded part {part_num}/{total_parts} ({len(data)} bytes)")
    return part_num, etag


def _complete_multipart(complete_url: str, parts: List[Tuple[int, str]]) -> None:
    """Complete the S3 multipart upload with the collected part ETags."""
    xml_parts = "\n".join(
        f"  <Part>\n    <PartNumber>{num}</PartNumber>\n    <ETag>{etag}</ETag>\n  </Part>"
        for num, etag in parts
    )
    xml_body = f"<CompleteMultipartUpload>\n{xml_parts}\n</CompleteMultipartUpload>".encode("utf-8")
    req = urllib.request.Request(
        complete_url,
        data=xml_body,
        method="POST",
        headers={"Content-Type": "application/xml"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60):
            return
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Complete multipart failed ({exc.code}): {err_body}") from exc


def upload_to_nexus(
    zip_path: Path,
    api_key: str,
    file_id: str,
    version: str,
    category: str,
    archive_existing: bool,
) -> str:
    """Upload zip_path as a new version of file_id on Nexus Mods v3 API and return version_id."""
    if not zip_path.is_file():
        raise FileNotFoundError(f"ZIP not found: {zip_path}")
    if len(MANUAL_DESCRIPTION) > 255:
        raise ValueError(f"Description exceeds 255 chars ({len(MANUAL_DESCRIPTION)})")

    file_size = zip_path.stat().st_size
    print(f"Requesting multipart upload for {zip_path.name} ({file_size} bytes)...")
    mp = _api_request(
        "/uploads/multipart",
        api_key,
        method="POST",
        payload={"filename": zip_path.name, "size_bytes": str(file_size)},
    )["data"]

    upload_id = mp["id"]
    part_urls = mp["part_presigned_urls"]
    part_size = int(mp["part_size_bytes"])
    complete_url = mp["complete_presigned_url"]

    parts: List[Tuple[int, str]] = []
    with zip_path.open("rb") as fh:
        for idx, url in enumerate(part_urls, start=1):
            chunk = fh.read(part_size)
            parts.append(_upload_part(url, chunk, idx, len(part_urls)))

    _complete_multipart(complete_url, parts)
    _api_request(f"/uploads/{upload_id}/finalise", api_key, method="POST")

    for attempt in range(60):
        state = _api_request(f"/uploads/{upload_id}", api_key, method="GET")["data"]["state"]
        print(f"Upload {upload_id} state: {state}")
        if state == "available":
            break
        time.sleep(min(2 * (1.5**attempt), 30))
    else:
        raise TimeoutError(f"Timed out waiting for upload {upload_id} to become available")

    result = _api_request(
        f"/mod-files/{file_id}/versions",
        api_key,
        method="POST",
        payload={
            "upload_id": upload_id,
            "name": f"Breath of Fire IV PT-BR Manual v{version}",
            "description": MANUAL_DESCRIPTION,
            "version": version,
            "file_category": category,
            "archive_existing_file": archive_existing,
            "update_mod_version": False,
        },
    )
    version_id = str(result["data"]["version"]["id"])
    print(f"Successfully published version {version} (version_id={version_id}) to file_id={file_id}")
    return version_id


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--game-dir", type=Path, default=Path(DEFAULT_GAME_DIR))
    parser.add_argument("--output", type=Path, default=Path(DEFAULT_OUTPUT_ZIP))
    parser.add_argument("--version", default=DEFAULT_VERSION)
    parser.add_argument("--file-id", default=DEFAULT_FILE_ID)
    parser.add_argument("--category", default=DEFAULT_CATEGORY, choices=["main", "optional", "miscellaneous"])
    parser.add_argument("--no-archive", action="store_true", help="Do not archive the previous file version")
    parser.add_argument("--upload", action="store_true", help="Upload built ZIP to Nexus Mods v3 API")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    zip_path = build_manual_zip(args.game_dir, args.output)
    if args.upload:
        api_key = os.environ.get("NEXUSMODS_API_KEY", "").strip()
        if not api_key:
            api_key = getpass.getpass("Nexus Mods Personal API Key: ").strip()
        if not api_key:
            print("Error: NEXUSMODS_API_KEY is required for --upload.", file=sys.stderr)
            return 1
        upload_to_nexus(
            zip_path=zip_path,
            api_key=api_key,
            file_id=args.file_id,
            version=args.version,
            category=args.category,
            archive_existing=not args.no_archive,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
