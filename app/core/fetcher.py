#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Author: @spacemany2k38
# 2025-12-24

import hashlib
import hmac
import http.client
import json
import os
import shutil
import ssl
import tarfile
import urllib.error
import urllib.request
from pathlib import Path
from ..utils.logger import get_logger
from ..utils.names import NAME_RULE, VERSION_RULE, is_valid_name, is_valid_version
from ..utils.paths import get_cache_path, get_temp_cache_dir
from ..utils.platform import get_platform_string
from .config import GITHUB_API, GITHUB_RAW, PYNOSAUR_ORG
from .errors import IntegrityError, PgetError

_CERT_PATHS = [
    "/etc/ssl/cert.pem",
    "/etc/ssl/certs/ca-certificates.crt",
    "/opt/homebrew/etc/openssl@3/cert.pem",
    "/usr/local/etc/openssl@3/cert.pem",
    "/opt/homebrew/etc/openssl/cert.pem",
    "/usr/local/etc/openssl/cert.pem",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
    "/etc/ssl/ca-bundle.pem",
]

_DIGEST_PREFIX = "sha256:"


def sha256_file(path):
    """SHA-256 of a file, as lowercase hex."""
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_cert_failure(error):
    """True if a URLError was caused by certificate verification."""
    reason = getattr(error, "reason", None)
    if isinstance(reason, ssl.SSLCertVerificationError):
        return True
    return "CERTIFICATE_VERIFY_FAILED" in str(reason)


def _build_ssl_context(verify):
    """Build an SSL context that works across macOS/Linux Python installs.

    Returns None only when certificates cannot be verified at all.
    """
    if not verify:
        return ssl._create_unverified_context()

    ctx = ssl.create_default_context()
    try:
        urllib.request.urlopen(
            urllib.request.Request("https://api.github.com"),
            timeout=5,
            context=ctx,
        )
        return ctx
    except urllib.error.HTTPError:
        # GitHub answered (rate limit, etc.): the certificate was accepted.
        return ctx
    except (urllib.error.URLError, OSError) as e:
        if not _is_cert_failure(e):
            # Offline or timed out: the default certificates are not the
            # problem, so keep verifying with them.
            return ctx

    try:
        import certifi
        ctx.load_verify_locations(certifi.where())
        return ctx
    except (ImportError, OSError):
        pass

    for path in _CERT_PATHS:
        if os.path.isfile(path):
            try:
                ctx = ssl.create_default_context(cafile=path)
                return ctx
            except (OSError, ssl.SSLError):
                continue

    return None


class GitHubFetcher:
    """Fetches packages from GitHub pynosaur organization."""

    def __init__(self, verify_ssl=True):
        self.logger = get_logger()
        self.org = PYNOSAUR_ORG
        self.api_base = GITHUB_API
        self.raw_base = GITHUB_RAW
        self.verify_ssl = verify_ssl

        if not verify_ssl:
            self.ssl_context = ssl._create_unverified_context()
            self.logger.warning(
                'SSL verification disabled - not recommended for security!',
            )
        else:
            self.ssl_context = _build_ssl_context(verify=True)
            if self.ssl_context is None:
                raise PgetError(
                    "No CA certificates found, so GitHub cannot be verified. "
                    "Install your system's CA certificates and try again, or "
                    "pass --no-verify-ssl to go ahead without verification."
                )

    def _check_name(self, app_name):
        """Refuse names that could point outside the pynosaur organization."""
        if not is_valid_name(app_name):
            raise PgetError(f"Invalid package name '{app_name}': {NAME_RULE}")

    def _check_version(self, version):
        if not is_valid_version(version):
            raise PgetError(f"Invalid version '{version}': {VERSION_RULE}")

    def fetch_json(self, url, timeout=30):
        """Fetch a URL and return parsed JSON (None on error/404)."""
        try:
            req = urllib.request.Request(url)
            req.add_header('Accept', 'application/vnd.github.v3+json')

            with urllib.request.urlopen(
                req, timeout=timeout, context=self.ssl_context,
            ) as response:
                return json.loads(response.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code in (403, 429):
                raise PgetError(
                    f"GitHub refused the request (HTTP {e.code}), most likely "
                    "its hourly rate limit. Wait a few minutes and try again."
                ) from e
            raise PgetError(f"GitHub returned HTTP {e.code} for {url}") from e
        except urllib.error.URLError as e:
            self.logger.error(f"Network error: {e.reason}")
            return None
        except (OSError, http.client.HTTPException, ValueError) as e:
            self.logger.error(f"Network error: {e}")
            return None

    def url_exists(self, url, timeout=5):
        """Check if a URL is reachable without downloading the body."""
        try:
            req = urllib.request.Request(url, method='HEAD')
            urllib.request.urlopen(
                req, timeout=timeout, context=self.ssl_context,
            )
            return True
        except (urllib.error.URLError, OSError, http.client.HTTPException):
            return False

    def _api_request(self, url):
        """Make API request to GitHub."""
        return self.fetch_json(url)

    def _download_file(self, url, dest_path):
        """Download file from URL.

        The data lands in a temporary file first and is renamed into place
        only when complete, so a broken download never leaves a half file.
        """
        self.logger.debug(f"Downloading from {url}")
        part_path = dest_path.with_name(dest_path.name + ".part")

        try:
            with urllib.request.urlopen(
                url, timeout=60, context=self.ssl_context,
            ) as response:
                total_size = response.getheader('Content-Length')
                if total_size:
                    total_size = int(total_size)
                    size_mb = total_size / (1024 * 1024)
                    self.logger.info(f"Downloading {dest_path.name} ({size_mb:.1f} MB)")

                content = response.read()
                if total_size and len(content) != total_size:
                    self.logger.error(
                        f"Download failed: got {len(content)} of {total_size} bytes",
                    )
                    return None

                dest_path.parent.mkdir(parents=True, exist_ok=True)
                with part_path.open('wb') as f:
                    f.write(content)
                os.replace(part_path, dest_path)

                self.logger.info(f"Downloaded {dest_path.name}")
                return dest_path
        except urllib.error.URLError as e:
            self.logger.error(f"Download failed: {getattr(e, 'reason', e)}")
        except (OSError, http.client.HTTPException) as e:
            self.logger.error(f"Download failed: {e}")

        try:
            part_path.unlink()
        except OSError:
            pass
        return None

    def _safe_extractall(self, tar, extract_root):
        """Manual member validation for Pythons without extraction
        filters: skip members that would land outside extract_root."""
        root = Path(extract_root).resolve()
        safe_members = []
        for member in tar.getmembers():
            target = (root / member.name).resolve()
            if root != target and root not in target.parents:
                self.logger.warning(
                    f"Skipping unsafe archive member: {member.name}",
                )
                continue
            safe_members.append(member)
        tar.extractall(path=extract_root, members=safe_members)

    def get_repo_info(self, app_name):
        """Get repository information."""
        self._check_name(app_name)
        url = f"{self.api_base}/repos/{self.org}/{app_name}"
        self.logger.debug(f"Fetching repo info: {url}")
        return self._api_request(url)

    def get_latest_release(self, app_name):
        """Get latest release information."""
        self._check_name(app_name)
        url = f"{self.api_base}/repos/{self.org}/{app_name}/releases/latest"
        self.logger.debug(f"Fetching latest release: {url}")
        return self._api_request(url)

    def get_release_by_tag(self, app_name, tag):
        """Get specific release by tag.

        Args:
            app_name: Name of the app
            tag: Tag name (e.g., "v0.1.0" or "0.1.0")

        Returns:
            Release info dict or None if not found
        """
        self._check_name(app_name)
        self._check_version(tag)
        # Ensure tag has 'v' prefix
        if not tag.startswith('v'):
            tag = f"v{tag}"

        url = f"{self.api_base}/repos/{self.org}/{app_name}/releases/tags/{tag}"
        self.logger.debug(f"Fetching release {tag}: {url}")
        return self._api_request(url)

    def _download_release_asset(self, app_name, release, asset_name):
        """Download a named asset from a GitHub release and verify it.

        The file must match the SHA-256 that GitHub publishes for the asset.
        Raises IntegrityError when it does not, or when no checksum exists.
        """
        assets = release.get("assets", []) if release else []
        match = next((a for a in assets if a.get("name") == asset_name), None)
        if not match:
            self.logger.warning(f"Release missing required asset: {asset_name}")
            return None

        download_url = match.get("browser_download_url")
        if not download_url:
            self.logger.error(f"Asset {asset_name} missing download URL")
            return None

        digest = str(match.get("digest") or "").strip().lower()
        expected = digest[len(_DIGEST_PREFIX):]
        if not digest.startswith(_DIGEST_PREFIX) or len(expected) != 64:
            raise IntegrityError(
                f"GitHub published no SHA-256 checksum for {asset_name}, so "
                "it cannot be verified and was not installed. "
                f"To install from source instead: pget install --script {app_name}"
            )

        cache_path = get_cache_path(app_name, asset_name)
        result = self._download_file(download_url, cache_path)
        if not result:
            return None

        actual = sha256_file(result)
        if not hmac.compare_digest(actual, expected):
            try:
                result.unlink()
            except OSError:
                pass
            raise IntegrityError(
                f"Checksum mismatch for {asset_name}: expected {expected}, "
                f"got {actual}. The download was deleted and nothing was "
                "installed."
            )

        self.logger.info(f"Verified {asset_name} (sha256 {actual[:16]})")
        return result

    def download_binary(self, app_name, platform=None, version=None):
        """Download compiled binary for platform.

        Args:
            app_name: Name of the app
            platform: Platform string (default: auto-detect)
            version: Specific version to download (e.g., "0.1.0"), or None for latest

        Returns:
            Tuple of (binary_path, version) or (None, None) if not found
        """
        if platform is None:
            platform = get_platform_string()

        # Get specific or latest release
        if version:
            release = self.get_release_by_tag(app_name, version)
            if not release:
                self.logger.error(f"Release v{version} not found for {app_name}")
                return None, None
        else:
            release = self.get_latest_release(app_name)
            if not release:
                self.logger.debug("No releases found")
                return None, None

        version_tag = release.get("tag_name", "unknown")
        version_clean = str(version_tag).lstrip('v')
        self.logger.progress(
            f"Looking for binary: {app_name}-{version_clean}-{platform} "
            f"(or legacy {app_name}-{platform})",
        )
        # Versioned asset first, then legacy name-platform only. Releases
        # name 64-bit Intel/AMD builds "amd64"; pget calls them "x86_64".
        platforms = [platform]
        if platform.endswith("-x86_64"):
            platforms.append(platform[:-len("x86_64")] + "amd64")
        candidates = [
            f"{app_name}-{version_clean}-{name}" for name in platforms
        ] + [f"{app_name}-{name}" for name in platforms]
        published = {a.get("name") for a in release.get("assets", [])}
        cache_path = None
        for binary_name in candidates:
            if binary_name not in published:
                continue
            cache_path = self._download_release_asset(
                app_name, release, binary_name,
            )
            if cache_path:
                break
        if not cache_path:
            self.logger.debug(f"No binary found for {platform}")
            return None, version_tag

        return cache_path, version_tag

    def download_source(self, app_name, ref="main", edge=False, version=None):
        """Download source code archive.

        Args:
            app_name: Name of the app
            ref: Git ref to download (default: main)
            edge: If True, always use main branch; if False, prefer latest release
            version: Specific version to download (e.g., "0.1.0"), overrides edge mode
        """
        self._check_name(app_name)
        if version:
            self._check_version(version)
        if not is_valid_name(ref):
            raise PgetError(f"Invalid git ref '{ref}'")
        self.logger.progress(f"Downloading source for {app_name}")

        # Use specific version if provided
        if version:
            tag = f"v{version}" if not version.startswith('v') else version
            url = f"{self.api_base}/repos/{self.org}/{app_name}/tarball/{tag}"
            cache_path = get_cache_path(app_name, f"{app_name}-{tag}.tar.gz")
            result = self._download_file(url, cache_path)
            if result:
                return result, tag
            self.logger.error(f"Failed to download source for version {version}")
            return None, None

        # Use latest release tag if not in edge mode
        if not edge:
            release = self.get_latest_release(app_name)
            if release:
                tag = release.get("tag_name", ref)
                url = f"{self.api_base}/repos/{self.org}/{app_name}/tarball/{tag}"
                cache_path = get_cache_path(app_name, f"{app_name}-{tag}.tar.gz")
                result = self._download_file(url, cache_path)
                if result:
                    return result, tag

        # Fallback to main branch (or always use main in edge mode)
        url = f"{self.api_base}/repos/{self.org}/{app_name}/tarball/{ref}"
        cache_path = get_cache_path(app_name, f"{app_name}-{ref}.tar.gz")

        result = self._download_file(url, cache_path)
        if result:
            return result, ref

        return None, None

    def download_app_directory(self, app_name, ref="main", edge=False, version=None):
        """Download full source tarball and extract.

        Args:
            app_name: Name of the app
            ref: Git ref to download (default: main)
            edge: If True, use main branch; if False, prefer latest release
            version: Specific version to download (e.g., "0.1.0")
        """
        (tar_path, version_tag) = self.download_source(
            app_name,
            ref,
            edge=edge,
            version=version,
        )
        if not tar_path:
            return None

        # Start from an empty directory: a tree left by an earlier version
        # must never be picked up in place of the one just downloaded.
        extract_root = get_temp_cache_dir(app_name) / "src"
        shutil.rmtree(extract_root, ignore_errors=True)
        extract_root.mkdir(parents=True, exist_ok=True)

        self.logger.info(f"Extracting source code...")
        try:
            with tarfile.open(tar_path, "r:gz") as tar:
                try:
                    # Reject absolute paths, traversal, and links that
                    # escape the extraction root (tar path traversal).
                    tar.extractall(path=extract_root, filter="data")
                except TypeError:
                    # Python builds without the filter parameter
                    self._safe_extractall(tar, extract_root)
            self.logger.info("Extraction complete")
        except (tarfile.TarError, OSError, EOFError) as e:
            self.logger.error(f"Failed to extract source: {e}")
            return None

        # GitHub tarball creates top-level dir like pynosaur-yday-<hash>
        # Pick first directory
        children = [p for p in extract_root.iterdir() if p.is_dir()]
        if not children:
            self.logger.error("Extracted archive is empty")
            return None

        return children[0], version_tag

    def _download_directory(self, api_url, dest_dir):
        """Recursively download directory contents."""
        contents = self._api_request(api_url)
        if not contents:
            return

        dest_dir.mkdir(parents=True, exist_ok=True)

        for item in contents:
            if item["type"] == "file":
                file_url = item["download_url"]
                file_path = dest_dir / item["name"]
                self._download_file(file_url, file_path)
            elif item["type"] == "dir":
                self._download_directory(item["url"], dest_dir / item["name"])

