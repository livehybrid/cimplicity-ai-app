"""The two AI handlers end to end on a real Splunk, against a mock LLM endpoint.

`cim_mapping` and `ai_detection` call an OpenAI-compatible chat-completions endpoint (the
Configuration page's api_endpoint). CI holds no real key, so integration/mock/mock_llm.py
answers instead. No real model or key is involved.

Oracles the app never consults: the mock's own request log (GET /__mock/requests on the
runner), which records what the upstream actually received (bearer token, model, max_tokens,
X-Title, the whole prompt), and the expected answers computed here from the test's own input.

Run after test_bugfixes_live.py and test_develop_live.py: it stores a key and removes it again.
"""
import json
import os
import urllib.parse
import urllib.request

import pytest

from conftest import APP, _loads

MOCK = os.environ.get("MOCK_LLM_URL", "http://127.0.0.1:8083").rstrip("/")
MOCK_IN_SPLUNK = os.environ.get("MOCK_LLM_URL_IN_SPLUNK", "http://mockllm:8080").rstrip("/")
ENDPOINT = MOCK_IN_SPLUNK + "/v1/chat/completions"
MODEL = "mock-model-1"
SETTINGS = f"/servicesNS/nobody/{APP}/cim-plicity_settings"
CONF = f"/servicesNS/nobody/{APP}/configs/conf-cim-plicity_settings"
REALM = f"__REST_CREDENTIAL__#{APP}#configs/conf-cim-plicity_settings"

# The CIM field each name should map to, restated here from the test's side.
EXPECT_CIM = {"user": "user", "client_ip": "src", "action": "action"}
FIELDS = [{"name": "user", "value": "john"}, {"name": "client_ip", "value": "10.1.2.3"},
          {"name": "action", "value": "login"}]
SAMPLE = "ts=2026-01-01T00:00:00 user=alice action=login status=200"


def mock_requests():
    with urllib.request.urlopen(MOCK + "/__mock/requests", timeout=30) as r:
        return json.loads(r.read())


def mock_reset():
    urllib.request.urlopen(urllib.request.Request(MOCK + "/__mock/requests", method="DELETE"), timeout=30).read()


def set_key(splunk, key):
    status, body = splunk.post_form(f"{SETTINGS}/ai_configuration",
                                    {"api_endpoint": ENDPOINT, "model": MODEL, "api_key": key})
    assert status == 200, body[:400]


def clear_key(splunk):
    name = urllib.parse.quote(f"{REALM}:ai_configuration:", safe="")
    splunk.remove(f"/servicesNS/nobody/{APP}/storage/passwords/{name}")
    splunk.post_form(f"{CONF}/ai_configuration", {"api_key": ""})


@pytest.fixture(scope="module")
def upstream(splunk):
    """Point the app at the mock; leave it unconfigured afterwards."""
    status, body = splunk.get(f"{CONF}/ai_configuration")
    assert status == 200, body[:300]
    original = {k: v for k, v in _loads(body)["entry"][0]["content"].items() if k in ("api_endpoint", "model")}
    set_key(splunk, "mock-ok")
    yield
    clear_key(splunk)
    splunk.post_form(f"{CONF}/ai_configuration", {**original, "max_tokens": ""})


@pytest.fixture(autouse=True)
def _clean_log(upstream):
    mock_reset()


def cim_mapping(splunk, fields=FIELDS, model="authentication"):
    status, body = splunk.post_json("/services/cim_mapping", {"extractedFields": fields, "cimModel": model})
    return status, _loads(body)


def ai_detection(splunk, text=SAMPLE, **extra):
    status, body = splunk.post_json("/services/ai_detection", {"text": text, **extra})
    return status, _loads(body)


def prompt_of(request):
    assert len(request["messages"]) == 1 and request["messages"][0]["role"] == "user", request["messages"]
    return request["messages"][0]["content"]


def test_cim_mapping_sends_what_the_configuration_says_and_returns_the_mapping(splunk):
    set_key(splunk, "mock-ok")
    status, payload = cim_mapping(splunk)
    assert status == 200 and isinstance(payload, list), payload
    assert {m["field"]: m["cimField"] for m in payload} == EXPECT_CIM, payload
    sent = mock_requests()
    assert len(sent) == 1, sent
    req = sent[0]
    assert req["path"] == "/v1/chat/completions"
    assert req["authorization"] == "Bearer mock-ok"
    assert req["model"] == MODEL
    assert req["max_tokens"] == 4000
    assert req["response_format"] == {"type": "json_object"}
    assert req["title"] == "Cim-plicity-CIM-Mapping"
    assert req["content_type"] == "application/json"
    prompt = prompt_of(req)
    for needle in ("authentication", "john", "10.1.2.3", "login", "----- BEGIN EXTRACTED_FIELDS (UNTRUSTED DATA) -----"):
        assert needle in prompt, (needle, prompt[:1500])
    assert prompt.rstrip().endswith("final JSON array.")


def test_ai_detection_sends_the_sample_and_returns_the_models_fields(splunk):
    set_key(splunk, "mock-ok")
    status, payload = ai_detection(splunk, description="from the firewall")
    assert status == 200, payload
    assert payload["source"] == "ai_detection", payload
    assert payload["sourcetype"] == "mock:llm", payload
    assert [f["name"] for f in payload["fields"]] == ["ts", "user", "action", "status"], payload
    assert payload["time_format"] == "%Y-%m-%dT%H:%M:%S"
    sent = mock_requests()
    assert len(sent) == 1, sent
    assert sent[0]["title"] == "Cim-plicity" and sent[0]["authorization"] == "Bearer mock-ok"
    prompt = prompt_of(sent[0])
    assert SAMPLE in prompt and "from the firewall" in prompt, prompt[:1500]


def test_ai_detection_builds_the_combined_regex_for_the_selected_fields(splunk):
    set_key(splunk, "mock-ok")
    status, payload = ai_detection(splunk, selected_fields=["user", "status"])
    assert status == 200, payload
    assert payload["selected_fields"] == ["user", "status"]
    combined = payload["combined_regex"]
    assert "(?<user>" in combined and "(?<status>" in combined, combined
    assert "(?<action>" not in combined and "(?<ts>" not in combined, combined


def test_a_reply_in_a_markdown_fence_is_parsed_by_both_handlers(splunk):
    set_key(splunk, "mock-fence")
    status, payload = cim_mapping(splunk)
    assert status == 200 and {m["field"]: m["cimField"] for m in payload} == EXPECT_CIM, payload
    status, payload = ai_detection(splunk)
    assert status == 200 and payload["source"] == "ai_detection" and payload["sourcetype"] == "mock:llm", payload
    assert [r["scenario"] for r in mock_requests()] == ["mock-fence", "mock-fence"]


@pytest.mark.parametrize("key,message", [
    ("mock-500", "Failed to communicate with AI service."),
    ("mock-401", "Failed to communicate with AI service."),
    ("not-a-known-key", "Failed to communicate with AI service."),
    ("mock-empty", "Failed to parse LLM response"),
    ("mock-garbage", "Failed to parse LLM response"),
])
def test_upstream_failures_reach_the_user_as_distinct_messages_after_one_request(splunk, key, message):
    set_key(splunk, key)
    status, payload = cim_mapping(splunk)
    assert status == 200 and payload == {"error": message}, (status, payload)
    sent = mock_requests()
    assert len(sent) == 1, f"expected exactly one upstream request, saw {len(sent)}"  # no retry storm
    assert sent[0]["authorization"] == "Bearer " + key


@pytest.mark.parametrize("key", ["mock-500", "mock-401", "mock-empty", "mock-garbage"])
def test_ai_detection_falls_back_to_the_local_extractor_when_the_upstream_fails(splunk, key):
    set_key(splunk, key)
    status, payload = ai_detection(splunk)
    assert status == 200, payload
    assert payload["source"] == "local_fallback", payload
    names = [f["name"] for f in payload["fields"]]
    for expected in ("user", "action", "status"):  # key=value pairs of SAMPLE
        assert expected in names, names
    assert len(mock_requests()) == 1


def test_no_key_means_no_upstream_request_and_a_clear_refusal(splunk):
    clear_key(splunk)
    try:
        status, body = splunk.post_json("/services/cim_mapping", {"extractedFields": FIELDS, "cimModel": "authentication"})
        assert status == 500 and "AI service is not configured" in body, (status, body[:300])
        status, payload = ai_detection(splunk)
        assert status == 200 and payload["source"] == "local_fallback", payload
        assert mock_requests() == []
    finally:
        set_key(splunk, "mock-ok")
    # Positive control: with the key back, the same call does reach the mock.
    cim_mapping(splunk)
    assert len(mock_requests()) == 1


def test_an_unknown_cim_model_is_refused_before_any_upstream_request(splunk):
    set_key(splunk, "mock-ok")
    status, payload = cim_mapping(splunk, model="no_such_model")
    assert status == 200 and "Invalid CIM model" in payload["error"], payload
    assert mock_requests() == []


def test_max_tokens_from_the_settings_stanza_is_sent(splunk):
    set_key(splunk, "mock-ok")
    status, body = splunk.post_form(f"{CONF}/ai_configuration", {"max_tokens": "1234"})
    assert status == 200, body[:300]
    try:
        cim_mapping(splunk)
        assert [r["max_tokens"] for r in mock_requests()] == [1234]
    finally:
        splunk.post_form(f"{CONF}/ai_configuration", {"max_tokens": ""})
    mock_reset()
    cim_mapping(splunk)
    assert [r["max_tokens"] for r in mock_requests()] == [4000]


def test_the_prompts_tab_guidance_is_what_the_model_is_asked(splunk):
    set_key(splunk, "mock-ok")
    status, body = splunk.get(f"{CONF}/prompts")
    original = _loads(body)["entry"][0]["content"]["cim_mapping_guidance"]
    marker = "GUIDANCE-MARKER-7f3a"
    custom = (marker + " Map each field. Model: {cim_model}. Available: {available_cim_fields}. "
              "Fields: {extracted_fields}.")
    status, body = splunk.post_form(f"{SETTINGS}/prompts", {"cim_mapping_guidance": custom})
    assert status == 200, body[:300]
    try:
        cim_mapping(splunk)
        sent = mock_requests()
        assert len(sent) == 1
        prompt = prompt_of(sent[0])
        assert prompt.startswith(marker), prompt[:300]
        assert "You are a Splunk CIM expert" not in prompt  # the shipped guidance is replaced
        assert "Do not include any explanatory text outside of the final JSON array." in prompt  # the contract is not
    finally:
        splunk.post_form(f"{SETTINGS}/prompts", {"cim_mapping_guidance": original})
    mock_reset()
    cim_mapping(splunk)
    prompt = prompt_of(mock_requests()[0])
    assert marker not in prompt and "You are a Splunk CIM expert" in prompt
