// Agent page: access, proposals, test console and log (system/agent.html).
// Text from an agent is only ever set with textContent, never as HTML.
import { showError, showToast } from '../components/toast-stack.js';
import { byId, withBusy } from '../lib/dom.js';
import { get, postJSON } from '../lib/http.js';

const POLL_MS = 3000;
const SVG = 'http://www.w3.org/2000/svg';
const urls = byId('agent-page').dataset;
const pin = byId('agent-pin');
let state = null;
let shownProposals = '';

function element(tag, className = '', text = '') {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
}

/** Runs a request for a button, reports the outcome and refreshes the page. */
async function run(button, action, request, done) {
    try {
        const result = await withBusy(button, request());
        if (done) showToast(done);
        return result;
    } catch (error) {
        showError(action, error);
        return null;
    } finally {
        await refresh();
    }
}

// Preview: the old shapes dashed, the new ones solid
function preview({ before, after, points }) {
    const layers = [];
    for (const [shapes, isNew] of [[before, false], [after, true]]) {
        for (const kind of ['geofence', 'traject', 'task']) {
            const shape = shapes[kind];
            if (!shape?.length) continue;
            if (kind === 'task' && points) layers.push({ kind, isNew, dots: shape });
            else for (const part of shape) layers.push({ kind, isNew, line: part });
        }
    }
    const all = layers.flatMap((layer) => layer.line ?? layer.dots);
    if (!all.length) return null;

    const range = (values) => values.reduce(([low, high], value) => [Math.min(low, value), Math.max(high, value)], [Infinity, -Infinity]);
    const [south, north] = range(all.map(([lat]) => lat));
    const [west, east] = range(all.map(([, lng]) => lng));
    const squeeze = Math.cos((south * Math.PI) / 180);
    const scale = Math.min(460 / Math.max((east - west) * squeeze, 1e-9), 260 / Math.max(north - south, 1e-9));
    const project = ([lat, lng]) => [20 + (lng - west) * squeeze * scale, 20 + (north - lat) * scale];

    const svg = document.createElementNS(SVG, 'svg');
    const size = project([south, east]).map((value) => Math.ceil(value + 20));
    svg.setAttribute('viewBox', `0 0 ${size.join(' ')}`);
    svg.setAttribute('role', 'img');
    svg.setAttribute('aria-label', 'Old shapes dashed, new shapes solid');
    svg.classList.add('agent-preview');
    for (const { kind, isNew, line, dots } of layers) {
        const className = `agent-shape agent-${kind}${isNew ? '' : ' agent-old'}`;
        if (line) {
            const path = document.createElementNS(SVG, kind === 'traject' ? 'polyline' : 'polygon');
            path.setAttribute('points', line.map((point) => project(point).join(',')).join(' '));
            path.setAttribute('class', className);
            svg.append(path);
        } else {
            for (const dot of dots) {
                const circle = document.createElementNS(SVG, 'circle');
                const [x, y] = project(dot);
                circle.setAttribute('cx', x);
                circle.setAttribute('cy', y);
                circle.setAttribute('r', 3);
                circle.setAttribute('class', className);
                svg.append(circle);
            }
        }
    }
    return svg;
}

const STATUS_STYLE = { pending: 'chip-warning', applied: 'chip-success', failed: 'chip-danger' };
const shorten = (value) => {
    const text = typeof value === 'string' ? value || '–' : JSON.stringify(value);
    return text.length > 200 ? `${text.slice(0, 200)}…` : text;
};

function proposalCard(item) {
    const card = element('article', 'agent-proposal');
    const title = element('div', 'd-flex flex-wrap align-items-center gap-2 mb-2');
    title.append(element('h3', 'h6 m-0', item.summary), element('span', `chip ${STATUS_STYLE[item.status] ?? ''}`, item.status),
        element('span', 'small text-body-secondary', `${new Date(item.created).toLocaleString()} · ${item.source} · ${item.id}`));
    card.append(title, element('p', 'mb-2', `Reason given: ${item.reason || '–'}`));

    const list = element('ul', 'mb-2');
    for (const { label, before, after } of item.changes) list.append(element('li', '', `${label}: ${shorten(before)} → ${shorten(after)}`));
    card.append(list);
    for (const warning of item.warnings) card.append(element('p', 'chip chip-warning mb-2', warning));
    if (item.result) card.append(element('p', 'small text-body-secondary mb-2', item.result));

    if (item.status === 'pending') {
        const drawing = item.preview && preview(item.preview);
        if (drawing) card.append(drawing);
        const buttons = element('div', 'd-flex gap-2 mt-2');
        const approve = element('button', 'btn btn-primary', 'Approve and apply');
        const reject = element('button', 'btn btn-outline-danger', 'Reject');
        approve.addEventListener('click', () => run(approve, 'Approving',
            () => postJSON(urls.approveUrl, { id: item.id, pin: pin.value }), 'Applied'));
        reject.addEventListener('click', () => run(reject, 'Rejecting', () => postJSON(urls.rejectUrl, { id: item.id }), 'Rejected'));
        buttons.append(approve, reject);
        card.append(buttons);
    } else if (item.can_undo) {
        const undo = element('button', 'btn btn-outline-primary btn-sm', 'Undo');
        undo.addEventListener('click', () => run(undo, 'Undoing', () => postJSON(urls.undoUrl, { id: item.id, pin: pin.value }), 'Undone'));
        card.append(undo);
    }
    return card;
}

function render() {
    const status = byId('agent-status');
    status.textContent = state.enabled ? 'On' : 'Off';
    status.className = `chip ${state.enabled ? 'chip-success' : ''}`;
    byId('agent-off').hidden = !state.enabled;
    byId('agent-save').textContent = state.enabled ? 'Save' : 'Switch on';
    byId('agent-pin-help').hidden = state.has_pin;
    byId('agent-token').disabled = !state.has_pin;
    byId('agent-run').disabled = !state.enabled;

    // Only rebuilt on a change, so that a click never lands on a card that is being replaced
    const proposals = JSON.stringify(state.proposals);
    if (proposals !== shownProposals) {
        shownProposals = proposals;
        byId('agent-proposals').replaceChildren(...(state.proposals.length
            ? state.proposals.map(proposalCard) : [element('p', 'text-body-secondary m-0', 'No proposals yet.')]));
    }

    const select = byId('agent-tool');
    const names = Object.keys(state.tools);
    if (names.join() !== [...select.options].map((option) => option.value).join()) {
        const selected = select.value;
        select.replaceChildren(...names.map((name) => new Option(name, name)));
        if (names.includes(selected)) select.value = selected;
        else showTool();
    }

    byId('agent-log').replaceChildren(...state.audit.map((entry) => {
        const row = element('tr');
        const cells = { Time: new Date(entry.time).toLocaleString(), By: entry.source, Action: entry.action, Result: entry.ok ? 'OK' : 'Refused', Detail: entry.detail ?? '' };
        for (const [label, text] of Object.entries(cells)) {
            const cell = element('td', 'small', text);
            cell.dataset.label = label;
            row.append(cell);
        }
        return row;
    }));
}

async function refresh() {
    try {
        state = await (await get(urls.stateUrl)).json();
        render();
    } catch (error) {
        console.error(error); // e.g. while the app restarts; the next poll tries again
        byId('agent-status').textContent = 'No connection';
    }
}

async function checkSafety() {
    const { checks } = await (await get(urls.safetyUrl)).json();
    byId('agent-safety').replaceChildren(...checks.map(({ name, ok, detail }) =>
        element('span', `chip ${ok ? 'chip-success' : 'chip-danger'}`, `${ok ? '✓' : '✗'} ${name}: ${detail}`)));
}

function showTool() {
    const tool = state.tools[byId('agent-tool').value];
    if (!tool) return;
    byId('agent-tool-help').textContent = tool.description;
    const empty = { string: '', array: [], object: {} };
    byId('agent-arguments').value = JSON.stringify(
        Object.fromEntries(tool.schema.required.map((name) => [name, empty[tool.schema.properties[name].type]])), null, 2);
}

byId('agent-tool').addEventListener('change', showTool);
byId('agent-safety-refresh').addEventListener('click', (event) =>
    withBusy(event.currentTarget, checkSafety()).catch((error) => showError('Checking the robot', error)));
byId('agent-off').addEventListener('click', (event) =>
    run(event.currentTarget, 'Switching off', () => postJSON(urls.configureUrl, { enabled: false }), 'Agent access is off'));

byId('agent-access').addEventListener('submit', (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const permissions = { fields: form.elements.fields.checked, parameters: form.elements.parameters.checked };
    run(byId('agent-save'), 'Saving', () => postJSON(urls.configureUrl, { enabled: true, permissions, pin: pin.value }), 'Saved');
});

byId('agent-token').addEventListener('click', async (event) => {
    const result = await run(event.currentTarget, 'Creating a token', () => postJSON(urls.tokenUrl, { pin: pin.value }));
    if (!result) return;
    const output = byId('agent-connect');
    output.hidden = false;
    output.textContent = `claude mcp add --transport http artof-robot ${location.origin}${urls.mcpPath} --header "Authorization: Bearer ${result.token}"\n\n`
        + `Other MCP clients (Streamable HTTP)\nURL:    ${location.origin}${urls.mcpPath}\nHeader: Authorization: Bearer ${result.token}`;
});

byId('agent-test').addEventListener('submit', async (event) => {
    event.preventDefault();
    const output = byId('agent-result');
    let args;
    try {
        args = JSON.parse(byId('agent-arguments').value);
    } catch (error) {
        showError('Reading the arguments', error);
        return;
    }
    const result = await run(byId('agent-run'), 'The tool', () => postJSON(urls.testUrl, { tool: byId('agent-tool').value, arguments: args }));
    output.hidden = !result;
    if (result) output.textContent = JSON.stringify(result.result, null, 2);
});

await refresh();
if (state) {
    byId('agent-allow-fields').checked = state.permissions.fields;
    byId('agent-allow-parameters').checked = state.permissions.parameters;
}
checkSafety().catch((error) => showError('Checking the robot', error));
setInterval(() => { if (!document.hidden) refresh(); }, POLL_MS);
