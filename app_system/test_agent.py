"""
Agent access (app_system/agent). These tests write fields and Redis variables: run them against a copy of the ILVO
directory and a throwaway Redis, never against a robot:
    docker run --rm -d --name agent-test-redis -p 6390:6379 redis/redis-stack-server
    cp -r /var/lib/ilvo /tmp/ilvo-test
    ILVO_PATH=/tmp/ilvo-test REDIS_PORT=6390 python manage.py test app_system.test_agent
"""
import json
import os
import shutil
import threading
import time
from unittest import mock

from django.test import SimpleTestCase
from django.urls import reverse

import artof_utils.paths as paths
from artof_utils.redis_instance import redis_server
from artof_utils.schemas.field import Field

from .agent import proposals, safety, store, tools

FIELD = 'zz_agent_test'
COPY = 'zz_agent_copy'
IMPLEMENT = 'zz-agent-implement'
PIN = 'test-pin-1'
FENCE = [[50.980, 3.774], [50.982, 3.774], [50.982, 3.778], [50.980, 3.778], [50.980, 3.774]]
PATH = [[50.9805, 3.775], [50.9815, 3.775], [50.9815, 3.777]]
SAFE = {'pc.simulation.active': 'false', 'pc.simulation.auto': 'false', 'plc.monitor.state.auto': 'false',
        'plc.monitor.state.steer': 'false', 'plc.monitor.state.throttle': 'false',
        **{name: '0' for name in safety.VELOCITIES}, 'pc.navigation.operational_velocity': '1.0', 'pc.navigation.mode': '3'}


def setUpModule():
    port = redis_server.r.connection_pool.connection_kwargs['port']
    if os.path.realpath(paths.base) == os.path.realpath('/var/lib/ilvo') or port == 6379:
        raise RuntimeError('Run these tests with a copy of /var/lib/ilvo and a throwaway Redis, see the top of this file.')


class AgentTest(SimpleTestCase):
    def setUp(self):
        self.clean()
        store._pin_failures.update(count=0, locked_until=0.0)
        redis_server.r.mset({**SAFE, 'pc.field.name': 'example', 'pc.field.updated': 'false'})
        self.beating = True
        self.beat(True)
        self.thread = threading.Thread(target=self.heartbeat, daemon=True)
        self.thread.start()
        self.post('configure', enabled=True, pin=PIN, permissions={'fields': True, 'parameters': True})
        self.token = self.post('token', pin=PIN).json()['token']

    def tearDown(self):
        self.beating = False
        self.thread.join()
        self.clean()

    def clean(self):
        for folder in (store.folder(), os.path.join(paths.fields, FIELD), os.path.join(paths.fields, COPY)):
            shutil.rmtree(folder, ignore_errors=True)
        if os.path.exists(self.implement_file()):
            os.remove(self.implement_file())

    @staticmethod
    def implement_file():
        return os.path.join(paths.implements, f'{IMPLEMENT}.json')

    def beat(self, value):
        redis_server.set_json_value('robot.status', {'heartbeat': value, 'current_state': 'normal'})

    def heartbeat(self):
        value = False
        while self.beating:
            self.beat(value)
            value = not value
            time.sleep(0.15)

    def post(self, action, **body):
        return self.client.post(reverse(f'system:agent_{action}'), json.dumps(body), content_type='application/json')

    def rpc(self, method, params=None, token=None, **headers):
        body = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}}
        return self.client.post(reverse('mcp'), json.dumps(body), content_type='application/json',
                                headers={'Authorization': f'Bearer {token or self.token}', **headers})

    def call(self, name, /, **arguments):
        result = self.rpc('tools/call', {'name': name, 'arguments': arguments}).json()['result']
        text = result['content'][0]['text']
        return (False, text) if result['isError'] else (True, json.loads(text))

    def propose(self, name, /, **arguments):
        ok, result = self.call(name, reason='test', **arguments)
        self.assertTrue(ok, result)
        return result['id']

    def approve(self, identifier, status=200):
        response = self.post('approve', id=identifier, pin=PIN)
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def velocity(self):
        return redis_server.get_value('pc.navigation.operational_velocity')

    def make_field(self):
        Field(FIELD)
        self.approve(self.propose('propose_field_shapes', field=FIELD, traject=PATH, geofence=FENCE))

    # Access
    def test_off_by_default_and_when_unreadable(self):
        shutil.rmtree(store.folder())
        self.assertEqual(self.rpc('tools/list').status_code, 404)
        self.assertEqual(self.post('test', tool='list_fields', arguments={}).status_code, 409)
        os.makedirs(store.folder(), exist_ok=True)
        with open(store.folder('config.json'), 'w') as f:
            f.write('{"enabled": true')
        self.assertEqual(self.rpc('tools/list').status_code, 404)

    def test_token_origin_and_method(self):
        self.assertEqual(self.rpc('tools/list', token='wrong').status_code, 401)
        self.assertEqual(self.rpc('tools/list', Origin='http://evil.example').status_code, 403)
        self.assertEqual(self.client.get(reverse('mcp'), headers={'Authorization': f'Bearer {self.token}'}).status_code, 405)
        old = self.token
        self.post('token', pin=PIN)
        self.assertEqual(self.rpc('tools/list', token=old).status_code, 401)
        with open(store.folder('config.json')) as f:
            text = f.read()
        self.assertNotIn(old, text)
        self.assertNotIn(PIN, text)

    def test_pin_guards_everything_but_switching_off(self):
        identifier = self.propose('propose_navigation_settings', settings={'operational_velocity': 0.5})
        for action, body in (('approve', {'id': identifier}), ('undo', {'id': identifier}), ('token', {}), ('configure', {'enabled': True})):
            self.assertEqual(self.post(action, pin='wrong', **body).status_code, 409, action)
        self.assertEqual(self.velocity(), 1.0)
        self.assertEqual(self.post('configure', enabled=False).status_code, 200)
        self.assertEqual(self.rpc('tools/list').status_code, 404)

    def test_pin_locks_after_failures(self):
        for _ in range(store.MAX_PIN_FAILURES):
            self.post('token', pin='wrong')
        self.assertIn('Too many', self.post('token', pin=PIN).json()['message'])

    def test_permissions(self):
        identifier = self.propose('propose_navigation_settings', settings={'operational_velocity': 0.5})
        self.post('configure', enabled=True, pin=PIN, permissions={})
        names = {tool['name'] for tool in self.rpc('tools/list').json()['result']['tools']}
        self.assertIn('get_field', names)
        self.assertFalse(any(name.startswith('propose_') for name in names))
        self.assertFalse(self.call('propose_navigation_settings', reason='x', settings={'operational_velocity': 0.6})[0])
        self.approve(identifier, 409)
        self.assertEqual(self.velocity(), 1.0)

    # Parameters
    def test_navigation_needs_approval_and_can_be_undone(self):
        identifier = self.propose('propose_navigation_settings', settings={'operational_velocity': 0.5})
        self.assertEqual(self.velocity(), 1.0)
        self.approve(identifier)
        self.assertEqual(self.velocity(), 0.5)
        self.approve(identifier, 409)  # only once
        self.assertEqual(self.post('undo', id=identifier, pin=PIN).status_code, 200)
        self.assertEqual(self.velocity(), 1.0)

    def test_navigation_limits(self):
        for settings in ({'operational_velocity': 99}, {'operational_velocity': 0}, {'operational_velocity': True}, {'operational_velocity': '1'},
                         {'navigation_mode': 42}, {'kp_rough': -1}, {'plc.control.state.auto': 1}, {}):
            self.assertFalse(self.call('propose_navigation_settings', reason='x', settings=settings)[0], settings)
        response = self.client.post(reverse('mcp'), '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"propose_navigation_settings",'
                                    '"arguments":{"reason":"x","settings":{"operational_velocity":NaN}}}}',
                                    content_type='application/json', headers={'Authorization': f'Bearer {self.token}'})
        self.assertTrue(response.json()['result']['isError'])

    def test_gains(self):
        self.assertFalse(self.call('propose_navigation_settings', reason='x', settings={'kp_rough': 0.5})[0])  # no value yet
        redis_server.r.set('pc.lateral_controller.rough.p', '1.0')
        identifier = self.propose('propose_navigation_settings', settings={'kp_rough': 0.5})
        self.approve(identifier)
        self.assertEqual(float(redis_server.r.get('pc.lateral_controller.rough.p')), 0.5)
        self.assertEqual(self.post('undo', id=identifier, pin=PIN).status_code, 200)
        self.assertEqual(float(redis_server.r.get('pc.lateral_controller.rough.p')), 1.0)
        redis_server.r.delete('pc.lateral_controller.rough.p')

    def test_failed_write_is_reported(self):
        identifier = self.propose('propose_navigation_settings', settings={'operational_velocity': 0.5})
        with mock.patch.object(redis_server.r, 'mset', side_effect=ConnectionError('down')):
            self.assertIn('Applying failed', self.approve(identifier, 409)['message'])
        self.assertEqual(self.call('get_proposal', id=identifier)[1]['status'], 'failed')

    def test_stale_values_are_refused(self):
        identifier = self.propose('propose_navigation_settings', settings={'operational_velocity': 0.5})
        redis_server.set_value('pc.navigation.operational_velocity', 0.8)
        self.approve(identifier, 409)
        self.assertEqual(self.velocity(), 0.8)

    def test_proposals_expire(self):
        identifier = self.propose('propose_navigation_settings', settings={'operational_velocity': 0.5})
        items = store.proposals()
        items[0]['created'] = '2020-01-01T00:00:00+00:00'
        store.save_proposals(items)
        self.assertIn('expired', self.approve(identifier, 409)['message'])

    # Safety gate
    def test_unsafe_states_block(self):
        identifier = self.propose('propose_navigation_settings', settings={'operational_velocity': 0.5})
        unsafe = [{'plc.monitor.state.auto': 'true'}, {'plc.monitor.state.steer': '1'}, {'plc.monitor.state.throttle': 'true'},
                  {'pc.simulation.active': 'true', 'pc.simulation.auto': 'true'}, {'plc.monitor.state.auto': None},
                  {'plc.monitor.state.auto': ''}, {'pc.simulation.active': None},
                  *({name: value} for name in safety.VELOCITIES if name in redis_server.variables for value in ('0.3', '-0.3', 'nan', None))]
        for values in unsafe:
            for name, value in values.items():
                redis_server.r.delete(name) if value is None else redis_server.r.set(name, value)
            self.assertIn('not in a safe state', self.approve(identifier, 409)['message'], values)
            self.assertEqual(self.velocity(), 1.0)
            redis_server.r.mset({name: SAFE[name] for name in values})
        self.approve(identifier)

    def test_frozen_heartbeat_and_redis_errors_block(self):
        identifier = self.propose('propose_navigation_settings', settings={'operational_velocity': 0.5})
        self.beating = False
        self.thread.join()
        self.assertIn('heartbeat', self.approve(identifier, 409)['message'])
        with mock.patch.object(redis_server.r, 'get', side_effect=ConnectionError('down')):
            self.assertFalse(any(result['ok'] for result in safety.check()))

    # Fields
    def test_shapes_apply_and_undo(self):
        self.make_field()
        ok, data = self.call('get_field', field=FIELD)
        self.assertEqual(len(data['geofence'][0]), 5)
        for got, wanted in zip(data['traject'][0], PATH):
            self.assertAlmostEqual(got[0], wanted[0], 6)
            self.assertAlmostEqual(got[1], wanted[1], 6)
        before = tools.fingerprint(FIELD)
        identifier = self.propose('propose_field_shapes', field=FIELD, traject=PATH[:2])
        self.assertEqual(tools.fingerprint(FIELD), before)
        self.approve(identifier)
        self.assertNotEqual(tools.fingerprint(FIELD), before)
        self.post('undo', id=identifier, pin=PIN)
        self.assertEqual(tools.fingerprint(FIELD), before)

    def test_shapes_with_tasks_in_one_proposal(self):
        self.make_field()
        hitch = next(item for item in tools.load_settings().hitches if 'continuous' in {kind.value for kind in item.types}).name.value
        ring = [[50.9805, 3.7745], [50.9810, 3.7745], [50.9810, 3.7755], [50.9805, 3.7745]]
        self.approve(self.propose('propose_task', field=FIELD, task='Spray', type='continuous', hitch=hitch, geometry=[ring], values=[80]))
        before = tools.fingerprint(FIELD)
        bigger = [[50.9803, 3.7743], [50.9815, 3.7743], [50.9815, 3.7770], [50.9803, 3.7743]]
        for tasks in ([{'name': 'Nope', 'geometry': [bigger]}], [{'name': 'Spray', 'geometry': [bigger]}] * 2, [{'name': 'Spray'}],
                      [{'name': 'Spray', 'geometry': [bigger, ring]}], ['Spray'], [{'name': 'Spray', 'geometry': 'x'}]):
            self.assertFalse(self.call('propose_field_shapes', reason='x', field=FIELD, tasks=tasks)[0], tasks)
        identifier = self.propose('propose_field_shapes', field=FIELD, traject=PATH[:2], tasks=[{'name': 'Spray', 'geometry': [bigger]}])
        self.approve(identifier)
        data = self.call('get_field', field=FIELD)[1]
        self.assertEqual(len(data['traject'][0]), 2)
        self.assertAlmostEqual(max(lng for _, lng in data['tasks'][0]['geometry'][0]), 3.7770, 6)
        self.assertEqual(data['tasks'][0]['attribute']['values'], [80])
        self.post('undo', id=identifier, pin=PIN)
        self.assertEqual(tools.fingerprint(FIELD), before)

    def test_bad_shapes_are_refused(self):
        self.make_field()
        outside = [[50.9805, 3.775], [50.9905, 3.775]]
        bowtie = [[50.98, 3.774], [50.982, 3.778], [50.98, 3.778], [50.982, 3.774]]
        for arguments in ({'traject': outside}, {'traject': [[3.775, 50.98], [3.776, 50.98]]}, {'traject': [PATH[0]]}, {'geofence': bowtie},
                          {'geofence': [PATH[0], PATH[1], PATH[0]]}, {'traject': [['a', 1], [2, 3]]}, {'traject': [PATH[0]] * 6000}, {}):
            self.assertFalse(self.call('propose_field_shapes', reason='x', field=FIELD, **arguments)[0], str(arguments)[:80])

    def test_unknown_or_unsafe_names_create_nothing(self):
        for name in ('zz_missing', '../zz_missing', '/tmp/zz_missing', ''):
            self.assertFalse(self.call('get_field', field=name)[0])
        self.assertFalse(os.path.exists(os.path.join(paths.fields, 'zz_missing')))
        for name in ('../zz', 'a/b', '', '.hidden', 'example'):
            self.assertFalse(self.call('propose_copy_field', reason='x', field='example', new_name=name)[0], name)

    def test_changed_field_blocks_approval_and_undo(self):
        self.make_field()
        identifier = self.propose('propose_field_shapes', field=FIELD, traject=PATH[:2])
        Field(FIELD).add_new_task()
        self.assertIn('was changed', self.approve(identifier, 409)['message'])
        second = self.propose('propose_field_shapes', field=FIELD, traject=PATH[:2])
        self.approve(second)
        Field(FIELD).add_new_task()
        self.assertEqual(self.post('undo', id=second, pin=PIN).status_code, 409)

    def test_failed_apply_restores_the_field(self):
        self.make_field()
        before = tools.fingerprint(FIELD)
        shorter = [[50.980, 3.774], [50.982, 3.774], [50.982, 3.7775], [50.980, 3.7775]]
        identifier = self.propose('propose_field_shapes', field=FIELD, traject=PATH[:2], geofence=shorter)
        store_shape, calls = tools._store, []

        def fail_second(*args):
            calls.append(1)
            if len(calls) == 2:
                raise tools.ShapefileError('disk full')
            store_shape(*args)

        with mock.patch.object(tools, '_store', fail_second):
            self.approve(identifier, 409)
        self.assertEqual(len(calls), 2)
        self.assertEqual(tools.fingerprint(FIELD), before)
        self.approve(identifier)  # still possible afterwards

    def test_tasks(self):
        self.make_field()
        hitch = next(item for item in tools.load_settings().hitches if {'continuous', 'discrete'} <= {kind.value for kind in item.types})
        name = hitch.name.value
        ring = [[50.9805, 3.7745], [50.9810, 3.7745], [50.9810, 3.7755], [50.9805, 3.7745]]
        self.approve(self.propose('propose_task', field=FIELD, task='Spray', type='continuous', hitch=name, geometry=[ring], values=[80]))
        self.approve(self.propose('propose_task', field=FIELD, task='Sample', type='discrete', hitch=name, geometry=[PATH[0]]))
        tasks = {task['name']: task for task in self.call('get_field', field=FIELD)[1]['tasks']}
        self.assertEqual(tasks['Spray']['attribute']['values'], [80])
        self.assertEqual(tasks['Sample']['attribute']['values'], [1])
        self.assertEqual(len(tasks['Sample']['geometry']), 1)
        self.approve(self.propose('propose_task', field=FIELD, task='Spray', values=[50]))
        self.assertEqual(tools.task_attribute(Field(FIELD).get_task('Spray'))['values'], [50])
        for arguments in ({'type': 'discrete'}, {'values': [1, 2]}, {'values': [-1]}, {'implement': '../settings'}, {'hitch': 'XX'}, {}):
            self.assertFalse(self.call('propose_task', reason='x', field=FIELD, task='Spray', **arguments)[0], arguments)

    def test_new_field_with_new_implement(self):
        hitch = next(item for item in tools.load_settings().hitches if {'continuous', 'hitch'} <= {kind.value for kind in item.types}).name.value
        ring = [[50.9805, 3.7745], [50.9810, 3.7745], [50.9810, 3.7755], [50.9805, 3.7745]]
        tasks = [{'name': 'Lift', 'type': 'hitch', 'hitch': hitch, 'geometry': [ring]},
                 {'name': 'Hoe', 'type': 'continuous', 'hitch': hitch, 'implement': IMPLEMENT, 'geometry': [ring]}]
        section = {'id': 'S', 'width': 3, 'transform': {'T': [0.6, 0, -0.4]}}
        implement = self.propose('propose_implement', name=IMPLEMENT, types=['continuous'], sections=[section])
        field = self.propose('propose_new_field', name=FIELD, traject=PATH, geofence=FENCE, tasks=tasks)
        self.assertFalse(os.path.exists(self.implement_file()))
        self.assertIn('approve its proposal first', self.approve(field, 409)['message'])
        self.assertFalse(os.path.exists(os.path.join(paths.fields, FIELD)))
        self.approve(implement)
        with open(self.implement_file()) as f:
            self.assertEqual(json.load(f)['sections'][0]['width'], 3)

        with mock.patch.object(tools, 'apply_task', side_effect=OSError('disk full')):  # nothing half remains
            failing = self.propose('propose_new_field', name=FIELD, traject=PATH, geofence=FENCE, tasks=tasks)
            self.approve(failing, 409)
        self.assertFalse(os.path.exists(os.path.join(paths.fields, FIELD)))

        self.approve(field)
        data = self.call('get_field', field=FIELD)[1]
        self.assertEqual(len(data['traject'][0]), len(PATH))
        stored = {task['name']: task for task in data['tasks']}
        self.assertEqual(stored['Hoe']['implement'], IMPLEMENT)
        self.assertEqual(stored['Hoe']['attribute']['values'], [100])
        self.assertEqual(stored['Lift']['type'], 'hitch')
        self.assertEqual(self.post('undo', id=field, pin=PIN).status_code, 409)

        # The operator can make the new field the active one, and undo that
        def selectable():
            return {item['id']: item['can_select'] for item in self.client.get(reverse('system:agent_state')).json()['proposals']}

        self.assertEqual([key for key, value in selectable().items() if value], [field])
        self.assertEqual(self.post('select', id=field, pin='wrong').status_code, 409)
        redis_server.r.set('plc.monitor.state.auto', 'true')
        self.assertIn('not in a safe state', self.post('select', id=field, pin=PIN).json()['message'])
        redis_server.r.set('plc.monitor.state.auto', 'false')
        self.assertEqual(redis_server.get_value('pc.field.name'), 'example')
        self.assertFalse(any(item['status'] == 'pending' for item in store.proposals()))
        self.assertEqual(self.post('select', id=field, pin=PIN).status_code, 200)
        self.assertEqual(redis_server.get_value('pc.field.name'), FIELD)
        self.assertFalse(selectable()[field])
        self.assertEqual(self.post('undo', id=store.proposals()[-1]['id'], pin=PIN).status_code, 200)
        self.assertEqual(redis_server.get_value('pc.field.name'), 'example')

        for arguments in ({'name': FIELD}, {'name': '../zz'}, {'traject': [[50.9805, 3.775], [50.9905, 3.775]]}, {'tasks': [{'name': 'x'}]},
                          {'tasks': [tasks[0], tasks[0]]}, {'tasks': [{**tasks[0], 'hitch': 'XX'}]}, {'tasks': [{**tasks[1], 'values': 5}]},
                          {'tasks': [{**tasks[1], 'implement': '../settings'}]}, {'tasks': ['x']}):
            arguments = {'name': COPY, 'traject': PATH, 'geofence': FENCE, **arguments}
            self.assertFalse(self.call('propose_new_field', reason='x', **arguments)[0], str(arguments)[:200])
        for arguments in ({'name': IMPLEMENT}, {'name': '../zz'}, {'sections': []}, {'sections': ['x']}, {'types': ['laser']}, {'types': []},
                          {'sections': [{**section, 'width': 0}]}, {'sections': [{**section, 'width': 99}]},
                          {'sections': [{**section, 'transform': {'T': [1]}}]}):
            arguments = {'name': 'zz-other', 'types': ['continuous'], 'sections': [section], **arguments}
            self.assertFalse(self.call('propose_implement', reason='x', **arguments)[0], arguments)

    def test_copy_and_select(self):
        self.approve(self.propose('propose_copy_field', field='example', new_name=COPY))
        self.assertTrue(os.path.isdir(os.path.join(paths.fields, COPY)))
        self.assertFalse(os.path.exists(os.path.join(paths.fields, COPY, 'as_applied')))
        identifier = self.propose('propose_select_field', field=COPY)
        self.approve(identifier)
        self.assertEqual(redis_server.get_value('pc.field.name'), COPY)
        self.assertTrue(redis_server.get_value('pc.field.updated'))
        self.post('undo', id=identifier, pin=PIN)
        self.assertEqual(redis_server.get_value('pc.field.name'), 'example')

    # Protocol and page
    def test_protocol(self):
        result = self.rpc('initialize', {'protocolVersion': '2025-06-18'}).json()['result']
        self.assertEqual(result['protocolVersion'], '2025-06-18')
        self.assertEqual(self.rpc('nope').json()['error']['code'], -32601)
        for body, code in (('{', -32700), ('[]', -32600)):
            response = self.client.post(reverse('mcp'), body, content_type='application/json', headers={'Authorization': f'Bearer {self.token}'})
            self.assertEqual(response.json()['error']['code'], code)

    def test_order_and_pages(self):
        first, second, third = (self.propose('propose_navigation_settings', settings={'operational_velocity': 0.5}) for _ in range(3))
        self.post('reject', id=first)
        fourth = self.propose('propose_navigation_settings', settings={'operational_velocity': 0.5})
        self.post('reject', id=fourth)
        shown = [item['id'] for item in self.client.get(reverse('system:agent_state')).json()['proposals']]
        self.assertEqual(shown, [second, third, fourth, first])
        self.assertContains(self.client.get(reverse('core:agent')), 'id="agent-proposals-card"')
        for page in ('core:settings', 'system:agent'):
            self.assertNotContains(self.client.get(reverse(page)), 'agent-proposals-card')

    def test_pending_limit_and_page(self):
        for _ in range(proposals.MAX_PENDING):
            self.propose('propose_navigation_settings', settings={'operational_velocity': 0.5})
        self.assertFalse(self.call('propose_navigation_settings', reason='x', settings={'operational_velocity': 0.5})[0])
        self.assertEqual(self.client.get(reverse('system:agent')).status_code, 200)
        self.assertEqual(len(self.client.get(reverse('system:agent_state')).json()['proposals']), proposals.MAX_PENDING)
