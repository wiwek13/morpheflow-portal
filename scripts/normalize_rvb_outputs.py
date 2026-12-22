#!/usr/bin/env python3
"""Normalize NullForge (rvb) build.json + build/*.apk into MorpheFlow/Obtainium release assets."""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path
from typing import Any


def _find_apk_for_entry(build_dir: Path, item: dict[str, Any]) -> Path | None:
    name = str(item.get("name") or "").strip()
    version = str(item.get("version") or "").lstrip("v").strip()
    arch = str(item.get("arch_token") or item.get("arch") or "").strip()
    exts = item.get("exts") or []

    candidates: list[Path] = []
    if name:
        for ext in exts:
            ext_s = str(ext)
            if ext_s.endswith(".apk"):
                candidates.append(build_dir / f"{name}-{ext_s}")
                candidates.append(build_dir / f"{name}.{ext_s.lstrip('.')}")
                candidates.append(build_dir / f"{name}{ext_s}")
        if arch:
            candidates.append(build_dir / f"{name}-v{version}-{arch}.apk")
            candidates.append(build_dir / f"{name}-{arch}.apk")
        candidates.append(build_dir / f"{name}.apk")

    for c in candidates:
        if c.is_file():
            return c

    if name:
        for match in sorted(build_dir.glob(f"{name}*.apk")):
            if match.is_file():
                return match
    return None


def normalize_outputs(
    build_json_path: Path,
    build_dir: Path,
    out_dir: Path,
    manifest_out: Path,
) -> list[dict[str, Any]]:
    data = json.loads(build_json_path.read_text(encoding="utf-8")) if build_json_path.is_file() else {}
    entries = data if isinstance(data, list) else list(data.values())
    out_dir.mkdir(parents=True, exist_ok=True)
    normalized: list[dict[str, Any]] = []

    for item in entries:
        if not isinstance(item, dict):
            continue
        if item.get("file_kind") and item.get("file_kind") != "apk":
            continue
        pkg = str(item.get("package_name") or item.get("pkg_name") or item.get("pkg") or "").strip()
        if not pkg:
            continue
        ver = str(item.get("version") or "latest").lstrip("v").strip() or "latest"
        arch = str(item.get("arch_token") or item.get("arch") or "arm64-v8a").strip() or "arm64-v8a"
        app_name = str(item.get("display_name") or item.get("name") or pkg).strip()
        src = _find_apk_for_entry(build_dir, item)
        if not src:
            continue

        dest_name = f"{pkg}_v{ver}_{arch}.apk"
        dest = out_dir / dest_name
        shutil.copy2(src, dest)
        normalized.append({
            "package": pkg,
            "app_name": app_name,
            "version": ver,
            "arch": arch,
            "filename": dest_name,
            "size_bytes": dest.stat().st_size,
            "applied_patches": item.get("applied_patches") or [],
        })

    manifest_out.parent.mkdir(parents=True, exist_ok=True)
    manifest_out.write_text(json.dumps(normalized, indent=2), encoding="utf-8")
    return normalized


def main() -> int:
    parser = argparse.ArgumentParser(description="Normalize rvb build outputs for Obtainium/Orbit")
    parser.add_argument("--build-json", default="build.json")
    parser.add_argument("--build-dir", default="build")
    parser.add_argument("--out-dir", default="build/release_assets")
    parser.add_argument("--manifest-out", default="temp/normalized_builds.json")
    args = parser.parse_args()

    res = normalize_outputs(
        Path(args.build_json),
        Path(args.build_dir),
        Path(args.out_dir),
        Path(args.manifest_out),
    )
    print(f"[✓] Prepared {len(res)} normalized release asset(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
