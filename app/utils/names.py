#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Author: @spacemany2k38
# 2026-12-26

import re

# Package names become part of URLs and of paths under ~/.pget, so only
# plain names are accepted: no slashes, no dots, no leading dash.
_NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$')
_VERSION_RE = re.compile(r'^v?[0-9][0-9A-Za-z.+-]{0,31}$')

NAME_RULE = "use letters, digits, '-' and '_' only"
VERSION_RULE = "use a version such as 0.1.0"


def is_valid_name(name):
    """True if name is a plain package name."""
    return isinstance(name, str) and bool(_NAME_RE.match(name))


def is_valid_version(version):
    """True if version is a plain version string such as 0.1.0 or v0.1.0."""
    if not isinstance(version, str) or '..' in version:
        return False
    return bool(_VERSION_RE.match(version))
