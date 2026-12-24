"""
When a change may be applied: the robot stands still, outside every automatic mode, and its software is alive.

Every check fails closed: a missing variable, an unreadable value or a Redis error counts as unsafe.
(redis_server.get_value() is not used here, because it turns a missing variable into False or 0.)
"""
import time

from artof_utils.redis_instance import redis_server
from artof_utils.schemas.settings import load_settings

MOVING = 0.01  # m/s or rad/s
HEARTBEAT_SECONDS = 2.5  # the heartbeat in robot.status toggles every 0.5 s

VELOCITIES = [f'plc.{part}.navigation.velocity.{axis}'
              for part in ('control', 'monitor') for axis in ('longitudinal', 'lateral', 'angular')]


def _raw(name):
    value = redis_server.r.get(name)
    if value is None:
        raise ValueError(f'{name} has no value')
    return value.decode()


def _flag(name):
    value = _raw(name).lower()
    if value not in ('true', 'false', '1', '0'):
        raise ValueError(f'{name} is "{value}"')
    return value in ('true', '1')


def _not_automatic():
    names = {mode.name for mode in load_settings().auto_modes if mode.name != 'normal'} | {'auto'}
    names |= {name for name in ('steer', 'throttle') if f'plc.monitor.state.{name}' in redis_server.variables}
    active = [name for name in sorted(names) if _flag(f'plc.monitor.state.{name}')]
    if _flag('pc.simulation.active') and _flag('pc.simulation.auto'):
        active.append('auto (simulation)')
    return (False, 'Active: ' + ', '.join(active)) if active else (True, 'No automatic mode is active')


def _standstill():
    for name in VELOCITIES:
        # `not <=` also refuses NaN
        if name in redis_server.variables and not abs(float(_raw(name))) <= MOVING:
            return False, f'{name} = {_raw(name)}'
    return True, 'All velocities are 0'


def _alive():
    def heartbeat():
        return redis_server.get_json_value('robot.status')['heartbeat']

    first, deadline = heartbeat(), time.monotonic() + HEARTBEAT_SECONDS
    while time.monotonic() < deadline:
        time.sleep(0.1)
        if heartbeat() != first:
            return True, 'The heartbeat is changing'
    return False, 'The heartbeat does not change: the state above may be outdated'


# The heartbeat is watched first, so that the state is read last, right before a change
CHECKS = (('Robot software running', _alive), ('Not in an automatic mode', _not_automatic), ('Standing still', _standstill))


def check():
    """The result of every check, as [{name, ok, detail}]."""
    results = []
    for name, function in CHECKS:
        try:
            ok, detail = function()
        except Exception as error:
            ok, detail = False, f'Unknown: {error}'
        results.append({'name': name, 'ok': ok, 'detail': detail})
    return results


def blocked_by(results):
    return '; '.join(f"{result['name']}: {result['detail']}" for result in results if not result['ok'])
