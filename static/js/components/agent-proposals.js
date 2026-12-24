// Proposals of an agent with their approve, reject and undo buttons (components/agent_proposals.html), on the Agent page
// and on the settings page of the app. Text from an agent is only ever set with textContent, never as HTML.
import { byId, withBusy } from '../lib/dom.js';
import { get, postJSON } from '../lib/http.js';
import { showError, showToast } from './toast-stack.js';

const SVG = 'http://www.w3.org/2000/svg';
const urls = byId('agent-proposals-card').dataset;
const pin = byId('agent-pin');
let shown = '';
let onChange = () => {};

export const operatorPin = () => pin.value;

export function element(tag, className = '', text = '') {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
}

/** Runs a request for a button, reports the outcome and refreshes the page. */
export async function run(button, action, request, done) {
    try {
        const result = await withBusy(button, request());
        if (done) showToast(done);
        return result;
    } catch (error) {
        showError(action, error);
        return null;
    } finally {
        await onChange();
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

/** The robot has other values now: tell the page, which may show them. */
function changed(item) {
    document.dispatchEvent(new CustomEvent('agent:changed', { detail: item }));
}

function proposalCard(item) {
    const card = element('article', 'agent-proposal');
    const title = element('div', 'd-flex flex-wrap align-items-center gap-2 mb-2');
    title.append(element('h3', 'h6 m-0', item.summary), element('span', `chip ${STATUS_STYLE[item.status] ?? ''}`, item.status),
        element('span', 'small text-body-secondary', `${new Date(item.created).toLocaleString()} · ${item.source} · ${item.id}`));
    card.append(title, element('p', 'mb-2', `Reason given: ${item.reason || '–'}`));

    const list = element('ul', 'mb-2');
    for (const { label, before, after } of item.changes) list.append(element('li', '', `${label}: ${shorten(before)} → ${shorten(after)}`));
    card.append(list);
    for (const warning of item.status === 'pending' ? item.warnings : []) card.append(element('p', 'chip chip-warning mb-2', warning));
    if (item.result) card.append(element('p', 'small text-body-secondary mb-2', item.result));

    if (item.status === 'pending') {
        const drawing = item.preview && preview(item.preview);
        if (drawing) card.append(drawing);
        const buttons = element('div', 'd-flex gap-2 mt-2');
        const approve = element('button', 'btn btn-primary', 'Approve and apply');
        const reject = element('button', 'btn btn-outline-danger', 'Reject');
        approve.addEventListener('click', () => run(approve, 'Approving',
            () => postJSON(urls.approveUrl, { id: item.id, pin: pin.value }), 'Applied').then((result) => result && changed(item)));
        reject.addEventListener('click', () => run(reject, 'Rejecting', () => postJSON(urls.rejectUrl, { id: item.id }), 'Rejected'));
        buttons.append(approve, reject);
        card.append(buttons);
    } else if (item.can_undo) {
        const undo = element('button', 'btn btn-outline-primary btn-sm', 'Undo');
        undo.addEventListener('click', () => run(undo, 'Undoing', () => postJSON(urls.undoUrl, { id: item.id, pin: pin.value }), 'Undone')
            .then((result) => result && changed(item)));
        card.append(undo);
    }
    if (item.can_select) {
        const select = element('button', 'btn btn-primary btn-sm', 'Make this the active field');
        select.addEventListener('click', () => run(select, 'Selecting the field',
            () => postJSON(urls.selectUrl, { id: item.id, pin: pin.value }), 'The field is active'));
        card.append(select);
    }
    return card;
}

/** Shows the proposals; only rebuilt on a change, so that a click never lands on a card that is being replaced. */
export function renderProposals(proposals) {
    const text = JSON.stringify(proposals);
    if (text === shown) return;
    shown = text;
    byId('agent-proposals').replaceChildren(...(proposals.length
        ? proposals.map(proposalCard) : [element('p', 'text-body-secondary m-0', 'No proposals yet.')]));
}

export const fetchState = async () => (await get(urls.stateUrl)).json();

export async function checkSafety() {
    const { checks } = await (await get(urls.safetyUrl)).json();
    byId('agent-safety').replaceChildren(...checks.map(({ name, ok, detail }) =>
        element('span', `chip ${ok ? 'chip-success' : 'chip-danger'}`, `${ok ? '✓' : '✗'} ${name}: ${detail}`)));
}

/** Starts the card; `refresh` is called after every action. */
export function startProposals(refresh) {
    onChange = refresh;
    byId('agent-safety-refresh').addEventListener('click', (event) =>
        withBusy(event.currentTarget, checkSafety()).catch((error) => showError('Checking the robot', error)));
}
