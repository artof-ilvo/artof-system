// Agent tab of the app: the proposals of an agent (app/agent.html).
import { checkSafety, fetchState, renderProposals, startProposals } from '../components/agent-proposals.js';
import { showError } from '../components/toast-stack.js';
import { byId } from '../lib/dom.js';

const POLL_MS = 3000;

async function refresh() {
    try {
        const state = await fetchState();
        byId('agent-off').hidden = state.enabled;
        renderProposals(state.proposals);
    } catch (error) {
        console.error(error); // e.g. while the app restarts; the next poll tries again
    }
}

startProposals(refresh);
checkSafety().catch((error) => showError('Checking the robot', error));
await refresh();
setInterval(refresh, POLL_MS);
