#!/usr/bin/env python3
"""Fail unless every Python REST handler in the shipped package runs on Python 3.13.

All six handlers are persistent `[script:...]` stanzas (plus one `admin_external`). A stanza
without `python.required = 3.13` and `python.version = python3` runs on Splunk's older default
Python, which cannot import the cp313 libraries vendored into lib/ (persistconn then answers
"bad character in reply size", and splunkd.log does not say why).

The shared app-package action's `require-python` checks only `handlertype = python` stanzas,
so it never looked at the `script:` handlers. This reads the restmap.conf inside the tarball
that ships and checks every stanza that names a handler script.

usage: check_restmap_python.py <package.tar.gz> [3.13]
"""
import configparser
import sys
import tarfile


def stanzas(tarball):
    with tarfile.open(tarball) as t:
        member = next((m for m in t.getmembers() if m.name.endswith("/default/restmap.conf")), None)
        if member is None:
            sys.exit("no default/restmap.conf in " + tarball)
        raw = t.extractfile(member).read().decode("utf-8")
    conf = configparser.ConfigParser(interpolation=None, strict=False)
    conf.optionxform = str
    conf.read_string(raw)
    return {s: dict(conf.items(s)) for s in conf.sections()}


def problems(tarball, want="3.13"):
    bad, handlers = [], 0
    for name, kv in stanzas(tarball).items():
        is_handler = "script" in kv or "handlerfile" in kv or kv.get("handlertype") == "python"
        if not is_handler:
            continue
        handlers += 1
        if kv.get("python.required") != want or kv.get("python.version") != "python3":
            bad.append("restmap.conf [%s] lacks python.required = %s / python.version = python3" % (name, want))
    if handlers == 0:
        bad.append("no handler stanzas found in restmap.conf: the check is blind")
    return bad


if __name__ == "__main__":
    errors = problems(sys.argv[1], *(sys.argv[2:3]))
    for e in errors:
        print("::error::" + e)
    sys.exit(1 if errors else 0)
