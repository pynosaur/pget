#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Author: @spacemany2k38
# 2025-12-24

import os
import platform
import shutil
import stat
import subprocess
from pathlib import Path
from ..utils.paths import (
    get_binary_path,
    find_existing_binary,
    get_doc_dir,
    get_app_dir,
    get_temp_cache_dir,
    ensure_dirs,
    ensure_path_in_shell,
    link_to_system_bin,
    unlink_from_system_bin,
)
from ..core.script_installer import PGET_SCRIPTS, uninstall_script
from ..utils.logger import get_logger
from ..utils.metadata import save_package_info, get_package_version, remove_package_info


class Installer:
    """Handles package installation."""

    def __init__(self):
        self.logger = get_logger()
        ensure_dirs()

    def install_doc_files(self, source_path, app_name):
        """Install app documentation files to helpers/<name>/doc/."""
        doc_source = source_path / "doc"
        if not doc_source.exists() or not doc_source.is_dir():
            self.logger.debug(f"No doc directory found for {app_name}")
            return

        # Ensure helper directory exists
        app_dir = get_app_dir(app_name)
        app_dir.mkdir(parents=True, exist_ok=True)

        doc_dest = get_doc_dir(app_name)

        # Remove old docs if they exist
        if doc_dest.exists():
            shutil.rmtree(doc_dest)

        # Copy doc directory
        shutil.copytree(doc_source, doc_dest)
        self.logger.debug(f"Installed documentation for {app_name}")

    def _sanitize_binary(self, binary_path):
        """Clear quarantine attributes and ad-hoc codesign on macOS.
        Prevents Gatekeeper from killing unsigned downloaded binaries."""
        if platform.system() != "Darwin":
            return
        try:
            subprocess.run(
                ["xattr", "-cr", str(binary_path)],
                capture_output=True, check=False,
            )
            subprocess.run(
                ["codesign", "--force", "--sign", "-", str(binary_path)],
                capture_output=True, check=False,
            )
            self.logger.debug(f"Signed {binary_path.name} for macOS")
        except FileNotFoundError:
            pass

    def binary_runs(self, binary_path):
        """True if the program starts on this machine (`--version` exits 0).

        A release binary can be valid and still not run here, for example
        when the system C library is older than the one it was built with.
        """
        try:
            result = subprocess.run(
                [str(binary_path), "--version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            self.logger.debug(f"{binary_path.name} did not start: {e}")
            return False
        if result.returncode != 0:
            lines = result.stderr.decode(errors="replace").strip().splitlines()
            if lines:
                self.logger.debug(lines[0])
        return result.returncode == 0

    def _place_binary(self, source, dest, check=False):
        """Put an executable at dest in one step.

        The new file is prepared next to dest and renamed over it, so dest is
        always either the old program or the complete new one, and replacing
        a program that is running works. With check=True the new file must
        start on this machine first; if it does not, dest is left untouched
        and False is returned.
        """
        staged = dest.with_name(f".{dest.name}.new")
        try:
            shutil.copy(source, staged)
            staged.chmod(
                staged.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH,
            )
            self._sanitize_binary(staged)
            if check and not self.binary_runs(staged):
                return False
            os.replace(staged, dest)
            return True
        finally:
            if staged.exists():
                staged.unlink()

    def install_binary(self, binary_path, app_name, version, source_url, platform):
        """Install binary to ~/.pget/bin."""
        dest = get_binary_path(app_name)

        self.logger.progress(f"Installing {app_name} to {dest}")

        # Copy binary to bin directory and make it executable, but only if
        # it actually runs here. Otherwise the caller installs from source.
        if not self._place_binary(binary_path, dest, check=True):
            self.logger.warning(
                f"The {app_name} release binary does not run on this system "
                "(it was built for a newer one); installing from source instead"
            )
            return False

        # Drop any script-mode tree so ~/.pget/script/<app> is not confused with
        # Nuitka onefile extraction or stale wrappers (fixes broken bin stubs).
        uninstall_script(app_name)

        # Save metadata
        save_package_info(app_name, version, source_url, platform)

        self.logger.success(f"{app_name} installed successfully")
        ensure_path_in_shell()
        link_to_system_bin(app_name)
        return True

    def install_with_bazel(self, source_path, app_name, version, source_url, platform):
        """Build and install using Bazel (required when no release binary)."""
        module_bazel = source_path / "MODULE.bazel"
        build_file = source_path / "BUILD"
        if not module_bazel.exists() and not build_file.exists():
            self.logger.error(
                'Bazel build requested but MODULE.bazel/BUILD not found in source',
            )
            return False

        bazel = shutil.which("bazelisk") or shutil.which("bazel")
        if not bazel:
            self.logger.error(
                'Bazel is required but not found. Please install Bazel (or bazelisk) '
                'and retry.'
            )
            return False

        target = f"//:{app_name}_bin"
        self.logger.info(f"Building {app_name} with Bazel+Nuitka ({target})")
        self.logger.info("This may take several minutes...")

        try:
            # Clean bazel cache to ensure fresh build
            self.logger.debug("Cleaning bazel cache for fresh build")
            subprocess.run(
                [bazel, "clean"],
                cwd=source_path,
                check=False,  # Don't fail if clean fails
                capture_output=True,
            )

            subprocess.run(
                [bazel, "build", target],
                cwd=source_path,
                check=True,
            )
        except subprocess.CalledProcessError as e:
            self.logger.error(f"Bazel build failed with exit code {e.returncode}")
            return False

        built_path = source_path / "bazel-bin" / app_name

        if not built_path.exists():
            self.logger.error(f"Bazel artifact not found: {built_path}")
            return False

        dest = get_binary_path(app_name)

        self.logger.progress(f"Installing {app_name} to {dest}")
        self._place_binary(built_path, dest)

        # Install documentation
        self.install_doc_files(source_path, app_name)

        # Save metadata
        save_package_info(app_name, version, source_url, platform)

        self.logger.success(f"{app_name} installed successfully (bazel build)")
        ensure_path_in_shell()
        link_to_system_bin(app_name)
        return True

    def uninstall(self, app_name):
        """Uninstall a package - removes binary, helper directory, and temp cache."""
        local = get_binary_path(app_name)
        found = find_existing_binary(app_name)
        if not found and not local.is_symlink():
            self.logger.error(f"{app_name} is not installed")
            return False

        self.logger.progress(f"Uninstalling {app_name}")
        # The link in the system bin goes first (it is recognised by where
        # it points), then the program itself in ~/.pget/bin.
        unlink_from_system_bin(app_name)
        if local.exists() or local.is_symlink():
            local.unlink()
        elif found.exists():
            # An older pget left a copy that only lives in the system bin.
            found.unlink()

        # Remove entire helper directory (doc, data, config, cache, metadata)
        app_dir = get_app_dir(app_name)
        if app_dir.exists():
            shutil.rmtree(app_dir)
            self.logger.debug(f"Removed helper directory: {app_dir}")

        # Remove script directory if installed as script
        uninstall_script(app_name)

        # Clear temp download cache to prevent stale versions
        temp_cache = get_temp_cache_dir(app_name)
        if temp_cache.exists():
            shutil.rmtree(temp_cache)
            self.logger.debug(f"Cleared download cache: {temp_cache}")

        self.logger.success(f"{app_name} uninstalled successfully")
        return True

    def is_installed(self, app_name):
        """Check if package is installed."""
        return find_existing_binary(app_name) is not None

    def get_installed_version(self, app_name):
        """Get version of installed package."""
        return get_package_version(app_name)

