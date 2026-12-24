// Settings page of the app: the proposals of an agent, while agent access is on (app/settings.html).
import { checkSafety, fetchState, renderProposals, startProposals } from '../components/agent-proposals.js';
import { showError } from '../components/toast-stack.js';
import { byId } from '../lib/dom.js';

const POLL_MS = 3000;
const card = byId('agent-proposals-card');

async function refresh() {
    try {
        const state = await fetchState();
        const appears = card.hidden && state.enabled;
        card.hidden = !state.enabled;
        renderProposals(state.proposals);
        if (appears) checkSafety().catch((error) => showError('Checking the robot', error));
    } catch (error) {
        console.error(error); // e.g. while the app restarts; the next poll tries again
    }
}

// The sliders on this page show the navigation settings
document.addEventListener('agent:changed', ({ detail }) => {
    if (detail.tool === 'propose_navigation_settings') location.reload();
});

startProposals(refresh);
await refresh();
setInterval(() => { if (!document.hidden) refresh(); }, POLL_MS);
