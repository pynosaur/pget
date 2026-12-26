#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Author: @spacemany2k38
# 2025-12-24

import shutil
from pathlib import Path
from ..core.config import IGNORED_REPOS
from ..core.fetcher import GitHubFetcher
from ..core.installer import Installer
from ..core.script_installer import install_as_script
from ..utils.platform import get_platform_string
from ..utils.logger import get_logger
from ..utils.names import NAME_RULE, VERSION_RULE, is_valid_name, is_valid_version
from ..utils.paths import ensure_path_in_shell, ensure_system_path, link_to_system_bin
from .. import __version__ as PGET_VERSION


def _parse_names(args):
    """Parse app names with optional version specs.

    Returns list of tuples: [(app_name, version), ...]
    where version is None for latest or a string like "0.1.0"
    """
    apps = []
    for a in args:
        for part in a.split(","):
            part = part.strip()
            if part:
                # Parse app@version syntax
                if '@' in part:
                    app_name, version = part.split('@', 1)
                    apps.append((app_name.strip(), version.strip()))
                else:
                    apps.append((part, None))
    return apps


def run(args, replace=False):
    """Install one or more packages.

    Usage: pget install [--script|--build] [--edge] <app1>[,app2...]
            pget install [--script|--build] [--edge] app1 app2 ...

    replace=True (used by update) installs over a package that is already
    installed. The old version stays in place until the new one is ready.
    """
    if not args:
        logger = get_logger()
        logger.error(
            'Usage: pget install [--script|--build] [--edge] <app_name>[,app2...]',
        )
        return False

    # Check for --script flag (accept anywhere in args)
    script_mode = False
    if '--script' in args:
        script_mode = True
        args = [a for a in args if a != '--script']
        if not args:
            logger = get_logger()
            logger.error("Usage: pget install --script <app_name>[,app2...]")
            return False

    # Check for --build flag (accept anywhere in args)
    build_mode = False
    if '--build' in args:
        build_mode = True
        args = [a for a in args if a != '--build']
        if not args:
            logger = get_logger()
            logger.error("Usage: pget install --build <app_name>[,app2...]")
            return False

    # --build and --script are mutually exclusive
    if script_mode and build_mode:
        logger = get_logger()
        logger.error("--build and --script cannot be used together")
        logger.info(
            'Use --build to compile from source, or --script for Python wrapper',
        )
        return False

    # Check for --edge flag (accept anywhere in args)
    edge_mode = False
    if '--edge' in args:
        edge_mode = True
        args = [a for a in args if a != '--edge']
        if not args:
            logger = get_logger()
            logger.error("Usage: pget install --edge <app_name>[,app2...]")
            return False

    # Check for --no-verify-ssl flag (accept anywhere in args)
    no_verify_ssl = False
    if '--no-verify-ssl' in args:
        no_verify_ssl = True
        args = [a for a in args if a != '--no-verify-ssl']

    names = _parse_names(args)
    # Guard against stray flag tokens
    names = [n for n
        in names if n not in ('--script', '--edge', '--build', '--no-verify-ssl')]
    if not names:
        logger = get_logger()
        logger.error(
            'Usage: pget install [--script|--build] [--edge] [--no-verify-ssl] '
            '<app_name>[,app2...]'
        )
        return False

    logger = get_logger()
    fetcher = GitHubFetcher(verify_ssl=not no_verify_ssl)
    installer = Installer()
    overall_success = True

    for app_spec in names:
        # Unpack app name and optional version
        app_name, requested_version = (
            app_spec
            if isinstance(app_spec, tuple)
            else (app_spec, None)
        )

        if app_name in IGNORED_REPOS:
            logger.info(
                f"Skipping non-installable repo '{app_name}' (marked as webpage)",
            )
            overall_success = False
            continue

        if not is_valid_name(app_name):
            logger.error(f"Invalid package name '{app_name}': {NAME_RULE}")
            overall_success = False
            continue

        if requested_version and not is_valid_version(requested_version):
            logger.error(f"Invalid version '{requested_version}': {VERSION_RULE}")
            overall_success = False
            continue

        # Special-case installing pget itself from the local repo (only if no
        # specific version requested). Order: release binary, local Bazel, script.
        if app_name == "pget" and not requested_version:
            logger.info("Installing pget")
            source_path = Path(__file__).resolve().parents[2]
            platform = get_platform_string()
            repo_info = fetcher.get_repo_info(app_name)
            source_url = repo_info.get("html_url", "") if repo_info else ""
            module_bazel = source_path / "MODULE.bazel"
            build_file = source_path / "BUILD"
            has_bazel_project = module_bazel.exists() or build_file.exists()
            success = False

            if script_mode:
                logger.info(
                    "Installing pget from local tree as Python script (--script)",
                )
                success = install_as_script(
                    source_path,
                    app_name,
                    PGET_VERSION,
                    str(source_path),
                )
            elif build_mode:
                logger.info(
                    "Building pget from local source with Bazel+Nuitka (--build)",
                )
                success = installer.install_with_bazel(
                    source_path=source_path,
                    app_name=app_name,
                    version=PGET_VERSION,
                    source_url=str(source_path),
                    platform=platform,
                )
            else:
                binary_result = fetcher.download_binary(
                    app_name,
                    platform,
                    version=None,
                )
                if binary_result and binary_result[0]:
                    binary_path, version = binary_result
                    logger.debug("Downloading source for documentation")
                    use_edge = edge_mode and not requested_version
                    source_result = fetcher.download_app_directory(
                        app_name,
                        edge=use_edge,
                        version=None,
                    )
                    doc_source_path = source_result[0] if source_result else None
                    success = installer.install_binary(
                        binary_path=binary_path,
                        app_name=app_name,
                        version=version,
                        source_url=source_url,
                        platform=platform,
                    )
                    if success and doc_source_path:
                        installer.install_doc_files(doc_source_path, app_name)

                if not success:
                    bazel = shutil.which("bazelisk") or shutil.which("bazel")
                    if bazel and has_bazel_project:
                        logger.info(
                            "No usable release binary; building pget from local "
                            "source with Bazel+Nuitka",
                        )
                        success = installer.install_with_bazel(
                            source_path=source_path,
                            app_name=app_name,
                            version=PGET_VERSION,
                            source_url=str(source_path),
                            platform=platform,
                        )

                if not success:
                    logger.info(
                        "Installing pget from local tree as Python script "
                        "(no binary for this platform or download failed; "
                        "no Bazel build)",
                    )
                    success = install_as_script(
                        source_path,
                        app_name,
                        PGET_VERSION,
                        str(source_path),
                    )

            overall_success = overall_success and success
            if app_name == "pget" and success:
                ensure_path_in_shell()
                ensure_system_path()
                if link_to_system_bin(app_name):
                    logger.info(f"Linked pget to /usr/local/bin (available now).")
                else:
                    logger.info(
                        "Added ~/.pget/bin to PATH. Open a new shell to use 'pget'.",
                    )
            continue

        # Check if already installed and get available version
        if installer.is_installed(app_name) and not replace:
            current_version = installer.get_installed_version(app_name)

            # Allow reinstall if specific version is requested
            if requested_version:
                requested_tag = (
                    f"v{requested_version}"
                    if not requested_version.startswith('v')
                    else requested_version
                )
                current_tag = (
                    f"v{current_version}"
                    if not current_version.startswith('v')
                    else current_version
                )

                if requested_tag == current_tag:
                    logger.warning(
                        f'{app_name} {requested_version} is already installed',
                    )
                    logger.info(
                        "Use 'pget remove' to uninstall first if you want to reinstall",
                    )
                    overall_success = False
                    continue
                else:
                    logger.info(
                        f'Replacing {app_name} {current_version} with '
                        f'{requested_version}'
                    )
                    # Continue with installation: the new version is written
                    # over the old one only once it has been downloaded.
            else:
                # No specific version requested, check for updates
                from ..utils.metadata import get_package_info
                pkg_info = get_package_info(app_name)
                install_type = (
                    pkg_info.get('platform', 'unknown')
                    if pkg_info
                    else 'unknown'
                )

                type_msg = (
                    "script version"
                    if install_type == 'script'
                    else "binary version"
                )

                # Check for newer version
                release = fetcher.get_latest_release(app_name)
                if release:
                    latest_version = release.get("tag_name", "unknown").lstrip('v')
                    if (
                        latest_version != current_version and
                        latest_version != "unknown"
                    ):
                        logger.info(
                            f"{app_name} is already installed ({current_version}) "
                            f"\u2014 {latest_version} is available, run "
                            f"'pget update {app_name}'"
                        )
                    else:
                        logger.info(
                            f"{app_name} is already installed ({current_version})"
                        )
                else:
                    logger.info(
                        f"{app_name} is already installed ({current_version})"
                    )
                overall_success = False
                continue

        logger.info(f"Installing {app_name}")
        if requested_version:
            logger.info(f"Requesting version {requested_version}")
            if edge_mode:
                logger.warning("--edge ignored when specific version is requested")
        elif edge_mode:
            logger.info("Using --edge mode (latest main branch)")
        if build_mode:
            logger.info("Using --build mode (compile from source)")

        # Check if repo exists
        repo_info = fetcher.get_repo_info(app_name)
        if not repo_info:
            logger.error(f"Package '{app_name}' not found in pynosaur organization")
            overall_success = False
            continue

        # Check if repo has .program marker (indicates it's an installable app)
        program_url = (
            f"{fetcher.raw_base}/{fetcher.org}"
            f"/{app_name}/main/.program"
        )
        if not fetcher.url_exists(program_url):
            logger.error(
                f"'{app_name}' is not an installable program "
                f"(missing .program marker)",
            )
            logger.info(
                "This repository may be a website "
                "or documentation-only repo",
            )
            overall_success = False
            continue

        platform = get_platform_string()
        source_url = repo_info.get("html_url", "")

        success = False
        installed_version = None
        install_platform = None

        # Skip binary download if --script or --build flag is set
        if not script_mode and not build_mode:
            # Try to download binary first (release asset)
            binary_result = fetcher.download_binary(
                app_name,
                platform,
                version=requested_version,
            )
            if binary_result and binary_result[0]:
                binary_path, version = binary_result

                # Also download source for documentation
                logger.debug("Downloading source for documentation")
                # Don't use edge mode if specific version requested
                use_edge = edge_mode and not requested_version
                source_result = fetcher.download_app_directory(
                    app_name,
                    edge=use_edge,
                    version=requested_version,
                )
                source_path = source_result[0] if source_result else None

                # Install binary
                success = installer.install_binary(
                    binary_path=binary_path,
                    app_name=app_name,
                    version=version,
                    source_url=source_url,
                    platform=platform,
                )
                installed_version = version
                install_platform = platform

                # Install documentation if source was downloaded
                if success and source_path:
                    installer.install_doc_files(source_path, app_name)

        if not success:
            # Download source
            # Don't use edge mode if specific version requested
            use_edge = edge_mode and not requested_version
            source_result = fetcher.download_app_directory(
                app_name,
                edge=use_edge,
                version=requested_version,
            )
            if not source_result or not source_result[0]:
                logger.error(f"Failed to download {app_name}")
                overall_success = False
                continue

            source_path, version = source_result

            # Install as script if requested
            if script_mode:
                logger.info("Installing as Python script (no compilation)")
                success = install_as_script(source_path, app_name, version, source_url)
                installed_version = version
                install_platform = "script"
            # Build from source if requested or no binary available
            else:
                # Check if Bazel is available
                bazel = shutil.which("bazelisk") or shutil.which("bazel")
                if not bazel:
                    if build_mode:
                        logger.error("--build requires Bazel but it's not installed")
                        logger.info("Install Bazel or use: pget install --script <app>")
                        overall_success = False
                        continue

                    logger.info("No usable binary; installing as Python script")
                    success = install_as_script(
                        source_path,
                        app_name,
                        version,
                        source_url,
                    )
                    installed_version = version
                    install_platform = "script"
                else:
                    # Build with Bazel
                    if build_mode:
                        logger.info(
                            "Building from source with Bazel+Nuitka (--build mode)"
                        )
                    else:
                        logger.info(
                            "No release binary found; building with Bazel+Nuitka"
                        )
                    success = installer.install_with_bazel(
                        source_path=source_path,
                        app_name=app_name,
                        version=version,
                        source_url=source_url,
                        platform=platform,
                    )
                    installed_version = version
                    install_platform = platform

        # Add PATH for pget install
        if app_name == "pget" and success:
            ensure_path_in_shell()
            ensure_system_path()
            if link_to_system_bin(app_name):
                logger.info(f"Linked pget to /usr/local/bin (available now).")
            else:
                logger.info(
                    "Added ~/.pget/bin to PATH. "
                    "Open a new shell to use 'pget'.",
                )

        overall_success = overall_success and success

    return overall_success

