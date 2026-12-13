#!/usr/bin/env python3
"""Archive official builds to GitHub Releases. All source-specific values
(hosts, paths, file naming, product label) are supplied at run time via the
``UNLOCKGO_MIRROR_CONFIG`` secret (JSON) — nothing source-specific is baked in."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

USER_AGENT = "Mozilla/5.0 (release-mirror/1.0)"
CONFIG_ENV = "UNLOCKGO_MIRROR_CONFIG"
MAX_ASSET_BYTES = 2_000_000_000
SUMS = "SHA256SUMS.txt"

_VERSION_RE = re.compile(r"[0-9]+(?:\.[0-9]+)*(?:-[0-9A-Za-z.]+)?")


@dataclass(frozen=True)
class Platform:
    key: str
    feed_path: str
    files_prefix: str
    source_name_template: str  # expected final file name on the source
    asset_template: str        # published asset name
    backfill: tuple[str, ...] = ()  # older versions still hosted on the source

    @property
    def secrets(self) -> list[str]:
        return [self.feed_path, self.files_prefix, self.source_name_template]


@dataclass(frozen=True)
class Config:
    feed_host: str
    files_host: str
    product_label: str
    platforms: tuple[Platform, ...]

    def feed_url(self, platform: Platform) -> str:
        return f"https://{self.feed_host}{platform.feed_path}"

    def secrets(self) -> list[str]:
        values = [self.feed_host, self.files_host]
        for p in self.platforms:
            values += [*p.secrets, self.feed_url(p)]
        return [v for v in values if v]


def load_config(source: dict) -> Config:
    try:
        platforms = tuple(
            Platform(
                key=str(p["key"]),
                feed_path=str(p["feed_path"]),
                files_prefix=str(p["files_prefix"]),
                source_name_template=str(p["source_name_template"]),
                asset_template=str(p["asset_template"]),
                backfill=tuple(str(v) for v in p.get("backfill", [])),
            )
            for p in source["platforms"]
        )
        config = Config(
            feed_host=str(source["feed_host"]),
            files_host=str(source["files_host"]),
            product_label=str(source["product_label"]),
            platforms=platforms,
        )
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Invalid mirror config: {exc}") from exc
    if not platforms:
        raise ValueError("platforms must not be empty")
    for p in platforms:
        if not p.feed_path.startswith("/"):
            raise ValueError("feed_path must start with '/'")
        if not (p.files_prefix.startswith("/") and p.files_prefix.endswith("/")):
            raise ValueError("files_prefix must start and end with '/'")
        if "{version}" not in p.source_name_template or "{version}" not in p.asset_template:
            raise ValueError("name templates must contain '{version}'")
        if not all(_VERSION_RE.fullmatch(v) for v in p.backfill):
            raise ValueError("backfill entries must be versions")
    return config


def load_config_from_env(config_path: str | None) -> Config:
    if config_path:
        text = Path(config_path).read_text(encoding="utf-8")
    else:
        text = os.environ.get(CONFIG_ENV, "").strip()
        if not text:
            raise ValueError(
                f"No mirror config: set the {CONFIG_ENV} environment variable "
                "(a GitHub Actions secret in CI) or pass --config <file.json>."
            )
    return load_config(json.loads(text))


def version_key(version: str) -> tuple[int, ...]:
    head = version.split("-", 1)[0]
    return tuple(int(part) for part in head.split("."))


@dataclass(frozen=True)
class Build:
    platform: Platform
    version: str
    url: str
    md5: str

    @property
    def prerelease(self) -> bool:
        return "-" in self.version

    @property
    def tag(self) -> str:
        return f"v{self.version}"

    @property
    def asset_name(self) -> str:
        return self.platform.asset_template.format(version=self.version)

    @property
    def source_name(self) -> str:
        return self.platform.source_name_template.format(version=self.version)


class _HostGuard(urllib.request.HTTPRedirectHandler):
    """Refuse any redirect hop that leaves the expected host."""

    def __init__(self, host: str) -> None:
        self.host = host

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        _check_https_host(newurl, self.host)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _check_https_host(url: str, host: str) -> urllib.parse.ParseResult:
    parsed = urllib.parse.urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != host
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Unexpected URL")
    return parsed


def _open(url: str, host: str, timeout: int):
    _check_https_host(url, host)
    opener = urllib.request.build_opener(_HostGuard(host))
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return opener.open(request, timeout=timeout)


def fetch_feed(config: Config, platform: Platform) -> Build:
    with _open(config.feed_url(platform), config.feed_host, 60) as response:
        data = json.loads(response.read().decode("utf-8-sig", errors="replace"))
    version = str(data.get("Version", "")).strip()
    url = str(data.get("Download URL", "")).strip()
    md5 = str(data.get("Md5sum", "")).strip().lower()
    if not _VERSION_RE.fullmatch(version) or not url:
        raise ValueError(f"[{platform.key}] feed has no usable version / URL")
    if md5 and not re.fullmatch(r"[0-9a-f]{32}", md5):
        md5 = ""
    _check_https_host(url, config.files_host)
    return Build(platform=platform, version=version, url=url, md5=md5)


def backfill_builds(config: Config, platform: Platform, skip: set[str]) -> list[Build]:
    return [
        Build(
            platform=platform,
            version=version,
            url=f"https://{config.files_host}{platform.files_prefix}"
                f"{platform.source_name_template.format(version=version)}",
            md5="",
        )
        for version in platform.backfill
        if version not in skip
    ]


def download(config: Config, build: Build, destination: Path) -> str:
    sha256 = hashlib.sha256()
    md5 = hashlib.md5()  # noqa: S324 - integrity cross-check against the feed only
    size = 0
    with _open(build.url, config.files_host, 600) as response:
        final = _check_https_host(response.geturl(), config.files_host)
        if not final.path.startswith(build.platform.files_prefix):
            raise ValueError(f"[{build.platform.key}] download path outside the expected prefix")
        if Path(final.path).name != build.source_name:
            raise ValueError(f"[{build.platform.key}] download file name does not match the feed version")
        with destination.open("wb") as output:
            while chunk := response.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_ASSET_BYTES:
                    raise ValueError(f"{build.asset_name} exceeds {MAX_ASSET_BYTES} bytes")
                output.write(chunk)
                sha256.update(chunk)
                md5.update(chunk)
    if size == 0:
        raise ValueError(f"{build.asset_name} is empty")
    if build.md5 and md5.hexdigest() != build.md5:
        raise ValueError(f"{build.asset_name} MD5 does not match the feed")
    return sha256.hexdigest()


def list_releases(repo: str) -> dict[str, set[str]]:
    releases: dict[str, set[str]] = {}
    page = 1
    while True:
        batch = json.loads(subprocess.check_output(
            ["gh", "api", f"repos/{repo}/releases?per_page=100&page={page}"], text=True))
        for release in batch:
            releases[release["tag_name"]] = {
                a["name"] for a in release.get("assets", []) if a.get("state") == "uploaded"
            }
        if len(batch) < 100:
            return releases
        page += 1


def existing_sums(repo: str, tag: str, directory: Path) -> dict[str, str]:
    result = subprocess.run(
        ["gh", "release", "download", tag, "--repo", repo, "--pattern", SUMS,
         "--dir", str(directory), "--clobber"],
        capture_output=True, text=True,
    )
    path = directory / SUMS
    if result.returncode != 0 or not path.exists():
        return {}
    sums: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2:
            sums[parts[1].strip()] = parts[0]
    return sums


def publish(repo: str, config: Config, build: Build, exists: bool, is_latest: bool) -> None:
    with tempfile.TemporaryDirectory(prefix="release-") as temporary:
        directory = Path(temporary)
        work = directory / "dl"
        work.mkdir()
        asset = work / build.asset_name
        checksum = download(config, build, asset)
        sums = existing_sums(repo, build.tag, directory) if exists else {}
        sums[build.asset_name] = checksum
        checksums = work / SUMS
        checksums.write_text(
            "".join(f"{digest}  {name}\n" for name, digest in sorted(sums.items())),
            encoding="utf-8",
        )
        if exists:
            subprocess.run(["gh", "release", "upload", build.tag, str(asset), str(checksums),
                            "--repo", repo, "--clobber"], check=True)
            return
        channel = "pre-release" if build.prerelease else "stable"
        notes = directory / "RELEASE_NOTES.md"
        notes.write_text(
            f"{config.product_label} {build.version} · {channel}\n\n"
            "Official builds mirrored byte-for-byte for version archival / offline use.\n"
            f"Checksums: `{SUMS}`.\n",
            encoding="utf-8",
        )
        subprocess.run([
            "gh", "release", "create", build.tag,
            "--repo", repo,
            "--title", f"{config.product_label} {build.version}",
            "--notes-file", str(notes),
            "--prerelease" if build.prerelease else "--latest" if is_latest else "--latest=false",
            str(asset), str(checksums),
        ], check=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config")
    parser.add_argument("--include-prereleases", action="store_true")
    parser.add_argument("--max-per-run", type=int, default=16)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.max_per_run <= 128:
        parser.error("--max-per-run must be between 1 and 128")

    try:
        config = load_config_from_env(args.config)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"Config error: {type(exc).__name__}", file=sys.stderr)
        return 1

    # On GitHub Actions, mask the source strings so no accidental print can leak
    # the source layout into the public run log.
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for secret in config.secrets():
            print(f"::add-mask::{secret}", flush=True)

    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not repo and not args.dry_run:
        print("Config error: GITHUB_REPOSITORY is not set", file=sys.stderr)
        return 1

    builds: list[Build] = []
    failures = 0
    for platform in config.platforms:
        current: set[str] = set()
        try:
            build = fetch_feed(config, platform)
            builds.append(build)
            current.add(build.version)
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"[{platform.key}] feed fetch failed: {type(exc).__name__}", file=sys.stderr)
        builds += backfill_builds(config, platform, current)

    if not args.include_prereleases:
        builds = [b for b in builds if not b.prerelease]

    try:
        releases = {} if args.dry_run else list_releases(repo)
    except Exception as exc:  # noqa: BLE001
        print(f"Listing releases failed: {type(exc).__name__}", file=sys.stderr)
        return 1

    known = [b.version for b in builds if not b.prerelease]
    known += [t[1:] for t in releases if t.startswith("v") and _VERSION_RE.fullmatch(t[1:]) and "-" not in t]
    latest = max(known, key=version_key) if known else None

    pending = sorted(
        (b for b in builds
         if b.tag not in releases or not {b.asset_name, SUMS} <= releases[b.tag]),
        key=lambda b: (version_key(b.version), b.platform.key),
    )
    print(f"Feeds report {len(builds)} builds; {len(pending)} not mirrored", flush=True)
    if args.dry_run:
        for b in pending[:args.max_per_run]:
            flag = " [Latest]" if b.version == latest else " [pre]" if b.prerelease else ""
            print(f"{b.tag}  {b.platform.key}  -> {b.asset_name}{flag}")
        return 1 if failures else 0

    published = 0
    for build in pending:
        if published >= args.max_per_run:
            break
        try:
            publish(repo, config, build, exists=build.tag in releases,
                    is_latest=build.version == latest)
            releases.setdefault(build.tag, set()).update({build.asset_name, SUMS})
            published += 1
            print(f"Published {build.tag} [{build.platform.key}] ({published}/{args.max_per_run})", flush=True)
        except Exception as exc:  # noqa: BLE001
            failures += 1
            print(f"Failed {build.tag} [{build.platform.key}]: {type(exc).__name__}", file=sys.stderr, flush=True)

    print(f"Published {published}; remaining {len(pending) - published}; failures {failures}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
