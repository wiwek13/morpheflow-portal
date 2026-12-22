#!/usr/bin/env python3
"""Bridge between MorpheFlow D1/YAML config and NullForge (rvb) build.sh JSON config."""

from __future__ import annotations

import argparse
import json
import re
import shlex
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml


def _extract_repo_slug_and_host(url_or_slug: str) -> tuple[str, str]:
    raw = (url_or_slug or "").strip().rstrip("/")
    if not raw:
        return "MorpheApp/morphe-patches", "github"
    if "://" not in raw:
        return raw.strip("/"), "github"
    parsed = urlparse(raw)
    host = (parsed.netloc or "").lower()
    slug = parsed.path.strip("/")
    if slug.endswith(".git"):
        slug = slug[:-4]
    if "gitlab" in host:
        return slug, "gitlab"
    if "codeberg" in host:
        return slug, "codeberg"
    return slug, "github"


def _quote_patch_names(names: list[str]) -> str:
    quoted: list[str] = []
    for n in names:
        clean = str(n).strip()
        if not clean:
            continue
        escaped = clean.replace("'", "''")
        quoted.append(f"'{escaped}'")
    return " ".join(quoted)


def _format_patcher_args(options: dict[str, Any]) -> str:
    args: list[str] = []
    for k, v in (options or {}).items():
        key = str(k).strip()
        if not key or isinstance(v, (dict, list)) or v is None:
            continue
        if isinstance(v, bool):
            val = "true" if v else "false"
        else:
            val = str(v)
        flag = f"-O{key}={val}"
        args.append(shlex.quote(flag) if re.search(r"[^\w.=:/-]", flag) else flag)
    return " ".join(args)


def _sanitize_table_name(pkg: str, name: str | None) -> str:
    base = (name or pkg).strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-")
    return cleaned or pkg


def convert_config(
    config_data: dict[str, Any],
    sources_data: dict[str, Any] | None = None,
    target_package: str = "",
) -> dict[str, Any]:
    arch = str(config_data.get("architecture") or "arm64-v8a").strip()
    if arch == "all":
        arch = "both"

    rvb_cfg: dict[str, Any] = {
        "compression-level": 9,
        "patches-source": "MorpheApp/morphe-patches",
        "patches-source-host": "github",
        "cli-source": "MorpheApp/morphe-desktop",
        "cli-source-host": "github",
        "patches-version": "stable",
        "cli-version": "stable",
        "arch": arch,
        "build-mode": "apk",
        "author": "MorpheFlow",
    }

    target_norm = target_package.strip().lower()
    packages = config_data.get("packages") or []
    sources_data = sources_data or {}

    for entry in packages:
        if not isinstance(entry, dict):
            continue
        pkg = str(entry.get("package") or "").strip()
        if not pkg:
            continue
        if target_norm and pkg.lower() != target_norm:
            continue
        if entry.get("enabled") is False:
            continue

        app_name = str(entry.get("package_name") or entry.get("name") or pkg).strip()
        table_name = _sanitize_table_name(pkg, app_name)

        repos = entry.get("repos") or []
        if isinstance(repos, str):
            repos = [repos]
        primary_repo = repos[0] if repos else "https://github.com/MorpheApp/morphe-patches"
        patches_src, patches_host = _extract_repo_slug_and_host(str(primary_repo))

        table: dict[str, Any] = {
            "app-name": app_name,
            "pkg-name": pkg,
            "enabled": True,
            "build-mode": "apk",
            "arch": str(entry.get("arch") or arch),
            "version": str(entry.get("version") or "auto"),
            "patches-source": patches_src,
            "patches-source-host": patches_host,
        }

        if len(repos) > 1:
            extra_srcs = [_extract_repo_slug_and_host(str(r))[0] for r in repos]
            extra_hosts = [_extract_repo_slug_and_host(str(r))[1] for r in repos]
            table["patches-source"] = _quote_patch_names(extra_srcs)
            table["patches-source-host"] = _quote_patch_names(extra_hosts)

        inc = entry.get("included_patches") or entry.get("include_patches") or []
        exc = entry.get("excluded_patches") or entry.get("exclude_patches") or []
        if inc:
            table["included-patches"] = _quote_patch_names(list(inc))
        if exc:
            table["excluded-patches"] = _quote_patch_names(list(exc))

        if entry.get("exclusive_patches"):
            table["exclusive-patches"] = True
        if entry.get("inclusive_patches"):
            table["inclusive-patches"] = True

        opts = entry.get("patch_options") or entry.get("options") or {}
        p_args = _format_patcher_args(opts) if isinstance(opts, dict) and opts else ""
        if "--continue-on-error" not in p_args:
            p_args = f"--continue-on-error {p_args}".strip()
        table["patcher-args"] = p_args

        if entry.get("clone_package"):
            table["patched-pkg-name"] = str(entry["clone_package"]).strip()

        # Merge download URLs from entry or app_sources.yaml
        src_cfg = sources_data.get(pkg) if isinstance(sources_data.get(pkg), dict) else {}
        for mf_key, rvb_key in (
            ("apkmirror_url", "apkmirror-dlurl"),
            ("uptodown_url", "uptodown-dlurl"),
            ("apkpure_url", "apkpure-dlurl"),
            ("apkcombo_url", "apkcombo-dlurl"),
            ("github_url", "github-dlurl"),
        ):
            val = entry.get(mf_key) or src_cfg.get(mf_key)
            if val:
                table[rvb_key] = str(val).strip()

        if src_cfg.get("type") == "github" and src_cfg.get("repo") and "github-dlurl" not in table:
            table["github-dlurl"] = f"https://github.com/{str(src_cfg['repo']).strip()}"
            if src_cfg.get("asset_pattern"):
                table["github-regex"] = str(src_cfg["asset_pattern"]).strip()

        # Built-in fallback download URLs for official MorpheApp packages & generic APKPure/APKCombo fallback
        official_dlurls = {
            "com.reddit.frontpage": {
                "uptodown-dlurl": "https://reddit-official-app.en.uptodown.com/android",
                "apkcombo-dlurl": "https://apkcombo.com/reddit/com.reddit.frontpage",
                "apkpure-dlurl": "https://apkpure.com/reddit/com.reddit.frontpage",
                "apkmirror-dlurl": "https://www.apkmirror.com/apk/redditinc/reddit",
            },
            "com.google.android.youtube": {
                "uptodown-dlurl": "https://youtube.en.uptodown.com/android",
                "apkcombo-dlurl": "https://apkcombo.com/youtube/com.google.android.youtube",
                "apkpure-dlurl": "https://apkpure.com/youtube/com.google.android.youtube",
                "apkmirror-dlurl": "https://www.apkmirror.com/apk/google-inc/youtube",
            },
            "com.google.android.apps.youtube.music": {
                "uptodown-dlurl": "https://youtube-music.en.uptodown.com/android",
                "apkcombo-dlurl": "https://apkcombo.com/youtube-music/com.google.android.apps.youtube.music",
                "apkpure-dlurl": "https://apkpure.com/youtube-music/com.google.android.apps.youtube.music",
                "apkmirror-dlurl": "https://www.apkmirror.com/apk/google-inc/youtube-music",
            },
            "com.android.chrome": {
                "uptodown-dlurl": "https://google-chrome.en.uptodown.com/android",
                "apkcombo-dlurl": "https://apkcombo.com/google-chrome/com.android.chrome",
                "apkpure-dlurl": "https://apkpure.com/google-chrome-fast-secure/com.android.chrome",
                "apkmirror-dlurl": "https://www.apkmirror.com/apk/google-inc/chrome",
            },
        }
        if pkg in official_dlurls:
            for k, v in official_dlurls[pkg].items():
                table.setdefault(k, v)

        if not any(k in table for k in ("apkmirror-dlurl", "uptodown-dlurl", "apkpure-dlurl", "apkcombo-dlurl", "github-dlurl")):
            slug = re.sub(r"[^a-z0-9]+", "-", app_name.lower()).strip("-") or "app"
            table["uptodown-dlurl"] = f"https://{slug}.en.uptodown.com/android"
            table["apkcombo-dlurl"] = f"https://apkcombo.com/{slug}/{pkg}"
            table["apkpure-dlurl"] = f"https://apkpure.com/{slug}/{pkg}"

        # Ensure unique table key if multiple variants of same app exist
        key = table_name
        idx = 2
        while key in rvb_cfg:
            key = f"{table_name}-{idx}"
            idx += 1
        rvb_cfg[key] = table

    return rvb_cfg


def main() -> int:
    parser = argparse.ArgumentParser(description="Convert MorpheFlow config.yaml to rvb JSON")
    parser.add_argument("--config", required=True, help="Path to MorpheFlow config.yaml")
    parser.add_argument("--sources", default="defaults/app_sources.yaml", help="Path to app_sources.yaml")
    parser.add_argument("--target", default="", help="Optional single package to filter")
    parser.add_argument("--out", required=True, help="Output JSON path for scripts/build.sh")
    args = parser.parse_args()

    cfg_path = Path(args.config)
    config_data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    src_path = Path(args.sources)
    sources_data = yaml.safe_load(src_path.read_text(encoding="utf-8")) if src_path.exists() else {}

    rvb_json = convert_config(config_data, sources_data, args.target)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(rvb_json, indent=2), encoding="utf-8")
    print(f"[✓] Wrote {out_path} ({sum(1 for v in rvb_json.values() if isinstance(v, dict))} app(s))")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
