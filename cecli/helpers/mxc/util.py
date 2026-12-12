"""Shared helpers for the MXC integration."""

import copy
import os
import shlex

_UNSET = object()


def cache_get(coder, attr, default):
    """Read a cached value without treating MagicMock attributes as cache hits."""
    try:
        return coder.__dict__.get(attr, default)
    except AttributeError:
        return getattr(coder, attr, default)


def deep_copy(value):
    return copy.deepcopy(value)


def project_root(coder):
    root = getattr(coder, "primary_root", None) or getattr(coder, "root", None)

    return os.path.abspath(root) if root else os.getcwd()


def norm_path(path):
    return os.path.normcase(os.path.realpath(os.path.abspath(str(path))))


def is_within(path, roots):
    for root in roots:
        if path == root:
            return True

        prefix = root if root.endswith(os.sep) else root + os.sep

        if path.startswith(prefix):
            return True

    return False


def quote(value):
    return shlex.quote(value)
