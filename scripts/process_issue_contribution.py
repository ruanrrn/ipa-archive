#!/usr/bin/env python3
"""Validate and normalize a delisted-app contribution GitHub Issue payload.

Security notes:
- All untrusted issue text is read strictly from environment variables (never interpolated in shell).
- Output JSON is reconstructed from a strict field whitelist so credentials/extra fields cannot leak.
- Optional icon downloads are restricted to an HTTPS allowlist, capped at 2 MiB, and verified by magic bytes.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MAX_ICON_BYTES = 2 * 1024 * 1024
ALLOWED_ICON_HOST_PATTERNS = (
    re.compile(r"^is\d-ssl\.mzstatic\.com$", re.IGNORECASE),
    re.compile(r"^github\.com$", re.IGNORECASE),
    re.compile(r"^user-images\.githubusercontent\.com$", re.IGNORECASE),
    re.compile(r"^private-user-images\.githubusercontent\.com$", re.IGNORECASE),
    re.compile(r"^objects\.githubusercontent\.com$", re.IGNORECASE),
)

APP_ID_RE = re.compile(r"^\d{5,15}$")
BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{2,150}$")
COUNTRY_RE = re.compile(r"^[A-Z]{2,3}$")
VERSION_ID_RE = re.compile(r"^\d{1,20}$")
FENCED_JSON_RE = re.compile(r"```(?:json)?\s*\r?\n(\{[\s\S]*?\})\s*\r?\n```", re.IGNORECASE)
IMAGE_URL_RE = re.compile(
    r"https://(?:github\.com/user-attachments/assets/[A-Za-z0-9._-]+|"
    r"user-images\.githubusercontent\.com/[^\s)\"'>]+|"
    r"is\d-ssl\.mzstatic\.com/[^\s)\"'>]+)"
)


class ContributionError(Exception):
    def __init__(self, reason: str, message: str, should_close: bool = False):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.should_close = should_close


def is_placeholder_name(value: str) -> bool:
    t = value.strip()
    if not t or t.lower() == "unknown" or t == "未知应用":
        return True
    return bool(re.match(r"^app id[:\s]", t, re.IGNORECASE))


def extract_json_payload(body: str) -> dict[str, Any]:
    for match in FENCED_JSON_RE.finditer(body):
        raw = match.group(1).strip()
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    # Fallback: Issue Form raw JSON without code fences
    trimmed = body.strip()
    first = trimmed.find("{")
    last = trimmed.rfind("}")
    if first >= 0 and last > first:
        try:
            parsed = json.loads(trimmed[first : last + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    raise ContributionError(
        "invalid_json",
        "未能在 Issue 正文中解析出合法的 JSON 对象。请确保使用 ```json ... ``` 代码块包裹应用元数据。",
        should_close=False,
    )


def sanitize_text(value: Any, max_len: int) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value).strip()
    if not cleaned:
        return None
    return cleaned[:max_len]


def normalize_payload(raw: dict[str, Any]) -> tuple[dict[str, Any], str | None, bool]:
    app_id = str(raw.get("id") or raw.get("app_id") or "").strip()
    if not APP_ID_RE.match(app_id):
        raise ContributionError(
            "invalid_app_id",
            f"字段 `id`（Apple App ID）无效：`{app_id or '空'}`，必须为 5-15 位纯数字。",
        )

    name = sanitize_text(raw.get("name"), 120)
    if not name or is_placeholder_name(name):
        raise ContributionError(
            "invalid_name",
            f"字段 `name` 无效或为占位名：`{name or '空'}`，请提供真实应用名称。",
        )

    bundle_id = sanitize_text(raw.get("bundle_id"), 150)
    if bundle_id and (
        bundle_id.lower() == "unknown.bundle" or not BUNDLE_ID_RE.match(bundle_id)
    ):
        bundle_id = None

    artist_name = sanitize_text(raw.get("artist_name"), 120)
    if artist_name and artist_name.lower() in {"未知开发者", "local-download-records", "user", "unknown"}:
        artist_name = None

    raw_countries = raw.get("countries")
    countries: list[str] = []
    if isinstance(raw_countries, list):
        for item in raw_countries:
            code = str(item or "").strip().upper()
            if COUNTRY_RE.match(code) and code not in countries:
                countries.append(code)
            if len(countries) >= 10:
                break
    if not countries:
        countries = ["CN"]

    raw_notes = raw.get("notes")
    notes: list[str] = []
    if isinstance(raw_notes, list):
        for item in raw_notes:
            note = sanitize_text(item, 200)
            if note and note not in notes:
                notes.append(note)
            if len(notes) >= 10:
                break

    raw_versions = raw.get("versions")
    if not isinstance(raw_versions, list) or not raw_versions:
        raise ContributionError(
            "missing_versions",
            "字段 `versions` 不能为空，至少需要包含 1 条版本信息。",
        )

    versions: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for item in raw_versions:
        if not isinstance(item, dict):
            continue
        ver = sanitize_text(item.get("version"), 40)
        if not ver:
            continue
        ver_id_raw = str(item.get("version_id") or "").strip()
        ver_id = ver_id_raw if VERSION_ID_RE.match(ver_id_raw) else ""
        key = (ver, ver_id)
        if key in seen_keys:
            continue
        seen_keys.add(key)

        released_at = sanitize_text(item.get("released_at"), 40)
        desc = sanitize_text(item.get("description"), 200)
        source = sanitize_text(item.get("source"), 32) or "community"
        if source not in {"local", "external", "community", "timbrd", "bilin"}:
            source = "community"

        size_bytes = item.get("size_bytes")
        if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes <= 0:
            size_bytes = None

        entry: dict[str, Any] = {
            "version_id": ver_id,
            "version": ver,
            "released_at": released_at,
            "size_bytes": size_bytes,
            "description": desc,
            "source": source,
        }
        versions.append(entry)
        if len(versions) >= 200:
            break

    if not versions:
        raise ContributionError(
            "missing_versions",
            "字段 `versions` 中未找到任何包含有效 `version` 字段的条目。",
        )

    icon_url = sanitize_text(raw.get("icon_url"), 500)
    auto_enrich_versions = bool(raw.get("auto_enrich_versions"))

    detail: dict[str, Any] = {
        "id": app_id,
        "name": name,
        "bundle_id": bundle_id,
        "artist_name": artist_name,
        "icon_asset": None,
        "delisted": True,
        "notes": notes,
        "countries": countries,
        "versions": versions,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    return detail, icon_url, auto_enrich_versions


def _semver_key(version: str) -> tuple[int, ...]:
    parts = [int(p) for p in re.findall(r"\d+", version or "")]
    return tuple(parts) if parts else (0,)


def _fetch_json(url: str, timeout: int = 12) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": "ipa-archive-bot"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            return None
        return json.loads(resp.read().decode("utf-8", "replace"))


def enrich_external_versions(
    app_id: str, countries: list[str], existing: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    region = (countries[0] if countries else "CN").upper()
    sources = [
        (
            "timbrd",
            f"https://api.timbrd.com/apple/app-version/index.php?id={urllib.parse.quote(app_id)}&country={urllib.parse.quote(region)}",
        ),
        (
            "bilin",
            f"https://apis.bilin.eu.org/history/{urllib.parse.quote(app_id)}?country={urllib.parse.quote(region)}",
        ),
    ]

    merged = list(existing)
    seen_versions: set[str] = {str(v.get("version") or "").strip() for v in merged}

    for source_name, url in sources:
        try:
            data = _fetch_json(url)
        except Exception:
            continue
        items = data if isinstance(data, list) else (data.get("data") if isinstance(data, dict) else None)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            ver = sanitize_text(str(item.get("bundle_version") or item.get("version") or ""), 40)
            if not ver or ver in seen_versions:
                continue
            ver_id_raw = str(item.get("external_identifier") or item.get("version_id") or "").strip()
            ver_id = ver_id_raw if VERSION_ID_RE.match(ver_id_raw) else ""
            released_at = sanitize_text(
                item.get("created_at") or item.get("released_at"), 40
            )
            raw_size = item.get("size_bytes") if item.get("size_bytes") is not None else item.get("size")
            size_bytes = (
                raw_size
                if (isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size > 0)
                else None
            )
            merged.append(
                {
                    "version_id": ver_id,
                    "version": ver,
                    "released_at": released_at,
                    "size_bytes": size_bytes,
                    "description": None,
                    "source": source_name,
                }
            )
            seen_versions.add(ver)
            if len(merged) >= 200:
                break
        if len(merged) >= 200:
            break

    merged.sort(key=lambda item: _semver_key(str(item.get("version") or "")), reverse=True)
    return merged[:200]


def check_still_on_store(app_id: str, countries: list[str]) -> str | None:
    probe_regions: list[str] = []
    for r in [*countries, "CN", "US"]:
        if r not in probe_regions:
            probe_regions.append(r)

    for region in probe_regions:
        url = f"https://itunes.apple.com/lookup?id={urllib.parse.quote(app_id)}&country={urllib.parse.quote(region)}"
        req = urllib.request.Request(url, headers={"User-Agent": "ipa-archive-bot"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                if resp.status != 200:
                    continue
                data = json.loads(resp.read().decode("utf-8", "replace"))
                if int(data.get("resultCount") or 0) > 0:
                    return region
        except Exception:
            continue
    return None


def is_allowed_icon_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    return any(p.match(parsed.hostname) for p in ALLOWED_ICON_HOST_PATTERNS)


def detect_image_kind(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


def try_fetch_icon(
    candidate_urls: list[str], dest_path: Path, gh_token: str | None
) -> bool:
    for url in candidate_urls:
        if not url or not is_allowed_icon_url(url):
            continue
        headers = {"User-Agent": "ipa-archive-bot"}
        parsed = urllib.parse.urlparse(url)
        if gh_token and parsed.hostname and parsed.hostname.lower().endswith("github.com"):
            headers["Authorization"] = f"Bearer {gh_token}"
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                if resp.status != 200:
                    continue
                # Verify final redirected host is also allowed
                if not is_allowed_icon_url(resp.geturl()):
                    continue
                data = resp.read(MAX_ICON_BYTES + 1)
                if not data or len(data) > MAX_ICON_BYTES:
                    continue
                kind = detect_image_kind(data)
                if not kind:
                    continue
                dest_path.parent.mkdir(parents=True, exist_ok=True)
                if kind == "png":
                    dest_path.write_bytes(data)
                    return True
                # Convert JPEG/WebP to PNG when Pillow is installed
                try:
                    from io import BytesIO
                    from PIL import Image

                    img = Image.open(BytesIO(data)).convert("RGBA")
                    img.save(dest_path, format="PNG")
                    return True
                except Exception:
                    continue
        except Exception:
            continue
    return False


def write_output(name: str, value: str) -> None:
    out_file = os.environ.get("GITHUB_OUTPUT")
    if not out_file:
        print(f"[output] {name}={value}")
        return
    with open(out_file, "a", encoding="utf-8") as fh:
        if "\n" in value:
            delim = "EOF_CONTRIB_OUT"
            fh.write(f"{name}<<{delim}\n{value}\n{delim}\n")
        else:
            fh.write(f"{name}={value}\n")


def main() -> int:
    repo_root = Path(os.environ.get("REPO_ROOT", ".")).resolve()
    issue_body = os.environ.get("ISSUE_BODY", "")
    gh_token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")

    try:
        raw = extract_json_payload(issue_body)
        detail, json_icon_url, auto_enrich_versions = normalize_payload(raw)
        app_id = detail["id"]

        # 1. Duplicate check on main
        target_json = repo_root / "apps" / "delisted" / f"{app_id}.json"
        if target_json.exists():
            raise ContributionError(
                "duplicate_main",
                f"应用 `{detail['name']}` (`{app_id}`) 已存在于社区归档主分支（`apps/delisted/{app_id}.json`），无需重复提交。",
                should_close=True,
            )

        # 2. Verify app is actually delisted on App Store
        found_region = check_still_on_store(app_id, detail["countries"])
        if found_region:
            raise ContributionError(
                "still_on_store",
                f"应用 `{detail['name']}` (`{app_id}`) 在 **{found_region}** 区 App Store 仍可搜索到，暂不符合已下架归档条件。",
                should_close=True,
            )

        # 2.5 Auto-enrich historical versions when client slimmed URL payload
        if auto_enrich_versions:
            detail["versions"] = enrich_external_versions(
                app_id, detail["countries"], detail["versions"]
            )

        # 3. Optional icon fetch (JSON icon_url or dragged GitHub attachment image in Issue body)
        body_urls = IMAGE_URL_RE.findall(issue_body)
        icon_candidates = [u for u in [json_icon_url, *body_urls] if u]
        icon_rel = f"assets/icons/{app_id[:2]}/{app_id}.png"
        icon_path = repo_root / icon_rel
        icon_saved = try_fetch_icon(icon_candidates, icon_path, gh_token)
        if icon_saved:
            detail["icon_asset"] = icon_rel
        else:
            detail.pop("icon_asset", None)

        # Strip None values for clean schema parity
        clean_detail = {k: v for k, v in detail.items() if v is not None}

        target_json.parent.mkdir(parents=True, exist_ok=True)
        target_json.write_text(
            json.dumps(clean_detail, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        write_output("ok", "true")
        write_output("app_id", app_id)
        write_output("app_name", clean_detail["name"])
        write_output("bundle_id", clean_detail.get("bundle_id") or "unknown")
        write_output("version_count", str(len(clean_detail["versions"])))
        write_output("json_path", f"apps/delisted/{app_id}.json")
        write_output("icon_path", icon_rel if icon_saved else "")
        return 0

    except ContributionError as err:
        write_output("ok", "false")
        write_output("error_reason", err.reason)
        write_output("error_message", err.message)
        write_output("should_close", "true" if err.should_close else "false")
        print(f"Validation failed ({err.reason}): {err.message}", file=sys.stderr)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
