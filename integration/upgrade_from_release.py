"""
Upgrade from the latest GitHub release to this build, on the running Splunk.

Not collected by the other integration runs (the file name does not start with test_): CI runs
it on its own, last, because it swaps the app under Splunk and restarts it twice.

  1. Install the release tarball over the app directory (local/ and metadata/local.meta kept,
     as an upgrade keeps them) and restart.
  2. With the released code: save the Configuration page's AI tab (endpoint at the mock LLM,
     model, an API key), the Logging tab and a custom prompt through the release's own
     settings handler, and call cim_mapping once so the release is seen to work.
  3. Install this build the same way and restart.

The new code must then use what the release left: every setting, the encrypted API key (still
in the credential store, still masked in the settings collection) and the custom prompt, with
no reconfiguration. The oracles are outside the app: the raw `configs/conf-*` endpoints, the
`storage/passwords` endpoint, and the mock LLM's request log (what the new code really sent,
with which key, model and prompt).

Environment: UPGRADE_FROM (a release tarball) or GITHUB_REPOSITORY and GITHUB_TOKEN (the
latest release's tarball is downloaded); NEW_BUILD (an unpacked copy of the app to install,
separate from the directory bind-mounted into the container, which this test overwrites).
"""
from __future__ import annotations

import json
import os
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import pytest

from conftest import APP, CONTAINER, _loads
from test_mock_llm_e2e import CONF, ENDPOINT, MODEL, SETTINGS, cim_mapping, mock_requests, mock_reset

APP_DIR = f"/opt/splunk/etc/apps/{APP}"
NEW_BUILD = os.path.abspath(os.environ.get("NEW_BUILD", "new-build/" + APP))
REALM = f"__REST_CREDENTIAL__#{APP}#configs/conf-cim-plicity_settings"
PASSWORDS = f"/servicesNS/nobody/{APP}/storage/passwords"

KEY = "mock-ok-upgrade-" + uuid.uuid4().hex
LOGLEVEL = "DEBUG"  # not the default (INFO), so a lost setting shows
MARKER = "UPGRADE-GUIDANCE-MARKER-91c4"
GUIDANCE = (MARKER + " Map each field. Model: {cim_model}. Available: {available_cim_fields}.\n"
            "Extracted fields from the log data:\n{extracted_fields}\nYour instructions are: map them.")
FIELDS = [{"name": "user", "value": "john"}, {"name": "client_ip", "value": "10.1.2.3"}]


def _docker(*args, user="root", timeout=600):
    p = subprocess.run(["docker", "exec", "-u", user, CONTAINER, *args], capture_output=True, text=True,
                       timeout=timeout)
    return p.returncode, p.stdout + p.stderr


def _release_tarball(workdir):
    local = os.environ.get("UPGRADE_FROM")
    if local:
        return local
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not repo:
        pytest.fail("set UPGRADE_FROM, or GITHUB_REPOSITORY (and GITHUB_TOKEN) to fetch the latest release")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "cimplicity-upgrade-test"}
    if token:
        headers["Authorization"] = "Bearer " + token
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
            release = json.loads(r.read())
    except urllib.error.HTTPError:
        headers.pop("Authorization", None)  # a public repo's releases need no token
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as r:
            release = json.loads(r.read())
    assets = [a for a in release["assets"] if a["name"].startswith(APP + "-") and a["name"].endswith(".tar.gz")]
    assert assets, f"release {release.get('tag_name')} has no {APP} tarball"
    path = os.path.join(workdir, assets[0]["name"])

    # The asset API answers with a redirect to a signed download URL, which must be fetched
    # without the token (urllib would forward it).
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    req = urllib.request.Request(assets[0]["url"], headers={**headers, "Accept": "application/octet-stream"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=300) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if e.code not in (301, 302, 303, 307, 308):
            raise
        with urllib.request.urlopen(e.headers["Location"], timeout=300) as r:
            data = r.read()
    with open(path, "wb") as f:
        f.write(data)
    return path


def _extract(tarball, workdir):
    dest = os.path.join(workdir, "release")
    os.makedirs(dest)
    with tarfile.open(tarball) as t:
        for m in t.getmembers():
            assert not (m.name.startswith("/") or ".." in m.name.split("/")), f"unsafe member {m.name}"
        t.extractall(dest)
    app = os.path.join(dest, APP)
    assert os.path.isfile(os.path.join(app, "default", "app.conf")), f"{tarball} holds no {APP}/default/app.conf"
    return app


def _version(app_dir):
    """[launcher] version from an app directory's default/app.conf."""
    section = None
    for line in open(os.path.join(app_dir, "default", "app.conf")):
        line = line.strip()
        if line.startswith("["):
            section = line
        elif section == "[launcher]" and line.replace(" ", "").startswith("version="):
            return line.split("=", 1)[1].strip()
    raise AssertionError(f"no [launcher] version in {app_dir}")


def _wait_ready(splunk, timeout=900):
    """The app's own persistent handler answers ok three times in a row (splunkd is up
    well before freshly installed handlers are reachable)."""
    deadline, good = time.time() + timeout, 0
    while time.time() < deadline and good < 3:
        try:
            st, body = splunk.get(f"/services/{APP}/ping")
            good = good + 1 if st == 200 and (_loads(body) or {}).get("ok") is True else 0
        except Exception:
            good = 0
        time.sleep(5)
    assert good >= 3, "the app did not answer ping after the restart"


def install(splunk, app_dir):
    """Replace the app with app_dir as an upgrade does (local/ and metadata/local.meta kept),
    restart Splunk and wait for it. Returns the version the running app reports."""
    rc, out = _docker("sh", "-c", "rm -r -f /tmp/upgrade-src && mkdir -p /tmp/upgrade-src")
    assert rc == 0, out
    p = subprocess.run(["docker", "cp", app_dir, f"{CONTAINER}:/tmp/upgrade-src/{APP}"], capture_output=True,
                       text=True, timeout=300)
    assert p.returncode == 0, p.stderr
    script = f"""
set -e
cd {APP_DIR}
find . -mindepth 1 -maxdepth 1 ! -name local ! -name metadata -exec rm -r {{}} +
find metadata -mindepth 1 ! -name local.meta -exec rm -r {{}} + 2>/dev/null || true
cp -R /tmp/upgrade-src/{APP}/. .
chown -R splunk:splunk .
chmod -R a+rwX .
"""
    rc, out = _docker("sh", "-c", script)
    assert rc == 0, f"installing {app_dir} failed: {out[-2000:]}"
    rc, out = _docker("/opt/splunk/bin/splunk", "restart", "--accept-license", "--answer-yes", "--no-prompt",
                      user="splunk", timeout=900)
    assert rc == 0, f"splunk restart failed: {out[-2000:]}"
    _wait_ready(splunk)
    st, body = splunk.get(f"/services/apps/local/{APP}")
    assert st == 200, f"{APP} not installed after the swap: {st} {body[:300]}"
    return json.loads(body)["entry"][0]["content"].get("version")


def _stanza(splunk, name):
    st, body = splunk.get(f"{CONF}/{name}")
    assert st == 200, f"conf-cim-plicity_settings/{name} -> {st}: {body[:300]}"
    return _loads(body)["entry"][0]["content"]


def _stored_key(splunk):
    """The API key as splunkd's credential store holds it, or None. UCC keeps one credential
    per encrypted field of a settings stanza (realm + ai_configuration), its clear text the value
    (or a JSON object of the encrypted fields); solnlib may split a long one over several entries whose user names
    carry a `splunk_cred_sep` suffix."""
    st, body = splunk.get(PASSWORDS, count=0)
    assert st == 200, f"listing the credential store -> {st}: {body[:300]}"
    parts = sorted((e["content"].get("username") or "", e["content"].get("clear_password") or "")
                   for e in _loads(body)["entry"]
                   if e["content"].get("realm") == REALM
                   and (e["content"].get("username") or "").startswith("ai_configuration"))
    if not parts:
        seen = sorted((e["content"].get("realm"), e["content"].get("username")) for e in _loads(body)["entry"])
        return f"<no credential for {REALM}; the store holds {seen}>"
    # solnlib ends each stored value with a "``splunk_cred_sep``" marker.
    clear = "".join(p for _, p in parts).split("``splunk_cred_sep``")[0]
    try:
        parsed = json.loads(clear)
    except ValueError:
        return clear  # the key itself
    return parsed.get("api_key") if isinstance(parsed, dict) else clear


def _snapshot(splunk):
    ai = _stanza(splunk, "ai_configuration")
    return {
        "ai": {k: ai.get(k) for k in ("api_endpoint", "model", "backend", "pii_detectors")},
        "logging": _stanza(splunk, "logging").get("log_level"),
        "prompt": _stanza(splunk, "prompts").get("cim_mapping_guidance"),
        "stored_key": _stored_key(splunk),
    }


@pytest.fixture(scope="module")
def upgrade(splunk):
    assert os.path.isfile(os.path.join(NEW_BUILD, "default", "app.conf")), f"no build at {NEW_BUILD}"
    work = tempfile.mkdtemp(prefix="upgrade_")
    release_dir = _extract(_release_tarball(work), work)
    out = {"release_version": _version(release_dir), "new_version": _version(NEW_BUILD)}
    try:
        # 1-2: the release, configured through its own handlers.
        out["installed_release"] = install(splunk, release_dir)
        st, body = splunk.post_form(f"{SETTINGS}/ai_configuration",
                                    {"api_endpoint": ENDPOINT, "model": MODEL, "api_key": KEY})
        assert st == 200, f"save the AI tab with the release -> {st}: {body[:400]}"
        st, body = splunk.post_form(f"{SETTINGS}/logging", {"log_level": LOGLEVEL})
        assert st == 200, f"save the Logging tab with the release -> {st}: {body[:400]}"
        st, body = splunk.post_form(f"{SETTINGS}/prompts", {"cim_mapping_guidance": GUIDANCE})
        assert st == 200, f"save the Prompts tab with the release -> {st}: {body[:400]}"
        out["release_snapshot"] = _snapshot(splunk)
        st, body = splunk.get(SETTINGS)
        out["release_collection"] = (st, _loads(body))
        mock_reset()
        out["release_call"] = cim_mapping(splunk)
        out["release_sent"] = mock_requests()

        # 3: this build over it.
        out["installed_new"] = install(splunk, NEW_BUILD)
        out["new_snapshot"] = _snapshot(splunk)
        st, body = splunk.get(SETTINGS)
        out["new_collection"] = (st, body, _loads(body))
        mock_reset()
        out["new_call"] = cim_mapping(splunk)
        out["new_sent"] = mock_requests()
        yield out
    finally:
        name = urllib.parse.quote(f"{REALM}:ai_configuration:", safe="")
        splunk.remove(f"{PASSWORDS}/{name}")
        splunk.post_form(f"{CONF}/ai_configuration", {"api_key": "", "api_endpoint": "", "model": ""})
        splunk.post_form(f"{CONF}/logging", {"log_level": "INFO"})
        splunk.post_form(f"{CONF}/prompts", {"cim_mapping_guidance": ""})
        if _version(NEW_BUILD) != (out.get("installed_new") or ""):
            install(splunk, NEW_BUILD)  # never leave the release installed


def _diag(u):
    return (f"\nrelease {u['release_version']} -> build {u['new_version']}"
            f"\nrelease snapshot {u.get('release_snapshot')}\nnew snapshot {u.get('new_snapshot')}")


def test_each_version_was_really_installed(upgrade):
    assert upgrade["installed_release"] == upgrade["release_version"], _diag(upgrade)
    assert upgrade["installed_new"] == upgrade["new_version"], _diag(upgrade)
    assert upgrade["release_version"] != upgrade["new_version"], "release and build have the same version"


def test_the_release_was_configured_and_working(upgrade):
    # Precondition for everything below: the release really held the state to carry over.
    snap = upgrade["release_snapshot"]
    assert snap["ai"]["api_endpoint"] == ENDPOINT and snap["ai"]["model"] == MODEL, snap
    assert snap["logging"] == LOGLEVEL and snap["prompt"] == GUIDANCE, snap
    assert snap["stored_key"] == KEY, "the release did not keep the key in the credential store"
    status, payload = upgrade["release_call"]
    assert status == 200 and isinstance(payload, list) and payload, payload
    sent = upgrade["release_sent"]
    assert [r["authorization"] for r in sent] == ["Bearer " + KEY], sent  # control for the mock's request log


def test_settings_survived(upgrade):
    assert upgrade["new_snapshot"]["ai"] == upgrade["release_snapshot"]["ai"], _diag(upgrade)
    assert upgrade["new_snapshot"]["logging"] == LOGLEVEL, _diag(upgrade)


def test_the_custom_prompt_survived_unchanged(upgrade):
    assert upgrade["new_snapshot"]["prompt"] == GUIDANCE, _diag(upgrade)


def test_the_api_key_survived_in_the_credential_store_and_stays_masked(upgrade):
    assert upgrade["new_snapshot"]["stored_key"] == KEY, "the stored API key is gone or changed" + _diag(upgrade)
    status, body, parsed = upgrade["new_collection"]
    assert status == 200, f"listing all settings after the upgrade -> {status}: {body[:300]}"
    assert KEY not in body, "the settings collection echoes the API key after the upgrade"
    entries = {e["name"]: e["content"] for e in parsed["entry"]}
    assert entries["ai_configuration"]["api_key"] == "******", entries["ai_configuration"]


def test_the_new_code_calls_the_model_with_what_the_release_left(upgrade):
    status, payload = upgrade["new_call"]
    assert status == 200 and isinstance(payload, list) and payload, (status, payload)
    sent = upgrade["new_sent"]
    assert len(sent) == 1, sent
    req = sent[0]
    assert req["authorization"] == "Bearer " + KEY
    assert req["model"] == MODEL and req["path"] == "/v1/chat/completions", req
    prompt = req["messages"][0]["content"]
    assert prompt.startswith(MARKER), prompt[:300]
    assert "john" in prompt and "10.1.2.3" in prompt
