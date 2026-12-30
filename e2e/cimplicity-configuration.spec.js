/*
 * Configuration page of CIMplicity on a real Splunk: every tab draws its
 * controls, the Prompts tab's custom control loads, a setting saves and
 * survives a reload, and the API key never comes back to the browser.
 *
 * Saves are read back from splunkd's raw configs/conf-* and storage/passwords
 * endpoints, which neither the page nor the app's settings handler reads.
 * Labels are written out here, not looked up in globalConfig.json, so a
 * remapped field cannot move the lookup with it.
 */
const path = require('path');
const { test, expect } = require('@playwright/test');
const ucc = require('./ucc/ucc-helpers');

const GC = ucc.loadGlobalConfig(path.join(__dirname, '..'));
const APP = GC.meta.name;
const CONF = 'cim-plicity_settings';
const HANDLER = `/servicesNS/nobody/${APP}/cim-plicity_settings`;
const REALM = `__REST_CREDENTIAL__#${APP}#configs/conf-${CONF}`;
const PAGE_TITLE = 'Configuration';
const TABS = {
    'AI Configuration': ['LLM Backend', 'AI Toolkit connection', 'LLM API Endpoint', 'API key', 'Model', 'PII Detectors'],
    Prompts: [],
    Logging: ['Log level'],
};
const PROMPT_BOX = 'textarea[data-test="prompt-editor-textarea"]';
// Long and unique, so no other text can match it by accident.
const SECRET = `sk-e2e-cimplicity-${Date.now().toString(36)}-7f3c9a1e5b2d4086`;

let rest;
let savedLogging;

async function removeKey() {
    // As integration/test_bugfixes_live.py does: drop the stored credential (every
    // chunk solnlib wrote) and the mask.
    const users = new Set(['ai_configuration',
        ...(await ucc.credentialEntries(rest, APP, CONF, 'ai_configuration')).map((c) => c.username)]);
    for (const u of users) {
        await rest.del(`/servicesNS/nobody/${APP}/storage/passwords/${encodeURIComponent(`${REALM}:${u}:`)}`);
    }
    await rest.setConf(APP, CONF, 'ai_configuration', { api_key: '' });
}

test.beforeAll(async () => {
    rest = await ucc.restClient();
    savedLogging = await rest.confStanza(APP, CONF, 'logging');
});

test.afterAll(async () => {
    await rest.setConf(APP, CONF, 'logging', { log_level: (savedLogging && savedLogging.log_level) || 'INFO' });
    await removeKey();
    await rest.dispose();
});

test.beforeEach(async ({ page }) => ucc.login(page));

test('every tab draws its controls with no app errors', async ({ page }) => {
    const errs = ucc.watchAppErrors(page, APP);
    await ucc.gotoUccPage(page, APP, 'configuration', PAGE_TITLE);
    await expect(page.getByRole('tab')).toHaveCount(Object.keys(TABS).length);
    for (const [tab, labels] of Object.entries(TABS)) {
        await ucc.openTab(page, tab);
        for (const label of labels) await expect(ucc.controlGroup(page, label), `${tab}: ${label}`).toBeVisible();
    }
    errs.assertNone();
});

test('the Prompts tab loads its custom control with the shipped prompts', async ({ page }) => {
    const errs = ucc.watchAppErrors(page, APP);
    await ucc.gotoUccPage(page, APP, 'configuration', PAGE_TITLE);
    await ucc.openTab(page, 'Prompts');
    const boxes = page.locator(PROMPT_BOX);
    await expect(boxes).toHaveCount(2, { timeout: 60000 });
    // Each box is bound to its own prompt (else one would edit the other).
    const names = await boxes.evaluateAll((els) => els.map((e) => e.getAttribute('data-prompt')).sort());
    expect(names).toEqual(['ai_detection', 'cim_mapping']);
    await expect(page.locator(`${PROMPT_BOX}[data-prompt="ai_detection"]`)).toHaveValue(/You are a Splunk expert/);
    await expect(page.locator(`${PROMPT_BOX}[data-prompt="cim_mapping"]`)).toHaveValue(/You are a Splunk CIM expert/);
    await expect(page.locator('button[data-test="prompt-editor-restore"]')).toHaveCount(2);
    errs.assertNone();
});

test('Logging tab saves a new level and it survives a reload', async ({ page }) => {
    const stored = (savedLogging && savedLogging.log_level) || 'INFO';
    const target = stored === 'DEBUG' ? 'WARNING' : 'DEBUG';
    await ucc.gotoUccPage(page, APP, 'configuration', PAGE_TITLE);
    await ucc.openTab(page, 'Logging');
    await expect(ucc.controlGroup(page, 'Log level')).toContainText(stored);
    await ucc.selectOption(page, page, 'Log level', target);
    expect(await ucc.saveConfigTab(page)).toBe(200);
    await ucc.expectConf(() => rest.confStanza(APP, CONF, 'logging'),
        (c) => c && c.log_level === target, `[logging] log_level=${target} after Save`);
    await page.reload();
    await ucc.openTab(page, 'Logging');
    await expect(ucc.controlGroup(page, 'Log level')).toContainText(target);
});

test('an API key saved on the page is stored encrypted and never comes back to the browser', async ({ page }) => {
    const before = await rest.confStanza(APP, CONF, 'ai_configuration');
    try {
        await ucc.gotoUccPage(page, APP, 'configuration', PAGE_TITLE);
        await ucc.openTab(page, 'AI Configuration');
        await ucc.fillText(page, 'API key', SECRET);
        expect(await ucc.saveConfigTab(page)).toBe(200);

        // Handler masks it, the conf file does not hold it, storage/passwords does.
        await ucc.expectSecretNotEchoed(page, rest, {
            app: APP, conf: CONF, stanza: 'ai_configuration', handlerPath: `${HANDLER}/ai_configuration`,
            field: 'api_key', secret: SECRET, dom: false,
        });
        // The other fields of the stanza were not disturbed by the save.
        const after = await rest.confStanza(APP, CONF, 'ai_configuration');
        for (const k of ['api_endpoint', 'model', 'backend', 'pii_detectors']) {
            if (before && before[k] !== undefined) expect(after[k], `ai_configuration ${k}`).toBe(before[k]);
        }
        // The settings list (every stanza at once) masks it too.
        const list = await rest.get(HANDLER);
        expect(list.status).toBe(200);
        expect(list.body.includes(SECRET), 'settings list echoes the key').toBe(false);

        // After a reload, and on the main page, the key is nowhere in the DOM.
        await page.reload();
        await ucc.openTab(page, 'AI Configuration');
        await expect(ucc.controlGroup(page, 'API key')).toBeVisible();
        expect(await ucc.domHolds(page, SECRET), 'configuration page holds the key after reload').toBe(false);
        await page.goto(`/en-US/app/${APP}/main`);
        await expect(page.getByRole('heading', { name: 'CIMplicity AI' })).toBeVisible({ timeout: 60000 });
        expect(await ucc.domHolds(page, SECRET), 'main page holds the key').toBe(false);
    } finally {
        await removeKey();
    }
});
