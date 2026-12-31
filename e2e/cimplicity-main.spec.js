/*
 * Smoke tests of CIMplicity's main page (the React app in the "main" view) on a
 * real Splunk. They prove the packaged bundle loads and draws, the key controls
 * are there, the page raises no errors of its own and the parts that need no AI
 * call work in a real browser. They do not replace William's own click test.
 *
 * Expected text is written out here from the sample templates and step names,
 * not read from the bundle. What the page fetched is checked against splunkd's
 * REST API, which the test reaches directly and the page reaches through Splunk Web.
 */
const { test, expect } = require('@playwright/test');
const ucc = require('./ucc/ucc-helpers');

const APP = 'cim-plicity';
const STEPS = ['Data Input', 'Field Extraction', 'CIM Mapping', 'PII Detection', 'Configuration'];

/** Responses of 500 or more from anything served for this app. */
function watchServerErrors(page) {
    const bad = [];
    page.on('response', (r) => {
        if (r.status() >= 500 && r.url().includes(APP)) bad.push(`${r.status()} ${r.url()}`);
    });
    return { bad, assertNone: () => expect(bad, `server errors:\n${bad.join('\n')}`).toEqual([]) };
}

const stepButton = (page, label) => page.locator('button').filter({ hasText: new RegExp(`^\\s*(\\d|✓)?\\s*${label}\\s*$`) });

async function openMain(page) {
    await page.goto(`/en-US/app/${APP}/main`);
    await expect(page.getByRole('heading', { name: 'CIMplicity AI' })).toBeVisible({ timeout: 60000 });
}

let rest;
test.beforeAll(async () => { rest = await ucc.restClient(); });
test.afterAll(async () => rest.dispose());
test.beforeEach(async ({ page }) => ucc.login(page));

test('main page draws the stepper and step 1 with no app errors', async ({ page }) => {
    const errs = ucc.watchAppErrors(page, APP);
    const server = watchServerErrors(page);
    await openMain(page);
    await expect(page.getByText('Intelligent Data Onboarding for Splunk')).toBeVisible();

    // Five steps, in order; only the first is open on a fresh page.
    for (const [i, label] of STEPS.entries()) {
        const b = stepButton(page, label);
        await expect(b, `step ${label}`).toHaveCount(1);
        if (i === 0) {
            await expect(b).toBeEnabled();
            await expect(b).toHaveAttribute('aria-current', 'step');
        } else {
            await expect(b).toBeDisabled();
        }
    }

    await expect(page.getByText('Step 1: Provide Sample Data')).toBeVisible();
    for (const tab of ['Paste Data', 'Upload File', 'From Splunk']) {
        await expect(page.getByRole('tab', { name: tab })).toBeVisible();
    }
    // The submit button waits for text.
    const use = page.getByRole('button', { name: 'Use Pasted Text' });
    await expect(use).toBeDisabled();
    await page.getByPlaceholder('Paste a single event or multiple lines of raw log data here.').fill('a=1 b=2');
    await expect(use).toBeEnabled();
    for (const t of ['APACHE', 'JSON', 'CSV']) {
        await expect(page.getByRole('button', { name: new RegExp(`Sample ${t} data`) })).toBeVisible();
    }
    errs.assertNone();
    server.assertNone();
});

test('From Splunk lists the indexes splunkd has', async ({ page }) => {
    const errs = ucc.watchAppErrors(page, APP);
    await openMain(page);
    await page.getByRole('tab', { name: 'From Splunk' }).click();
    await expect(page.getByText('Failed to load indexes')).toHaveCount(0);
    await page.getByPlaceholder('Select Index').click();
    // main exists on every Splunk; it must be offered.
    await expect(page.getByRole('option', { name: 'main', exact: true })).toBeVisible({ timeout: 30000 });
    await page.keyboard.press('Escape');
    // No sourcetype until an index is chosen, no fetch until a sourcetype is.
    await expect(page.getByPlaceholder('Select Sourcetype')).toBeDisabled();
    await expect(page.getByRole('button', { name: 'Fetch Events' })).toBeDisabled();
    errs.assertNone();
});

test('a JSON template moves to Field Extraction, Auto Detect lists its fields and CIM Mapping opens', async ({ page }) => {
    const errs = ucc.watchAppErrors(page, APP);
    const server = watchServerErrors(page);
    await openMain(page);
    await page.getByRole('button', { name: /Sample JSON data/ }).click();

    await expect(stepButton(page, 'Field Extraction')).toHaveAttribute('aria-current', 'step');
    await expect(stepButton(page, 'CIM Mapping')).toBeDisabled();
    const autoTab = page.getByRole('tab', { name: 'Auto Detect' });
    if (await autoTab.isVisible().catch(() => false)) await autoTab.click();
    await page.getByRole('button', { name: 'Auto Detect Fields' }).click();

    // The JSON template is {"timestamp":...,"level":"INFO","message":"User login successful","userId":"12345"}.
    const table = page.locator('table').filter({ hasText: 'Field Name' });
    for (const [name, value] of [['timestamp', '2024-01-01T12:00:00Z'], ['level', 'INFO'],
        ['message', 'User login successful'], ['userId', '12345']]) {
        const row = table.locator('tr').filter({ has: page.getByRole('cell', { name, exact: true }) });
        await expect(row, `field ${name}`).toHaveCount(1);
        await expect(row).toContainText(value);
    }

    // On to CIM Mapping (no AI call): its guidance says whether Splunk_SA_CIM is
    // installed, which must agree with splunkd asked directly.
    await page.getByRole('button', { name: 'Continue to Mapping' }).click();
    await expect(stepButton(page, 'CIM Mapping')).toHaveAttribute('aria-current', 'step');
    const cim = await rest.get('/services/apps/local/Splunk_SA_CIM');
    if (cim.status === 200) await expect(page.getByText(/installed on this search head \(Splunk_SA_CIM/)).toBeVisible();
    else await expect(page.getByText('Splunk_SA_CIM is not installed (or not readable)')).toBeVisible();

    // Earlier steps can be revisited.
    await stepButton(page, 'Data Input').click();
    await expect(page.getByText('Step 1: Provide Sample Data')).toBeVisible();
    errs.assertNone();
    server.assertNone();
});
