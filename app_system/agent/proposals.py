"""Calling tools, and the life of a proposal: pending -> applied (-> undone) / rejected / expired / failed."""
import logging
import os
import secrets
import shutil
from datetime import datetime, timedelta, timezone

import artof_utils.paths as paths
from artof_utils.redis_instance import redis_server
from artof_utils.robot import robot_manager

from app_core.utils.shapefiles import ShapefileError
from . import safety, store, tools
from .store import AgentError

logger = logging.getLogger(__name__)

EXPIRES_AFTER = timedelta(minutes=30)
MAX_PENDING = 10
MAX_STORED = 50
NOT_UNDOABLE = ('propose_copy_field', 'propose_new_field', 'propose_implement')  # these only add something new


def _expire(items):
    limit = datetime.now(timezone.utc) - EXPIRES_AFTER
    for item in items:
        if item['status'] == 'pending' and datetime.fromisoformat(item['created']) < limit:
            item.update(status='expired', result='Not approved in time')
    return items


def all_proposals():
    with store.lock:
        return _expire(store.proposals())


def _find(items, identifier):
    item = next((item for item in items if item['id'] == identifier), None)
    if item is None:
        raise AgentError(f'Proposal "{identifier}" does not exist.')
    return item


def _agent_view(item):
    return {key: item.get(key) for key in ('id', 'status', 'result', 'created', 'summary', 'changes', 'warnings')}


def get_proposal(id):
    return _agent_view(_find(all_proposals(), id))


tools.TOOLS['get_proposal'] = tools._tool('Status of a proposal: pending, applied, rejected, expired, failed or undone.',
                                          get_proposal, {'id': tools._TEXT}, ['id'])


def available_tools():
    allowed = store.config()['permissions']
    return {name: tool for name, tool in tools.TOOLS.items() if tool['permission'] is None or allowed[tool['permission']]}


def call_tool(source, name, arguments):
    """Runs a tool for `source` ('agent' or 'test page'); raises AgentError when it is refused."""
    try:
        result = _call_tool(source, name, arguments)
    except (AgentError, ShapefileError, AssertionError) as error:
        store.audit(source, str(name)[:64], ok=False, detail=str(error)[:300])
        raise AgentError(str(error))
    store.audit(source, name, detail=result.get('id', '') if isinstance(result, dict) and name.startswith('propose_') else '')
    return result


def _call_tool(source, name, arguments):
    if not store.config()['enabled']:
        raise AgentError('Agent access is switched off.')
    if name not in tools.TOOLS:
        raise AgentError(f'Unknown tool "{name}".')
    tool = available_tools().get(name)
    if tool is None:
        raise AgentError(f'The operator does not allow changes to {tools.TOOLS[name]["permission"]}.')
    tools.check_arguments(tool['schema'], arguments)
    if tool['permission'] is None:
        return tool['function'](**arguments)

    with store.lock:
        items = all_proposals()
        if sum(item['status'] == 'pending' for item in items) >= MAX_PENDING:
            raise AgentError('Too many proposals are waiting for the operator.')
        arguments = dict(arguments)
        reason = arguments.pop('reason')
        plan = tool['function'](**arguments)
        item = {'id': secrets.token_hex(4), 'created': store.now(), 'status': 'pending', 'result': '', 'source': source, 'tool': name,
                'reason': reason, 'arguments': arguments, 'warnings': [], **plan}
        watched = plan.get('field') or plan.get('source_field')
        if watched:
            item['fingerprint'] = tools.fingerprint(watched)
        items.append(item)
        for old in items[:-MAX_STORED]:
            shutil.rmtree(_backup_folder(old), ignore_errors=True)
        store.save_proposals(items[-MAX_STORED:])
    return {**_agent_view(item), 'message': 'Waiting for the operator to approve this on the Agent page of the robot.'}


# Backups of a field's shapes and tasks (not its recordings)
def _backup_folder(item):
    return store.folder('backups', item['id'])


def _backup(item):
    source, target = os.path.join(paths.fields, item['field']), _backup_folder(item)
    shutil.rmtree(target, ignore_errors=True)  # left by an earlier attempt
    os.makedirs(target)
    for part in tools.SHAPE_PARTS:
        location = os.path.join(source, part)
        if os.path.isdir(location):
            shutil.copytree(location, os.path.join(target, part))
        elif os.path.exists(location):
            shutil.copy2(location, target)


def _restore(item):
    source, target = _backup_folder(item), os.path.join(paths.fields, item['field'])
    if not os.path.isdir(source):
        raise AgentError('The backup of this change no longer exists.')
    for part in tools.SHAPE_PARTS:
        saved, location = os.path.join(source, part), os.path.join(target, part)
        if os.path.isdir(location):
            shutil.rmtree(location)
        elif os.path.exists(location):
            os.remove(location)
        if os.path.isdir(saved):
            shutil.copytree(saved, location)
        elif os.path.exists(saved):
            shutil.copy2(saved, location)


def _require_safe():
    problems = safety.blocked_by(safety.check())
    if problems:
        raise AgentError(f'Not applied, the robot is not in a safe state. {problems}')


def _reload_field(item):
    """Lets the robot and this app read the field again when it is the active one."""
    if item.get('field') == redis_server.get_value('pc.field.name') or item['tool'] == 'propose_select_field':
        robot_manager.load_field()
        robot_manager.update_field()


def _copy_field(item):
    arguments = item['arguments']
    source = os.path.join(paths.fields, arguments['field'])
    target = os.path.join(paths.fields, arguments['new_name'])
    shutil.copytree(source, target, ignore=lambda folder, names: ['as_applied'] if folder == source else [])
    tools.existing_field(arguments['new_name'])  # writes the new name into info.json


def _apply(item):
    if item['tool'] == 'propose_navigation_settings':
        tools.apply_navigation(item)
    elif item['tool'] == 'propose_select_field':
        tools.apply_select(item)
        _reload_field(item)
    elif item['tool'] == 'propose_copy_field':
        _copy_field(item)
    elif item['tool'] == 'propose_new_field':
        tools.apply_new_field(item)
    elif item['tool'] == 'propose_implement':
        tools.apply_implement(item)
    else:
        _backup(item)
        try:
            (tools.apply_shapes if item['tool'] == 'propose_field_shapes' else tools.apply_task)(item)
            item['fingerprint_after'] = tools.fingerprint(item['field'])
            _reload_field(item)
        except Exception:
            _restore(item)
            raise


def approve(identifier):
    with store.lock:
        items = all_proposals()
        item = _find(items, identifier)
        if item['status'] != 'pending':
            raise AgentError(f'This proposal is already {item["status"]}.')
        configuration = store.config()
        tool = tools.TOOLS[item['tool']]
        if not configuration['enabled'] or not configuration['permissions'][tool['permission']]:
            raise AgentError('Agent access or this permission is switched off.')
        try:
            # What the operator saw must still be what happens: same starting point, still valid
            watched = item.get('field') or item.get('source_field')
            if watched and (watched not in tools.get_field_names() or tools.fingerprint(watched) != item['fingerprint']):
                raise AgentError(f'Field "{watched}" was changed after this proposal was made.')
            plan = tool['function'](**item['arguments'])
            if plan['changes'] != item['changes']:
                raise AgentError('The current values were changed after this proposal was made.')
            _require_safe()
            _apply(item)
        except (AgentError, ShapefileError, AssertionError) as error:
            # Refused before or during applying; it stays pending so that the operator can retry or reject it
            store.audit('operator', 'approve', ok=False, detail=f'{identifier}: {error}'[:300])
            raise AgentError(str(error))
        except Exception as error:
            item.update(status='failed', result=f'Failed: {error}')
            store.save_proposals(items)
            store.audit('operator', 'approve', ok=False, detail=f'{identifier}: {error}'[:300])
            logger.exception('Applying proposal %s failed', identifier)
            raise AgentError(f'Applying failed, check the current values on the robot. {error}')
        item.update(status='applied', result=f'Applied {store.now()}')
        store.save_proposals(items)
        store.audit('operator', 'approve', detail=f'{identifier}: {item["summary"]}')


def reject(identifier):
    with store.lock:
        items = all_proposals()
        item = _find(items, identifier)
        if item['status'] != 'pending':
            raise AgentError(f'This proposal is already {item["status"]}.')
        item.update(status='rejected', result='Rejected by the operator')
        store.save_proposals(items)
        store.audit('operator', 'reject', detail=identifier)


def can_undo(item):
    return item['status'] == 'applied' and item['tool'] not in NOT_UNDOABLE


def _created_field(item):
    return item['arguments']['name' if item['tool'] == 'propose_new_field' else 'new_name']


def can_select(item):
    """Whether the operator can make the field that this proposal created the active one."""
    return (item['status'] == 'applied' and item['tool'] in ('propose_new_field', 'propose_copy_field')
            and _created_field(item) in tools.get_field_names() and _created_field(item) != redis_server.get_value('pc.field.name'))


def select_created(identifier):
    """Selects the field that an applied proposal created, as a proposal of the operator that is approved at once (so it can be undone)."""
    with store.lock:
        item = _find(all_proposals(), identifier)
        if not can_select(item):
            raise AgentError('This field cannot be selected, or it is active already.')
        chosen = call_tool('operator', 'propose_select_field', {'field': _created_field(item), 'reason': f'Selected after "{item["summary"]}"'})
        try:
            approve(chosen['id'])
        except AgentError:
            reject(chosen['id'])
            raise


def undo(identifier):
    with store.lock:
        items = all_proposals()
        item = _find(items, identifier)
        if not can_undo(item):
            raise AgentError('This proposal cannot be undone.')
        try:
            if item['tool'] == 'propose_navigation_settings':
                unchanged = tools.navigation_is(item, 'after')
            elif item['tool'] == 'propose_select_field':
                unchanged = redis_server.get_value('pc.field.name') == item['changes'][0]['after']
            else:
                unchanged = item['field'] in tools.get_field_names() and tools.fingerprint(item['field']) == item['fingerprint_after']
            if not unchanged:
                raise AgentError('This was changed again afterwards, so undoing it would lose newer changes.')
            _require_safe()
            if item['tool'] == 'propose_navigation_settings':
                tools.undo_navigation(item)
            elif item['tool'] == 'propose_select_field':
                tools.Fields().select_field(item['changes'][0]['before'])
            else:
                _restore(item)
            _reload_field(item)
        except (AgentError, AssertionError) as error:
            store.audit('operator', 'undo', ok=False, detail=f'{identifier}: {error}'[:300])
            raise AgentError(str(error))
        item.update(status='undone', result=f'Undone {store.now()}')
        store.save_proposals(items)
        store.audit('operator', 'undo', detail=identifier)
