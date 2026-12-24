"""The Agent tabs of the app (proposals) and the admin area (access, connecting, log). Everything that gives an agent more access, or changes the robot, needs the operator PIN."""
import json

from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET, require_POST

from . import proposals, safety, store
from .store import AgentError


@require_GET
def page(request):
    return render(request, 'system/agent.html')


@require_GET
def state(request):
    configuration = store.config()
    items = proposals.all_proposals()
    # Waiting proposals first, in the order they were made: a later one may need an earlier one. Then the others, newest first
    waiting = [item for item in items if item['status'] == 'pending']
    items = waiting + [item for item in reversed(items) if item['status'] != 'pending']
    return JsonResponse({
        'enabled': configuration['enabled'], 'has_pin': bool(configuration['pin']), 'has_token': bool(configuration['token_sha256']),
        'permissions': configuration['permissions'],
        'proposals': [{**{key: value for key, value in item.items() if key != 'arguments'}, 'can_undo': proposals.can_undo(item),
                       'can_select': proposals.can_select(item)}
                      for item in items],
        'tools': {name: {'description': tool['description'], 'schema': tool['schema']} for name, tool in proposals.available_tools().items()},
        'audit': store.audit_tail()})


@require_GET
def safety_state(request):
    return JsonResponse({'checks': safety.check()})


def _action(function):
    """POST view: `function(body)` with the JSON body; a refusal is answered as {message} (see static/js/lib/http.js)."""
    @require_POST
    def view(request):
        try:
            body = json.loads(request.body)
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return JsonResponse({'message': 'Invalid JSON.'}, status=400)
        try:
            return JsonResponse(function(body) or {})
        except AgentError as error:
            return JsonResponse({'message': str(error)}, status=409)
    return view


def _configure(body):
    enabled = body.get('enabled') is True
    if not enabled:
        store.save_config(enabled=False)  # switching off never needs a PIN
        store.audit('operator', 'switch off')
        return
    if store.config()['pin']:
        store.require_pin(body.get('pin'))
    else:
        store.set_first_pin(str(body.get('pin') or ''))
    requested = body.get('permissions') or {}
    permissions = {name: requested.get(name) is True for name in store.PERMISSIONS}
    store.save_config(enabled=True, permissions=permissions)
    store.audit('operator', 'switch on', detail=', '.join(name for name in permissions if permissions[name]) or 'read only')


def _token(body):
    store.require_pin(body.get('pin'))
    token = store.new_token()
    store.audit('operator', 'new token')
    return {'token': token}


def _approve(body):
    store.require_pin(body.get('pin'))
    proposals.approve(body.get('id'))


def _select(body):
    store.require_pin(body.get('pin'))
    proposals.select_created(body.get('id'))


def _undo(body):
    store.require_pin(body.get('pin'))
    proposals.undo(body.get('id'))


configure = _action(_configure)
token = _action(_token)
approve = _action(_approve)
undo = _action(_undo)
select = _action(_select)
reject = _action(lambda body: proposals.reject(body.get('id')))
test = _action(lambda body: {'result': proposals.call_tool('test page', body.get('tool'), body.get('arguments'))})
