"""No API key in any Splunk log, index or configuration file (L10).

The app holds one credential: the LLM api_key on the Configuration page. It is stored
encrypted in passwords.conf and must never appear in clear anywhere else: not in
cim-plicity.log, not in splunkd.log or any other file under var/log/splunk, not in any
indexed event (the app's logs are indexed into _internal), and not in a conf file.

Runs last (the zz in the name; pytest collects files alphabetically). It calls both AI
handlers with a unique key at DEBUG level, through the success path and through every
failure path (the places a key is most likely to leak: exception text, request dumps), then
looks for the key in the places above.

Positive controls, so a scan that cannot see anything cannot pass:
* the mock's request log shows the key really left the app as the bearer token;
* a string the app does log (the model name) is found by the same file scan and the same
  index search.
"""
import json
import time
import urllib.parse
import uuid

import pytest

from conftest import APP, _loads, container_exec
from test_mock_llm_e2e import (CONF, ENDPOINT, MODEL, SETTINGS, ai_detection, cim_mapping, clear_key,
                               mock_requests, mock_reset)

LOG_DIR = "/opt/splunk/var/log/splunk"
CONF_DIRS = ("/opt/splunk/etc/apps/" + APP, "/opt/splunk/etc/system", "/opt/splunk/etc/users")
SCENARIOS = ("mock-ok", "mock-fence", "mock-500", "mock-401", "mock-empty", "mock-garbage")


def _grep(pattern, *paths):
    code, out = container_exec("grep", "-rlF", "--", pattern, *paths)
    assert code in (0, 1), f"grep failed ({code}) on {paths}: {out[:300]}"
    return [line for line in out.splitlines() if line]


@pytest.fixture(scope="module")
def secrets(splunk):
    """One unique key per scenario, each used on both handlers at DEBUG level."""
    status, body = splunk.get(f"{CONF}/logging")
    assert status == 200, body[:300]
    level = _loads(body)["entry"][0]["content"].get("log_level", "INFO")
    status, body = splunk.post_form(f"{SETTINGS}/logging", {"log_level": "DEBUG"})
    assert status == 200, body[:300]
    mock_reset()
    keys = {sc: f"{sc}-{uuid.uuid4().hex}" for sc in SCENARIOS}
    try:
        for key in keys.values():
            status, body = splunk.post_form(f"{SETTINGS}/ai_configuration",
                                            {"api_endpoint": ENDPOINT, "model": MODEL, "api_key": key})
            assert status == 200, body[:300]
            cim_mapping(splunk)
            ai_detection(splunk)
        # Reading the settings back is another place a key could be echoed.
        splunk.get(SETTINGS)
        sent = mock_requests()
        # Conf files are scanned now, while the last key is still stored: clearing it
        # would blank the very file this looks at.
        conf_hits = {k: _grep(k, *CONF_DIRS) for k in keys.values()}
        conf_control = _grep(ENDPOINT, *CONF_DIRS)
    finally:
        clear_key(splunk)
        splunk.post_form(f"{SETTINGS}/logging", {"log_level": level})
    yield {"keys": keys, "sent": sent, "conf_hits": conf_hits, "conf_control": conf_control}


def test_positive_control_every_key_really_left_the_app(secrets):
    bearers = [r["authorization"] for r in secrets["sent"]]
    for key in secrets["keys"].values():
        assert bearers.count("Bearer " + key) == 2, (key, bearers)  # one per handler


def test_positive_control_the_file_scan_can_see_the_apps_log_lines(secrets):
    # The app logs the endpoint it calls; the same scan must find that line.
    assert any(p.endswith("cim-plicity.log") for p in _grep(ENDPOINT, LOG_DIR)), "scan cannot see cim-plicity.log"


def test_no_key_in_any_splunk_log_file(secrets):
    for key in secrets["keys"].values():
        assert _grep(key, LOG_DIR) == [], f"{key} found in {_grep(key, LOG_DIR)}"


def test_no_key_in_any_configuration_file_in_clear(secrets):
    # passwords.conf holds it encrypted; settings and every other conf must not hold it.
    for key, hits in secrets["conf_hits"].items():
        assert hits == [], f"{key} found in {hits}"
    # Positive control: the same scan finds the endpoint the settings do hold in clear.
    assert secrets["conf_control"], "the conf scan cannot see the settings the test wrote"


def _search(splunk, spl):
    return splunk.oneshot(spl, earliest_time="-30m", latest_time="now")


def test_no_key_in_any_indexed_event(splunk, secrets):
    # The app's logs are indexed into _internal; wait until the lines from this run are
    # there (the positive control), then look for the keys.
    control = f'search index=_internal source=*cim-plicity.log "mockllm:8080"'
    deadline = time.time() + 180
    while time.time() < deadline and not _search(splunk, control):
        time.sleep(5)
    assert _search(splunk, control), "the app's own log lines never reached _internal: the search cannot see them"
    for key in secrets["keys"].values():
        spl = f'search (index=* OR index=_*) _raw="*{key}*" | head 5 | table index source _raw'
        found = _search(splunk, spl)
        assert found == [], f"{key} is indexed: {json.dumps(found)[:500]}"


def test_the_key_is_not_in_a_settings_read_back(splunk):
    key = "mock-ok-" + uuid.uuid4().hex
    status, body = splunk.post_form(f"{SETTINGS}/ai_configuration",
                                    {"api_endpoint": ENDPOINT, "model": MODEL, "api_key": key})
    assert status == 200 and key not in body, body[:300]
    try:
        for path in (SETTINGS, f"{SETTINGS}/ai_configuration", f"{CONF}/ai_configuration",
                     f"/servicesNS/nobody/{APP}/configs/conf-cim-plicity_settings"):
            status, body = splunk.get(path)
            assert key not in body, f"{path} echoes the key"
        # Positive control: the same GET does return the stanza.
        assert MODEL in body
    finally:
        clear_key(splunk)
