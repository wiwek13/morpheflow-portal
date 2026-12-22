#!/usr/bin/env python3
"""Zero-bloat macOS local builder + GitHub Release uploader + Cloudflare Worker webhook reporter.

Builds Morphe-patched APKs natively on macOS using Homebrew OpenJDK 21 + MorpheApp/morphe-desktop,
uploads the normalized <pkg>_v<ver>_<arch>.apk directly to GitHub Releases, posts the completion
webhook to the Cloudflare Worker, and deletes every temporary/downloaded/patched file on exit.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from morpheflow_to_rvb import (  # noqa: E402
    _extract_repo_slug_and_host,
    _format_patcher_args,
)
import apkmirror_search  # noqa: E402
import uptodown  # noqa: E402

try:
    from curl_cffi import requests as cffi_requests  # noqa: E402
except ImportError:
    cffi_requests = None

DEFAULT_APKMIRROR_URLS = {
    "com.reddit.frontpage": "https://www.apkmirror.com/apk/redditinc/reddit/",
    "com.google.android.youtube": "https://www.apkmirror.com/apk/google-inc/youtube/",
    "com.google.android.apps.youtube.music": "https://www.apkmirror.com/apk/google-inc/youtube-music/",
    "com.android.chrome": "https://www.apkmirror.com/apk/google-inc/chrome/",
    "com.google.android.inputmethod.latin": "https://www.apkmirror.com/apk/google-inc/gboard/",
    "com.truecaller": "https://www.apkmirror.com/apk/true-software-scandinavia-ab/truecaller-caller-id-dialer-block/",
    "com.chess": "https://www.apkmirror.com/apk/chess-com/chess-play-learn/",
    "ch.protonvpn.android": "https://www.apkmirror.com/apk/proton-technologies-ag/protonvpn-free-vpn-secure-unlimited/",
    "com.paget96.batteryguru": "https://www.apkmirror.com/apk/paget96/batteryguru-battery-health/",
}

DEFAULT_UPTODOWN_URLS = {
    "com.reddit.frontpage": "https://reddit-official-app.en.uptodown.com/android",
    "com.google.android.youtube": "https://youtube.en.uptodown.com/android",
    "com.google.android.apps.youtube.music": "https://youtube-music.en.uptodown.com/android",
    "com.android.chrome": "https://google-chrome.en.uptodown.com/android",
}

DEFAULT_WORKER_URL = "https://morpheflow.w161112218.workers.dev"
DEFAULT_GITHUB_REPO = "wiwek13/morpheflow-portal"
USER_AGENT = "MorpheFlow-MacRunner/1.0"


def find_java21_bin(tool: str = "java") -> str:
    """Locate a Java 21+ binary (java or keytool) on macOS."""
    candidates = [
        os.environ.get("JAVA21_HOME", "").strip(),
        "/opt/homebrew/opt/openjdk@21",
        "/usr/local/opt/openjdk@21",
        "/opt/homebrew/opt/openjdk",
        "/usr/local/opt/openjdk",
    ]
    for home in candidates:
        if not home:
            continue
        p = Path(home) / "bin" / tool
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    found = shutil.which(tool)
    if found:
        return found
    raise RuntimeError(f"Could not find Java 21 '{tool}'. Install with: brew install openjdk@21")


def github_api_json(url: str, token: str = "") -> Any:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github.v3+json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_binary(url: str, dest: Path, token: str = "") -> Path:
    cmd = [
        "curl",
        "-fSL",
        "--connect-timeout",
        "15",
        "--speed-time",
        "25",
        "--speed-limit",
        "1024",
        "-A",
        USER_AGENT,
        "-o",
        str(dest),
    ]
    if token and "api.github.com" in url:
        cmd.extend(["-H", f"Authorization: Bearer {token}"])
    cmd.append(url)
    subprocess.run(cmd, check=True)
    return dest


def fetch_latest_morphe_desktop(workdir: Path, gh_token: str = "") -> Path:
    rel = github_api_json(
        "https://api.github.com/repos/MorpheApp/morphe-desktop/releases/latest",
        token=gh_token,
    )
    asset = next(
        (a for a in rel.get("assets", []) if str(a.get("name", "")).endswith("-all.jar")),
        None,
    )
    if not asset:
        raise RuntimeError("No *-all.jar asset found in MorpheApp/morphe-desktop latest release")
    dest = workdir / asset["name"]
    print(f"[*] Downloading {asset['name']} ({rel.get('tag_name', 'latest')})...")
    return download_binary(asset["browser_download_url"], dest, token=gh_token)


def fetch_mpp_bundle(repo_url: str, workdir: Path, gh_token: str = "") -> Path | None:
    slug, host = _extract_repo_slug_and_host(repo_url)
    if host != "github":
        print(f"[!] Skipping non-GitHub patch repo {repo_url} in macOS runner")
        return None
    try:
        rel = github_api_json(f"https://api.github.com/repos/{slug}/releases/latest", token=gh_token)
    except Exception as exc:
        print(f"[!] Skipping {slug} (.mpp fetch failed: {exc})")
        return None
    asset = next(
        (a for a in rel.get("assets", []) if str(a.get("name", "")).endswith(".mpp")),
        None,
    )
    if not asset:
        print(f"[!] No .mpp asset found in {slug} latest release")
        return None
    safe_slug = slug.replace("/", "__")
    dest = workdir / f"{safe_slug}__{asset['name']}"
    if not dest.exists():
        print(f"[*] Downloading {slug} -> {asset['name']}...")
        try:
            download_binary(asset["browser_download_url"], dest, token=gh_token)
        except Exception as exc:
            print(f"[!] Skipping {slug} asset download ({exc})")
            return None
    return dest


def sync_worker_state(worker_url: str, webhook_secret: str) -> dict[str, Any] | None:
    if not worker_url or not webhook_secret:
        return None
    url = worker_url.rstrip("/") + "/api/runner/sync"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "X-Webhook-Secret": webhook_secret,
        },
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))


def prepare_keystore(
    workdir: Path,
    keytool_bin: str,
    synced_ks: dict[str, Any] | None,
    fallback_ks: Path,
) -> tuple[Path, str, str]:
    ks_path = workdir / "signing.keystore"
    if synced_ks and synced_ks.get("has_custom") and synced_ks.get("data_base64"):
        ks_path.write_bytes(base64.b64decode(synced_ks["data_base64"]))
        pass_candidates = [
            synced_ks.get("keystore_pass") or "",
            os.environ.get("MORPHEFLOW_KEYSTORE_PASSWORD", ""),
            "automorph",
            "morpheflow",
            "morpheflow2026",
        ]
        alias_hint = synced_ks.get("alias") or ""
    elif fallback_ks.is_file():
        shutil.copy2(fallback_ks, ks_path)
        pass_candidates = [
            os.environ.get("MORPHEFLOW_KEYSTORE_PASSWORD", ""),
            "automorph",
            "morpheflow",
            "morpheflow2026",
        ]
        alias_hint = os.environ.get("MORPHEFLOW_KEYSTORE_ALIAS", "")
    else:
        pw = "morpheflow2026"
        alias = "morpheflow"
        subprocess.run(
            [
                keytool_bin,
                "-genkeypair",
                "-v",
                "-keystore",
                str(ks_path),
                "-storetype",
                "PKCS12",
                "-keyalg",
                "RSA",
                "-keysize",
                "2048",
                "-validity",
                "10000",
                "-alias",
                alias,
                "-storepass",
                pw,
                "-keypass",
                pw,
                "-dname",
                "CN=MorpheFlow, O=MorpheFlow, C=US",
            ],
            check=True,
            capture_output=True,
        )
        return ks_path, pw, alias

    for cand in pass_candidates:
        if not cand:
            continue
        r = subprocess.run(
            [keytool_bin, "-list", "-keystore", str(ks_path), "-storepass", cand],
            capture_output=True,
            text=True,
        )
        if r.returncode == 0:
            alias = alias_hint
            if not alias:
                for line in r.stdout.splitlines():
                    if "PrivateKeyEntry" in line:
                        alias = line.split(",")[0].strip()
                        break
            return ks_path, cand, alias or "morpheflow"

    raise RuntimeError("Could not unlock signing keystore with any known password")


def list_compatible_versions(
    java_bin: str, cli_jar: Path, mpp_files: list[Path], pkg: str
) -> list[str]:
    cmd = [java_bin, "-jar", str(cli_jar), "list-patches", "-f", pkg, "--with-versions", "--with-packages"]
    for mpp in mpp_files:
        cmd.extend(["-p", str(mpp)])
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    if res.returncode != 0:
        return []
    versions: list[str] = []
    in_compat = False
    for line in res.stdout.splitlines():
        s = line.strip()
        if s.startswith("Compatible versions:"):
            in_compat = True
            continue
        if in_compat:
            if not s or ":" in s:
                in_compat = False
                continue
            ver = s.lstrip("- ").strip()
            if ver and ver not in versions:
                versions.append(ver)
    return versions


def download_from_apkmirror(
    apkm_url: str,
    pkg: str,
    arch: str,
    target_version: str | None,
    compat_versions: list[str],
    workdir: Path,
) -> tuple[Path, str]:
    if not cffi_requests:
        raise RuntimeError("curl_cffi is required for APKMirror downloads")
    s = cffi_requests.Session(impersonate="chrome")
    base_html = s.get(apkm_url, timeout=20).text
    avail = apkmirror_search.extract_versions(base_html) or []
    chosen_ver = ""
    if target_version and target_version.lower() not in {"auto", "latest", ""}:
        chosen_ver = target_version
    elif compat_versions:
        for cv in compat_versions:
            if cv in avail:
                chosen_ver = cv
                break
        if not chosen_ver and avail:
            chosen_ver = avail[0]
    elif avail:
        chosen_ver = avail[0]
    if not chosen_ver:
        raise RuntimeError(f"Could not find downloadable version on APKMirror for {pkg}")

    ver_dash = re.escape(chosen_ver.replace(".", "-"))
    m_rel = re.search(rf'href="(/apk/[^"]*{ver_dash}[^"]*-release/)"', base_html)
    if not m_rel:
        raise RuntimeError(f"No APKMirror release page matched {chosen_ver} for {pkg}")
    rel_url = "https://www.apkmirror.com" + m_rel.group(1)
    vhtml = s.get(rel_url, timeout=20).text

    variant_url = (
        apkmirror_search.apkmirror_search(vhtml, "auto", arch, "APK", chosen_ver, chosen_ver, "")
        or apkmirror_search.apkmirror_search(vhtml, "auto", arch, "BUNDLE", chosen_ver, chosen_ver, "")
    )
    if not variant_url:
        cands = re.findall(r'href="(/apk/[^"]+-android-apk-download/)"', vhtml)
        if not cands:
            raise RuntimeError(f"No APKMirror download variant found on {rel_url}")
        variant_url = "https://www.apkmirror.com" + cands[0]

    dhtml = s.get(variant_url, timeout=20).text
    m_dl = re.search(r'href="([^"]+/download/[^"]+)"', dhtml)
    if not m_dl:
        raise RuntimeError(f"No APKMirror /download/ button found on {variant_url}")
    dl_page = m_dl.group(1) if m_dl.group(1).startswith("http") else "https://www.apkmirror.com" + m_dl.group(1)

    fhtml = s.get(dl_page, timeout=20).text
    m_php = re.search(r'href="(/wp-content/themes/APKMirror/download\.php\?[^"]+)"', fhtml)
    if not m_php:
        raise RuntimeError(f"No APKMirror download.php link found on {dl_page}")
    direct_url = "https://www.apkmirror.com" + m_php.group(1).replace("&amp;", "&")

    print(f"[*] Downloading {pkg} v{chosen_ver} ({arch}) from APKMirror...")
    resp = s.get(direct_url, stream=True, timeout=180)
    resp.raise_for_status()
    cd = resp.headers.get("content-disposition", "").lower()
    ext = "apkm" if (".apkm" in cd or "apkm" in variant_url.lower() or "bundle" in dhtml.lower()) else "apk"
    dest = workdir / f"{pkg}-{chosen_ver}-stock.{ext}"
    with open(dest, "wb") as f:
        for chunk in resp.iter_content(chunk_size=1048576):
            if chunk:
                f.write(chunk)
    if not dest.is_file() or dest.stat().st_size == 0:
        raise RuntimeError(f"APKMirror download produced empty file for {pkg} v{chosen_ver}")
    with open(dest, "rb") as f:
        hdr = f.read(4)
    if hdr[:2] == b"PK" and ext == "apk":
        import zipfile
        with zipfile.ZipFile(dest) as zf:
            if any(n.endswith(".apk") for n in zf.namelist()):
                apkm_dest = workdir / f"{pkg}-{chosen_ver}-stock.apkm"
                dest.rename(apkm_dest)
                dest = apkm_dest
    return dest, chosen_ver


def resolve_and_download_stock_apk(
    pkg: str,
    arch: str,
    target_version: str | None,
    compat_versions: list[str],
    app_sources: dict[str, Any],
    workdir: Path,
) -> tuple[Path, str]:
    src = app_sources.get(pkg) if isinstance(app_sources.get(pkg), dict) else {}
    direct_url = str(src.get("direct_url") or src.get("apk_url") or "").strip()
    if direct_url:
        ver = target_version or (compat_versions[0] if compat_versions else "latest")
        dest = workdir / f"{pkg}-{ver}.apk"
        print(f"[*] Downloading direct source APK for {pkg} ({ver})...")
        download_binary(direct_url, dest)
        return dest, ver

    apkm_url = str(src.get("apkmirror_url") or DEFAULT_APKMIRROR_URLS.get(pkg) or "").strip()
    if apkm_url:
        try:
            return download_from_apkmirror(apkm_url, pkg, arch, target_version, compat_versions, workdir)
        except Exception as exc:
            print(f"[!] APKMirror failed ({exc}); falling back to Uptodown...")

    ud_url = str(src.get("uptodown_url") or DEFAULT_UPTODOWN_URLS.get(pkg) or "").strip()
    if not ud_url:
        raise RuntimeError(f"No APKMirror, Uptodown, or direct download URL configured for {pkg}")

    avail = uptodown.get_versions(ud_url, allow_all=False) or []
    chosen_ver = ""
    if target_version and target_version.lower() not in {"auto", "latest", ""}:
        chosen_ver = target_version
    elif compat_versions:
        for cv in compat_versions:
            if cv in avail:
                chosen_ver = cv
                break
        if not chosen_ver:
            chosen_ver = compat_versions[0]
    elif avail:
        chosen_ver = avail[0]

    if not chosen_ver:
        raise RuntimeError(f"Could not resolve downloadable version for {pkg}")

    app_id, file_id, is_bundle = uptodown.resolve_download_variant(ud_url, chosen_ver, arch)
    token = uptodown.get_auth_token()
    cdn_url = uptodown.get_cdn_download_url(app_id, file_id, token)
    ext = "apkm" if is_bundle else "apk"
    dest = workdir / f"{pkg}-{chosen_ver}-stock.{ext}"
    print(f"[*] Downloading {pkg} v{chosen_ver} ({arch}, .{ext}) from Uptodown CDN...")
    subprocess.run(
        [
            "curl",
            "-fSL",
            "--connect-timeout",
            "20",
            "--speed-time",
            "30",
            "--speed-limit",
            "1024",
            "-A",
            uptodown.USER_AGENT,
            "-o",
            str(dest),
            cdn_url,
        ],
        check=True,
    )
    if not dest.is_file() or dest.stat().st_size == 0:
        raise RuntimeError(f"Uptodown download failed for {pkg} v{chosen_ver}")
    return dest, chosen_ver


def patch_apk_with_morphe(
    java_bin: str,
    cli_jar: Path,
    stock_apk: Path,
    mpp_files: list[Path],
    ks_path: Path,
    ks_pass: str,
    ks_alias: str,
    pkg: str,
    ver: str,
    arch: str,
    entry: dict[str, Any],
    workdir: Path,
) -> tuple[Path, list[str]]:
    out_apk = workdir / f"{pkg}_v{ver}_{arch}.apk"
    morphe_tmp = workdir / f"morphe-tmp-{pkg}"
    morphe_tmp.mkdir(parents=True, exist_ok=True)
    result_json = workdir / f"result-{pkg}.json"

    cmd = [
        java_bin,
        "-Xmx3g",
        "-jar",
        str(cli_jar),
        "patch",
        str(stock_apk),
        "-t",
        str(morphe_tmp),
        "-o",
        str(out_apk),
        f"--keystore={ks_path}",
        f"--keystore-password={ks_pass}",
        f"--keystore-entry-password={ks_pass}",
        f"--signer={ks_alias}",
        f"--keystore-entry-alias={ks_alias}",
        "-r",
        str(result_json),
        "--continue-on-error",
        "--striplibs",
        arch,
    ]

    for mpp in mpp_files:
        cmd.extend(["-p", str(mpp)])

    if entry.get("exclusive_patches"):
        cmd.append("--exclusive")
    for p_name in entry.get("include_patches") or []:
        if str(p_name).strip():
            cmd.extend(["-i", str(p_name).strip()])
    for p_name in entry.get("exclude_patches") or []:
        if str(p_name).strip():
            cmd.extend(["-e", str(p_name).strip()])

    opts = entry.get("patch_options") or entry.get("options") or {}
    if isinstance(opts, dict) and opts:
        scalar_args = _format_patcher_args(opts)
        if scalar_args:
            cmd.extend(shlex.split(scalar_args))

    print(f"[*] Running morphe-desktop patch for {pkg} v{ver}...")
    proc = subprocess.run(cmd, check=False, timeout=300)
    if proc.returncode != 0 or not out_apk.is_file() or out_apk.stat().st_size == 0:
        raise RuntimeError(f"morphe-desktop failed for {pkg} v{ver} (exit {proc.returncode})")

    applied: list[str] = []
    if result_json.is_file():
        try:
            rdata = json.loads(result_json.read_text(encoding="utf-8"))
            for item in rdata.get("patches") or []:
                if isinstance(item, dict) and item.get("status") in {"APPLIED", "SUCCEEDED", "SUCCESS"}:
                    if item.get("name"):
                        applied.append(str(item["name"]))
        except Exception:
            pass
    return out_apk, applied


def publish_github_release(
    gh_repo: str,
    pkg: str,
    app_name: str,
    ver: str,
    apk_path: Path,
    sha256_hex: str,
    applied_patches: list[str],
) -> tuple[str, str, str]:
    tag = f"{pkg}-v{ver}"
    title = f"{app_name} v{ver}"
    notes = (
        f"## {title}\n\n"
        f"- **Package**: `{pkg}`\n"
        f"- **Version**: `{ver}`\n"
        f"- **Asset**: `{apk_path.name}`\n"
        f"- **SHA-256**: `{sha256_hex}`\n"
        f"- **Patches Applied**: {len(applied_patches)}\n"
        f"- **Built On**: macOS Local Cloud Runner\n"
    )

    view = subprocess.run(
        ["gh", "release", "view", tag, "-R", gh_repo],
        capture_output=True,
        text=True,
    )
    if view.returncode == 0:
        subprocess.run(
            ["gh", "release", "upload", tag, str(apk_path), "--clobber", "-R", gh_repo],
            check=True,
        )
        subprocess.run(
            ["gh", "release", "edit", tag, "--title", title, "--notes", notes, "-R", gh_repo],
            check=True,
        )
    else:
        subprocess.run(
            ["gh", "release", "create", tag, str(apk_path), "--title", title, "--notes", notes, "-R", gh_repo],
            check=True,
        )

    release_url = f"https://github.com/{gh_repo}/releases/tag/{tag}"
    download_url = f"https://github.com/{gh_repo}/releases/download/{tag}/{apk_path.name}"
    return tag, release_url, download_url


def post_worker_webhook(
    worker_url: str,
    webhook_secret: str,
    results: list[dict[str, Any]],
    target_package: str = "",
) -> int:
    url = worker_url.rstrip("/") + "/api/webhook/report"
    patched_apps = [
        {
            "package": r["package"],
            "version": r.get("version", ""),
            "arch": r.get("arch", "arm64-v8a"),
            "filename": r.get("filename") or f"{r['package']}_v{r.get('version', '0')}_{r.get('arch', 'arm64-v8a')}.apk",
            "size_bytes": r.get("size_bytes", 0),
            "sha256": r.get("sha256", ""),
            "download_url": r.get("download_url", ""),
            "release_url": r.get("release_url", ""),
            "applied_patches": r.get("applied_patches", []),
        }
        for r in results
        if r.get("status") == "success"
    ]
    overall_ok = len(patched_apps) > 0 and all(r.get("status") == "success" for r in results)
    failed_err = next((r.get("error") for r in results if r.get("status") != "success" and r.get("error")), None)
    payload = json.dumps(
        {
            "run_id": f"mac-{int(time.time())}",
            "status": "success" if overall_ok else "failed",
            "package": target_package or (results[0]["package"] if len(results) == 1 else None),
            "source": "mac_runner",
            "patched_apps": patched_apps,
            "error": failed_err,
        }
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    if webhook_secret:
        headers["X-Webhook-Secret"] = webhook_secret
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=25) as resp:
        return resp.status


def claim_next_queued_item(
    worker_url: str,
    webhook_secret: str,
    runner_id: str,
    hostname: str,
) -> dict[str, Any]:
    url = worker_url.rstrip("/") + "/api/runner/claim"
    payload = json.dumps(
        {"runner_id": runner_id, "hostname": hostname, "platform": "macos"}
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }
    if webhook_secret:
        headers["X-Webhook-Secret"] = webhook_secret
    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))


def cleanup_repo_artifacts() -> None:
    """Ensure zero build/temp directories remain inside the repository."""
    for rel in ("temp", "build"):
        p = REPO_ROOT / rel
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)


def run_mac_build(
    target_package: str,
    worker_url: str,
    webhook_secret: str,
    gh_repo: str,
    arch_override: str,
) -> int:
    java_bin = find_java21_bin("java")
    keytool_bin = find_java21_bin("keytool")
    gh_token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    if not gh_token:
        r = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True)
        if r.returncode == 0:
            gh_token = r.stdout.strip()

    synced = sync_worker_state(worker_url, webhook_secret)
    if synced and isinstance(synced.get("config"), dict):
        config = synced["config"]
        app_sources = synced.get("app_sources") or {}
        synced_ks = synced.get("keystore") or {}
    else:
        config = yaml.safe_load((REPO_ROOT / "defaults" / "config.yaml").read_text(encoding="utf-8")) or {}
        app_sources_file = REPO_ROOT / "defaults" / "app_sources.yaml"
        app_sources = yaml.safe_load(app_sources_file.read_text(encoding="utf-8")) if app_sources_file.exists() else {}
        synced_ks = None

    apps = config.get("apps") or config.get("packages") or []
    if target_package:
        apps = [a for a in apps if isinstance(a, dict) and str(a.get("package", "")).strip() == target_package]
    else:
        apps = [a for a in apps if isinstance(a, dict) and a.get("enabled", True)]

    if not apps:
        print(f"[-] No matching apps found for target '{target_package}'")
        return 1

    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="morpheflow-mac-") as tmp:
        workdir = Path(tmp)
        ks_path, ks_pass, ks_alias = prepare_keystore(
            workdir,
            keytool_bin,
            synced_ks,
            REPO_ROOT / "tools" / "morpheflow-data" / "morpheflow.keystore",
        )
        cli_jar = fetch_latest_morphe_desktop(workdir, gh_token=gh_token)

        for entry in apps:
            pkg = str(entry.get("package", "")).strip()
            app_name = str(entry.get("package_name") or entry.get("name") or pkg).strip()
            arch = arch_override or str(entry.get("arch") or "arm64-v8a").strip()
            repos = entry.get("repos") or ["https://github.com/MorpheApp/morphe-patches"]
            if isinstance(repos, str):
                repos = [repos]

            try:
                mpp_files = [p for r_url in repos if (p := fetch_mpp_bundle(r_url, workdir, gh_token=gh_token))]
                if not mpp_files:
                    raise RuntimeError(f"No .mpp bundles downloaded for {pkg}")

                compat = list_compatible_versions(java_bin, cli_jar, mpp_files, pkg)
                stock_apk, ver = resolve_and_download_stock_apk(
                    pkg, arch, entry.get("version"), compat, app_sources, workdir
                )
                out_apk, applied = patch_apk_with_morphe(
                    java_bin, cli_jar, stock_apk, mpp_files, ks_path, ks_pass, ks_alias, pkg, ver, arch, entry, workdir
                )
                sha256_hex = hashlib.sha256(out_apk.read_bytes()).hexdigest()
                size_bytes = out_apk.stat().st_size
                tag, release_url, download_url = publish_github_release(
                    gh_repo, pkg, app_name, ver, out_apk, sha256_hex, applied
                )
                results.append(
                    {
                        "package": pkg,
                        "app_name": app_name,
                        "version": ver,
                        "arch": arch,
                        "filename": out_apk.name,
                        "size_bytes": size_bytes,
                        "status": "success",
                        "release_tag": tag,
                        "release_url": release_url,
                        "download_url": download_url,
                        "sha256": sha256_hex,
                        "vt_permalink": f"https://www.virustotal.com/gui/file/{sha256_hex}",
                        "applied_patches": applied,
                        "patch_count": len(applied),
                    }
                )
                print(f"[✓] Published {tag} -> {download_url}")
            except Exception as exc:
                print(f"[-] Failed {pkg}: {exc}")
                results.append({"package": pkg, "app_name": app_name, "status": "failed", "error": str(exc)})
            finally:
                # Immediately delete per-app APK & temp files after each app to keep disk usage minimal
                for item in workdir.iterdir():
                    if item.name in {cli_jar.name, ks_path.name} or item.name.endswith(".mpp"):
                        continue
                    if item.is_dir():
                        shutil.rmtree(item, ignore_errors=True)
                    else:
                        item.unlink(missing_ok=True)

    if worker_url and results:
        status = post_worker_webhook(worker_url, webhook_secret, results, target_package=target_package)
        print(f"[✓] Reported {len(results)} result(s) to Cloudflare Worker: HTTP {status}")

    cleanup_repo_artifacts()
    return 0 if any(r.get("status") == "success" for r in results) else 1


def _heartbeat_loop(worker_url: str, webhook_secret: str, runner_id: str, hostname: str, stop_ev: threading.Event) -> None:
    url = worker_url.rstrip("/") + "/api/runner/heartbeat"
    payload = json.dumps({"runner_id": runner_id, "hostname": hostname, "platform": "macos"}).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if webhook_secret:
        headers["X-Webhook-Secret"] = webhook_secret
    while not stop_ev.wait(30):
        try:
            req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
            urllib.request.urlopen(req, timeout=10).read()
        except Exception:
            pass


def run_daemon(
    worker_url: str,
    webhook_secret: str,
    gh_repo: str,
    arch_override: str,
    poll_interval: int,
) -> int:
    hostname = socket.gethostname()
    runner_id = f"mac-{hostname}"
    print(f"[*] MorpheFlow MacBook daemon started ({runner_id}), polling {worker_url} every {poll_interval}s")
    while True:
        try:
            claim = claim_next_queued_item(worker_url, webhook_secret, runner_id, hostname)
            item = claim.get("item")
            if item and item.get("package"):
                pkg = str(item["package"]).strip()
                print(f"[*] Claimed queued update: {pkg} (remaining queue: {claim.get('queue_length', 0)})")
                stop_ev = threading.Event()
                hb = threading.Thread(
                    target=_heartbeat_loop,
                    args=(worker_url, webhook_secret, runner_id, hostname, stop_ev),
                    daemon=True,
                )
                hb.start()
                try:
                    run_mac_build(pkg, worker_url, webhook_secret, gh_repo, arch_override)
                finally:
                    stop_ev.set()
                continue
        except Exception as exc:
            print(f"[!] Daemon poll/build error: {exc}")
        finally:
            cleanup_repo_artifacts()
        time.sleep(max(5, poll_interval))


def install_launchd_agent(poll_interval: int = 30) -> Path:
    plist_path = Path.home() / "Library" / "LaunchAgents" / "com.morpheflow.runner.plist"
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    py_bin = sys.executable
    script_path = Path(__file__).resolve()
    path_env = f"/opt/homebrew/bin:/opt/homebrew/opt/openjdk@21/bin:/usr/local/bin:/usr/bin:/bin"
    plist_content = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.morpheflow.runner</string>
  <key>ProgramArguments</key>
  <array>
    <string>{py_bin}</string>
    <string>{script_path}</string>
    <string>--daemon</string>
    <string>--poll-interval</string>
    <string>{poll_interval}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>{REPO_ROOT}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>{path_env}</string>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>/tmp/morpheflow-runner.log</string>
  <key>StandardErrorPath</key>
  <string>/tmp/morpheflow-runner.log</string>
</dict>
</plist>
"""
    plist_path.write_text(plist_content, encoding="utf-8")
    subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True)
    subprocess.run(["launchctl", "load", str(plist_path)], check=True)
    return plist_path


def uninstall_launchd_agent() -> None:
    plist_path = Path.home() / "Library" / "LaunchAgents" / "com.morpheflow.runner.plist"
    if plist_path.exists():
        subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True)
        plist_path.unlink(missing_ok=True)


def _load_dotenv_if_present() -> None:
    env_file = REPO_ROOT / ".env"
    if not env_file.is_file():
        return
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def main() -> int:
    _load_dotenv_if_present()
    parser = argparse.ArgumentParser(description="Build on macOS, upload to GitHub Releases, report to Cloudflare Worker, and auto-clean all files.")
    parser.add_argument("--target", default="", help="Single package name (e.g. com.reddit.frontpage). Empty = all enabled apps.")
    parser.add_argument("--worker-url", default=os.environ.get("CLOUDFLARE_WORKER_URL", DEFAULT_WORKER_URL))
    parser.add_argument("--webhook-secret", default=os.environ.get("WEBHOOK_SECRET", ""))
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", DEFAULT_GITHUB_REPO))
    parser.add_argument("--arch", default="", help="Override target arch (e.g. arm64-v8a)")
    parser.add_argument("--daemon", action="store_true", help="Poll Cloudflare Worker queue and drain updates one by one.")
    parser.add_argument("--poll-interval", type=int, default=30, help="Seconds between queue polls in --daemon mode.")
    parser.add_argument("--install-launchd", action="store_true", help="Install & start macOS LaunchAgent for automatic background queue draining.")
    parser.add_argument("--uninstall-launchd", action="store_true", help="Unload & remove macOS LaunchAgent.")
    args = parser.parse_args()

    try:
        if args.install_launchd:
            p = install_launchd_agent(args.poll_interval)
            print(f"[✓] Installed and started LaunchAgent: {p}")
            return 0
        if args.uninstall_launchd:
            uninstall_launchd_agent()
            print("[✓] Uninstalled LaunchAgent")
            return 0
        if args.daemon:
            return run_daemon(args.worker_url, args.webhook_secret, args.repo, args.arch, args.poll_interval)
        return run_mac_build(args.target, args.worker_url, args.webhook_secret, args.repo, args.arch)
    finally:
        cleanup_repo_artifacts()


if __name__ == "__main__":
    raise SystemExit(main())
