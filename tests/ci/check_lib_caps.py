#!/usr/bin/env python3
"""Fail unless every runtime library in ucc-app/lib/requirements.txt is pinned or capped.

ucc-gen vendors whatever pip resolves on build day into the app's lib/. A library held by a
floor only (``solnlib>=8``) takes the next major without anyone choosing it. Held by an exact
pin (``solnlib==8.1.0``, as today) or a cap below the next major, a new version arrives as a
Dependabot pull request that runs the full Splunk matrix.

The libraries the handlers import directly must be listed at all, or nothing holds them.
The UCC build tool in build-requirements.txt is checked the same way.

usage: check_lib_caps.py [lib-requirements.txt [build-requirements.txt]]
"""
import re
import sys

REQUIRED_RUNTIME = ("solnlib", "splunktaucclib", "splunk-sdk", "scrubadub")
REQUIRED_BUILD = ("splunk-add-on-ucc-framework",)


def parse(path):
    reqs = {}
    for raw in open(path).read().splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        m = re.match(r"([A-Za-z0-9_.-]+)\s*(.*)$", line)
        reqs[m.group(1).lower().replace("_", "-")] = m.group(2)
    return reqs


def bounded(spec):
    """True for an exact pin, a compatible-release pin or an explicit upper bound."""
    return bool(re.search(r"(^|,)\s*(==|~=|<=|<)\s*\d", spec))


def problems(path, required):
    reqs = parse(path)
    bad = []
    for name in required:
        if name not in reqs:
            bad.append("%s is not in %s, so nothing holds it" % (name, path))
    for name, spec in sorted(reqs.items()):
        if not bounded(spec):
            bad.append("%s%s in %s has no upper bound or pin" % (name, spec, path))
    return bad


if __name__ == "__main__":
    lib = sys.argv[1] if len(sys.argv) > 1 else "ucc-app/lib/requirements.txt"
    build = sys.argv[2] if len(sys.argv) > 2 else "build-requirements.txt"
    errors = problems(lib, REQUIRED_RUNTIME) + problems(build, REQUIRED_BUILD)
    for e in errors:
        print("::error::" + e)
    sys.exit(1 if errors else 0)
