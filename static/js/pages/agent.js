// Agent page: access, proposals, test console and log (system/agent.html).
// Text from an agent is only ever set with textContent, never as HTML.
import { checkSafety, element, fetchState, operatorPin, renderProposals, run, startProposals } from '../components/agent-proposals.js';
import { showError } from '../components/toast-stack.js';
import { byId } from '../lib/dom.js';
import { postJSON } from '../lib/http.js';

const POLL_MS = 3000;
const urls = byId('agent-page').dataset;
let state = null;

function render() {
    const status = byId('agent-status');
    status.textContent = state.enabled ? 'On' : 'Off';
    status.className = `chip ${state.enabled ? 'chip-success' : ''}`;
    byId('agent-off').hidden = !state.enabled;
    byId('agent-save').textContent = state.enabled ? 'Save' : 'Switch on';
    byId('agent-pin-help').hidden = state.has_pin;
    byId('agent-token').disabled = !state.has_pin;
    byId('agent-run').disabled = !state.enabled;

    renderProposals(state.proposals);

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
        state = await fetchState();
        render();
    } catch (error) {
        console.error(error); // e.g. while the app restarts; the next poll tries again
        byId('agent-status').textContent = 'No connection';
    }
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
byId('agent-off').addEventListener('click', (event) =>
    run(event.currentTarget, 'Switching off', () => postJSON(urls.configureUrl, { enabled: false }), 'Agent access is off'));

byId('agent-access').addEventListener('submit', (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const permissions = { fields: form.elements.fields.checked, parameters: form.elements.parameters.checked };
    run(byId('agent-save'), 'Saving', () => postJSON(urls.configureUrl, { enabled: true, permissions, pin: operatorPin() }), 'Saved');
});

byId('agent-token').addEventListener('click', async (event) => {
    const result = await run(event.currentTarget, 'Creating a token', () => postJSON(urls.tokenUrl, { pin: operatorPin() }));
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

startProposals(refresh);
await refresh();
if (state) {
    byId('agent-allow-fields').checked = state.permissions.fields;
    byId('agent-allow-parameters').checked = state.permissions.parameters;
}
checkSafety().catch((error) => showError('Checking the robot', error));
setInterval(() => { if (!document.hidden) refresh(); }, POLL_MS);
