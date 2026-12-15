"""Kubernetes metadata validation."""

import re


def is_valid_label_value(value):
    return bool(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,61}[A-Za-z0-9])?", value))
