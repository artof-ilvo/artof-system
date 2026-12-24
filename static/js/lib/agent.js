// Helpers of the Agent tabs in the app and the admin area. Text from an agent is only ever set with textContent, never as HTML.
import { showError, showToast } from '../components/toast-stack.js';
import { withBusy } from './dom.js';

export function element(tag, className = '', text = '') {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
}

/** Runs a request for a button and reports the outcome; `null` when it failed. */
export async function run(button, action, request, done) {
    try {
        const result = await withBusy(button, request());
        if (done) showToast(done);
        return result;
    } catch (error) {
        showError(action, error);
        return null;
    }
}

