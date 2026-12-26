#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Author: @spacemany2k38
# 2026-12-26


class PgetError(Exception):
    """A failure pget reports to the user and stops on."""


class IntegrityError(PgetError):
    """A downloaded file does not match the checksum GitHub published."""
