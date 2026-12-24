"""
The tools an agent can call. Read tools answer directly; propose tools only validate a change and describe it.
Applying happens in proposals.py, after approval.

On purpose there is no tool for driving, starting automatic modes, moving hitches, simulation, restarts, deleting,
settings.json / config.json, or writing Redis variables.
"""
import hashlib
import math
import os
import re
import shutil
from copy import deepcopy

import geopandas as gpd
from pydantic import ValidationError
from shapely.geometry import LineString, Point, Polygon

import artof_utils.paths as paths
from artof_utils.implement import implement_manager
from artof_utils.redis_instance import redis_server
from artof_utils.robot import robot_manager
from artof_utils.schemas.field import Field, Fields, get_field_names
from artof_utils.schemas.implement import Implement, Section
from artof_utils.schemas.settings import HitchType, load_settings
from artof_utils.schemas.task import TaskInfo

from app_core.utils.shapefiles import (ShapefileError, attribute_table, set_task_attribute, sync_geom_type,
                                       task_attribute, task_geom_type, utm_crs, with_attributes)
from .store import AgentError

MAX_POINTS = 5000
MAX_TASKS = 20
MAX_SECTIONS = 50
MAX_WIDTH = 12  # m
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9 _-]{0,63}')
SHAPE_PARTS = ('geofence', 'traject', 'tasks', 'info.json')

# name: (Redis variable, minimum, maximum); the ranges of the sliders on the settings page. None: from settings.json.
# The gains are the variables that artof-core reads (Fsm.cpp). The settings page writes pc.pid_steady_state.*, pc.pid_rough.*
# and pc.purepursuit.pid.* instead, which artof-core does not use.
NAVIGATION = {
    'navigation_mode': ('pc.navigation.mode', None, None),
    'non_operational_velocity': ('pc.navigation.non_operational_velocity', None, None),
    'operational_velocity': ('pc.navigation.operational_velocity', None, None),
    'weight_factor': ('pc.purepursuit.weight_factor', 0, 1),
    'carrot_distance': ('pc.purepursuit.carrot_distance', 1, 6),
    **{f'k{term}_{name}': (f'pc.lateral_controller.{name}.{term}', 0, 2 if term == 'p' else 0.5)
       for name in ('steady_state', 'rough') for term in 'pid'},
}


# Fields
def existing_field(name):
    # Field(name) creates the folder of an unknown name, so check the name first
    if name not in get_field_names():
        raise AgentError(f'Field "{name}" does not exist.')
    return Field(name)


def new_field_name(name):
    if not NAME.fullmatch(name):
        raise AgentError('Use letters, digits, spaces, "-" and "_" for a field name (at most 64).')
    if name in get_field_names():
        raise AgentError(f'Field "{name}" already exists.')
    return name


def fingerprint(field_name):
    """Hash of the field's shapes and tasks, to notice that somebody else changed them."""
    digest = hashlib.sha256()
    root = os.path.join(paths.fields, field_name)
    for part in SHAPE_PARTS:
        location = os.path.join(root, part)
        files = [location] if os.path.isfile(location) else \
            [os.path.join(base, file) for base, _, names in os.walk(location) for file in names]
        for file in sorted(files):
            digest.update(os.path.relpath(file, root).encode())
            with open(file, 'rb') as f:
                digest.update(f.read())
    return digest.hexdigest()


def latlng_of(shapefile):
    """The shape as [[lat, lng], ...] per part; a point shape is one list of points."""
    if shapefile.empty:
        return []

    def rounded(value):
        return [rounded(item) for item in value] if isinstance(value, (list, tuple)) else round(float(value), 8)

    return rounded([list(item) for item in shapefile.context['latlng']])


def _points(coordinates, minimum):
    """Validated [[lat, lng], ...] as (lng, lat) tuples."""
    if not isinstance(coordinates, list) or not minimum <= len(coordinates) <= MAX_POINTS:
        raise AgentError(f'Expected {minimum} to {MAX_POINTS} [lat, lng] points.')
    central_meridian = load_settings().gps.utm_zone * 6 - 183
    points = []
    for item in coordinates:
        if not isinstance(item, list) or len(item) != 2 or not all(_is_number(value) for value in item):
            raise AgentError('Every point must be [lat, lng] in decimal degrees.')
        lat, lng = item
        if not 0 < lat < 84 or abs(lng - central_meridian) > 4:
            raise AgentError(f'Point {item} is outside the robot\'s UTM zone. The order is [lat, lng].')
        points.append((lng, lat))
    return points


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _frame(shapes):
    return gpd.GeoDataFrame(geometry=shapes, crs='EPSG:4326').to_crs(utm_crs())


def _polygons(rings):
    shapes = []
    for ring in rings:
        points = _points(ring, 3)
        polygon = Polygon(points) if len(set(points)) >= 3 else None
        if polygon is None or not polygon.is_valid or polygon.area == 0:
            raise AgentError('A polygon crosses itself or has no area.')
        shapes.append(polygon)
    return _frame(shapes)


def _store(shapefile, frame):
    """Saves in the shapefile's own coordinate system, with the attributes it had."""
    frame = frame.to_crs(shapefile.gdf.crs)
    if not shapefile.empty:
        frame = with_attributes(frame, attribute_table(shapefile.gdf))
    shapefile.update(frame)
    sync_geom_type(shapefile)


# Read tools
def get_robot_status():
    return {'name': load_settings().name, 'status': robot_manager.status(), 'active_field': redis_server.get_value('pc.field.name')}


def list_fields():
    return {'active_field': redis_server.get_value('pc.field.name'), 'fields': sorted(get_field_names())}


def get_field(field):
    data = existing_field(field)
    return {'name': field, 'coordinates': '[lat, lng] in WGS84', 'traject': latlng_of(data.shp_traject),
            'geofence': latlng_of(data.shp_geofence),
            'tasks': [{**task.task_info.model_dump(mode='json'), 'geometry': latlng_of(task.shp_task),
                       'attribute': task_attribute(task)} for task in sorted(data.tasks)]}


def list_implements():
    return {'implements': [implement.context for implement in implement_manager.implements],
            'hitches': [{'name': hitch.name.value, 'types': [kind.value for kind in hitch.types]} for hitch in load_settings().hitches]}


def _navigation_values():
    """The current numbers; None when the robot has no (valid) value for a setting."""
    values = {}
    for name, raw in zip(NAVIGATION, redis_server.r.mget([spec[0] for spec in NAVIGATION.values()])):
        try:
            number = float(raw)
            values[name] = (int(number) if name == 'navigation_mode' else number) if math.isfinite(number) else None
        except (TypeError, ValueError):
            values[name] = None
    return values


def _navigation_limits():
    velocity = load_settings().auto_velocity
    return {name: (velocity.min, velocity.max) if name.endswith('_velocity') else (low, high)
            for name, (_, low, high) in NAVIGATION.items() if name != 'navigation_mode'}


def get_navigation_settings():
    return {'values': _navigation_values(), 'limits': _navigation_limits(),
            'lateral_controller_enabled': redis_server.get_value('pc.lateral_controller.enable'),
            'navigation_modes': [mode.model_dump() for mode in load_settings().nav_modes]}


# Propose tools: each has plan(**arguments) -> {summary, changes, ...} and apply(proposal)
def _change(label, before, after):
    return {'label': label, 'before': before, 'after': after}


def plan_navigation(settings):
    if not settings:
        raise AgentError('Give at least one setting.')
    current, limits = _navigation_values(), _navigation_limits()
    changes = []
    for name, value in settings.items():
        if name not in NAVIGATION:
            raise AgentError(f'Unknown setting "{name}".')
        if not _is_number(value):
            raise AgentError(f'{name} must be a number.')
        if current[name] is None:
            raise AgentError(f'{name} has no value on this robot, so it cannot be changed here.')
        if name == 'navigation_mode':
            modes = [mode.id for mode in load_settings().nav_modes]
            if value not in modes:
                raise AgentError(f'navigation_mode must be one of {modes}.')
            value = int(value)
        else:
            low, high = limits[name]
            if not low <= value <= high:
                raise AgentError(f'{name} must be between {low} and {high}.')
            value = float(value)
        if value != current[name]:
            changes.append(_change(name, current[name], value))
    if not changes:
        raise AgentError('These settings already have the requested values.')
    return {'summary': 'Change navigation settings', 'changes': changes}


def apply_navigation(proposal):
    redis_server.set_n_values({NAVIGATION[change['label']][0]: change['after'] for change in proposal['changes']})


def navigation_is(proposal, side):
    """Whether every changed setting still has its `side` ('before' or 'after') value."""
    current = _navigation_values()
    return all(current[change['label']] == change[side] for change in proposal['changes'])


def undo_navigation(proposal):
    redis_server.set_n_values({NAVIGATION[change['label']][0]: change['before'] for change in proposal['changes']})


def _one_part(shapefile, name):
    if not shapefile.empty and len(shapefile.gdf) > 1:
        raise AgentError(f'The {name} has several parts; edit it in the web app.')


def _shape_frames(field, traject, geofence):
    return (_frame([LineString(_points(traject, 2))]) if traject is not None else None,
            _polygons([geofence]) if geofence is not None else None)


def _check_path(path, fence):
    """Refuses a traject that does not fit in the geofence; returns the warnings."""
    area, line = fence.geometry.union_all(), path.geometry.union_all()
    if line.length < 1:
        raise AgentError('The traject is shorter than 1 m.')
    if not area.buffer(0.01).covers(line):
        raise AgentError('The traject would leave the geofence. Propose both together if both must change.')
    if line.distance(area.boundary) < load_settings().robot.width / 2:
        return ['The traject comes closer to the geofence than half the width of the robot.']
    return []


def plan_shapes(field, traject=None, geofence=None, tasks=()):
    if traject is None and geofence is None and not tasks:
        raise AgentError('Give a traject, a geofence, task geometry or a combination.')
    data = existing_field(field)
    new_traject, new_geofence = _shape_frames(field, traject, geofence)
    if new_traject is not None:
        _one_part(data.shp_traject, 'traject')
    if new_geofence is not None:
        _one_part(data.shp_geofence, 'geofence')

    # The combination that results must be consistent
    fence = new_geofence if new_geofence is not None else None if data.shp_geofence.empty else data.shp_geofence.gdf.to_crs(utm_crs())
    path = new_traject if new_traject is not None else None if data.shp_traject.empty else data.shp_traject.gdf.to_crs(utm_crs())
    if fence is None:
        raise AgentError('The field has no geofence yet: propose the geofence together with the traject.')
    warnings = _check_path(path, fence) if path is not None else []

    changes = []
    if new_traject is not None:
        before = 0 if data.shp_traject.empty else round(data.shp_traject.gdf.to_crs(utm_crs()).length.sum(), 1)
        changes.append(_change('Traject length (m)', before, round(new_traject.length.sum(), 1)))
    if new_geofence is not None:
        before = 0 if data.shp_geofence.empty else round(data.shp_geofence.gdf.to_crs(utm_crs()).area.sum(), 1)
        changes.append(_change('Geofence area (m²)', before, round(new_geofence.area.sum(), 1)))
    old = {'traject': latlng_of(data.shp_traject), 'geofence': latlng_of(data.shp_geofence)}
    new = {'traject': [traject] if traject is not None else old['traject'],
           'geofence': [geofence] if geofence is not None else old['geofence']}

    # Tasks in the same proposal: approving one proposal makes the others for this field out of date
    names, area = set(), fence.geometry.union_all().buffer(0.01)
    for task in tasks:
        if not isinstance(task, dict) or set(task) != {'name', 'geometry'} or not isinstance(task['name'], str):
            raise AgentError('Every task needs a name and geometry, nothing else.')
        current = data.get_task(task['name'])
        if current is None or task['name'] in names:
            raise AgentError(f'Task "{task["name"]}" does not exist or is given twice.')
        names.add(task['name'])
        kind = current.task_info.type
        frame, before = _task_frame(kind, task['geometry']), latlng_of(current.shp_task)
        if len(before) not in (0, len(frame)):
            raise AgentError(f'Task "{task["name"]}" has {len(before)} feature(s): use propose_task to change that number.')
        text = '{} feature(s)'
        if task_geom_type(kind) == 'Polygon':
            text += ', {} m²'
            size = [0 if current.shp_task.empty else round(current.shp_task.gdf.to_crs(utm_crs()).area.sum(), 1), round(frame.area.sum(), 1)]
            old.setdefault('task', []).extend(before)
            new.setdefault('task', []).extend(task['geometry'])
        else:
            size = ['', '']
        changes.append(_change(f'Task {task["name"]}', text.format(len(before), size[0]), text.format(len(frame), size[1])))
        if not area.covers(frame.geometry.union_all()):
            warnings.append(f'Part of task "{task["name"]}" lies outside the geofence.')
    return {'summary': f'Change the shapes of field "{field}"', 'field': field, 'changes': changes, 'warnings': warnings,
            'preview': {'before': old, 'after': new}}


def apply_shapes(proposal):
    arguments = proposal['arguments']
    data = existing_field(arguments['field'])
    traject, geofence = _shape_frames(arguments['field'], arguments.get('traject'), arguments.get('geofence'))
    if geofence is not None:
        _store(data.shp_geofence, geofence)
    if traject is not None:
        _store(data.shp_traject, traject)
    for change in arguments.get('tasks') or ():
        task = data.get_task(change['name'])
        _store(task.shp_task, _task_frame(task.task_info.type, change['geometry']))
        task.shp_task.empty = False


def _task_frame(kind, geometry):
    if task_geom_type(kind) == 'Point':
        return _frame([Point(point) for point in _points(geometry, 1)])
    if not isinstance(geometry, list) or not 1 <= len(geometry) <= MAX_POINTS:
        raise AgentError('The geometry of this task type is a list of polygons, each a list of [lat, lng] points.')
    if sum(len(ring) for ring in geometry if isinstance(ring, list)) > MAX_POINTS:
        raise AgentError(f'The geometry has more than {MAX_POINTS} points.')
    return _polygons(geometry)


def _validation_message(error):
    return '; '.join(f"{'.'.join(map(str, item['loc']))}: {item['msg']}" for item in error.errors())


def _task_info(name, values):
    try:
        return TaskInfo(name=name, **values)
    except ValidationError as error:
        raise AgentError(_validation_message(error))


def _implement_names():
    return {item.name for item in implement_manager.implements}


def _check_hitch(info):
    hitches = {item.name.value: item.types for item in load_settings().hitches}
    if info.hitch.value not in hitches:
        raise AgentError(f'This robot has no hitch {info.hitch.value}; it has {", ".join(hitches)}.')
    if info.type not in hitches[info.hitch.value]:
        raise AgentError(f'Hitch {info.hitch.value} does not support type {info.type.value}.')


def _check_values(info, values, count):
    if info.type == HitchType.HITCH:
        raise AgentError('A hitch task has no rate or routine.')
    if not isinstance(values, list) or len(values) != count:
        raise AgentError(f'Give {count} values, one per feature.')
    whole = task_geom_type(info.type) == 'Point'
    if not all(_is_number(value) and value >= 0 and (not whole or value == int(value)) for value in values):
        raise AgentError('A rate is a number and a routine a whole number, both 0 or more.')


def plan_task(field, task, type=None, hitch=None, implement=None, geometry=None, values=None):
    if not NAME.fullmatch(task):
        raise AgentError('Use letters, digits, spaces, "-" and "_" for a task name.')
    data = existing_field(field)
    current = data.get_task(task)
    if current is None and (type is None or hitch is None or geometry is None):
        raise AgentError(f'Task "{task}" does not exist: a new task needs a type, hitch and geometry.')
    old = current.task_info.model_dump(mode='json') if current else {'type': '', 'hitch': '', 'implement': ''}
    new = {key: old[key] if value is None else value for key, value in (('type', type), ('hitch', hitch), ('implement', implement))}
    info = _task_info(task, new)

    changed = {key for key in new if new[key] != old[key]}
    if changed & {'type', 'hitch'}:
        _check_hitch(info)
    if 'implement' in changed and new['implement'] and new['implement'] not in _implement_names():
        raise AgentError(f'Implement "{new["implement"]}" does not exist.')
    if current and geometry is None and task_geom_type(info.type) != task_geom_type(old['type']):
        raise AgentError('This type needs another kind of geometry: give the new geometry too.')

    changes = [_change(f'{task}: {key}', old[key], new[key]) for key in new if key in changed]
    warnings = []
    before = latlng_of(current.shp_task) if current else []
    if geometry is not None:
        frame = _task_frame(info.type, geometry)
        changes.append(_change(f'{task}: features', len(before), len(frame)))
        if not data.shp_geofence.empty and \
                not data.shp_geofence.gdf.to_crs(utm_crs()).geometry.union_all().buffer(0.01).covers(frame.geometry.union_all()):
            warnings.append('Part of the task lies outside the geofence.')
        if current and not current.shp_task.empty and len(before) != len(frame) and values is None:
            warnings.append('The number of features changes: all of them get the attributes (rate, routine) of the first one.')
    if values is not None:
        _check_values(info, values, len(geometry) if geometry is not None else len(before))
        whole = task_geom_type(info.type) == 'Point'
        attribute = task_attribute(current) if current else None
        changes.append(_change(f'{task}: {"routine" if whole else "rate"}', attribute['values'] if attribute else [], values))
    if not changes:
        raise AgentError('Nothing would change.')
    fence = latlng_of(data.shp_geofence)
    points = task_geom_type(info.type) == 'Point'
    return {'summary': f'{"Change" if current else "Add"} task "{task}" of field "{field}"', 'field': field, 'changes': changes,
            'warnings': warnings,
            'preview': {'before': {'geofence': fence, 'task': before},
                        'after': {'geofence': fence, 'task': before if geometry is None else geometry}, 'points': points}}


def apply_task(proposal):
    arguments = proposal['arguments']
    data = existing_field(arguments['field'])
    name = arguments['task']
    current = data.get_task(name)
    old = current.task_info.model_dump(mode='json') if current else {'implement': ''}
    info = TaskInfo(name=name, **{key: arguments[key] if arguments.get(key) is not None else old[key]
                                  for key in ('type', 'hitch', 'implement')})
    if current:
        data.update_task(name, None, info)
    else:
        data.add_task(info)
    task = data.get_task(name)
    if arguments.get('geometry') is not None:
        _store(task.shp_task, _task_frame(info.type, arguments['geometry']))
        task.shp_task.empty = False
    set_task_attribute(task, arguments.get('values'))


TASK_KEYS = {'name', 'type', 'hitch', 'implement', 'geometry', 'values'}


def plan_new_field(name, traject, geofence, tasks=()):
    new_field_name(name)
    path, fence = _shape_frames(name, traject, geofence)
    warnings = _check_path(path, fence)
    changes = [_change('New field', '', name), _change('Traject length (m)', 0, round(path.length.sum(), 1)),
               _change('Geofence area (m²)', 0, round(fence.area.sum(), 1))]
    if len(tasks) > MAX_TASKS:
        raise AgentError(f'A field can get at most {MAX_TASKS} tasks at once.')
    names, polygons, area = set(), [], fence.geometry.union_all().buffer(0.01)
    for task in tasks:
        if not isinstance(task, dict) or set(task) - TASK_KEYS or not {'name', 'type', 'hitch', 'geometry'} <= set(task):
            raise AgentError('Every task needs a name, type, hitch and geometry; implement and values are optional.')
        title, implement = task['name'], task.get('implement', '')
        if not isinstance(title, str) or not NAME.fullmatch(title) or title in names:
            raise AgentError('Every task needs its own name of letters, digits, spaces, "-" and "_".')
        names.add(title)
        info = _task_info(title, {'type': task['type'], 'hitch': task['hitch'], 'implement': implement})
        _check_hitch(info)
        if not isinstance(implement, str) or (implement and not NAME.fullmatch(implement)):
            raise AgentError('An implement is a name from list_implements.')
        if implement and implement not in _implement_names():
            warnings.append(f'Uses the new implement "{implement}": approve that one first.')
        frame = _task_frame(info.type, task['geometry'])
        if task_geom_type(info.type) == 'Polygon':
            polygons += task['geometry']
        if not area.covers(frame.geometry.union_all()):
            warnings.append(f'Part of task "{title}" lies outside the geofence.')
        if task.get('values') is not None:
            _check_values(info, task['values'], len(frame))
        text = f'{info.type.value} on hitch {info.hitch.value}, {len(frame)} feature(s)'
        changes.append(_change(f'Task {title}', '', f'{text}, {implement}' if implement else text))
    return {'summary': f'Create field "{name}"', 'changes': changes, 'warnings': warnings,
            'preview': {'before': {}, 'after': {'geofence': [geofence], 'traject': [traject], 'task': polygons}}}


def apply_new_field(proposal):
    arguments = proposal['arguments']
    name, tasks = arguments['name'], arguments.get('tasks') or []
    missing = {task['implement'] for task in tasks if task.get('implement')} - _implement_names()
    if missing:
        raise AgentError(f'Implement "{sorted(missing)[0]}" does not exist: approve its proposal first.')
    try:
        Field(name)  # creates the folder
        apply_shapes({'arguments': {'field': name, 'traject': arguments['traject'], 'geofence': arguments['geofence']}})
        for task in tasks:
            apply_task({'arguments': {**{key: value for key, value in task.items() if key != 'name'}, 'field': name, 'task': task['name']}})
    except Exception:
        shutil.rmtree(os.path.join(paths.fields, name), ignore_errors=True)  # never leave half a field
        raise


def _new_implement(name, types, sections):
    try:
        return Implement(name=name, types=types, sections=[Section(**section) for section in sections])
    except ValidationError as error:
        raise AgentError(_validation_message(error))
    except TypeError:
        raise AgentError('Every section must be an object.')


def plan_implement(name, types, sections):
    if not NAME.fullmatch(name):
        raise AgentError('Use letters, digits, spaces, "-" and "_" for an implement name (at most 64).')
    if name in _implement_names() or os.path.exists(os.path.join(paths.implements, f'{name}.json')):
        raise AgentError(f'Implement "{name}" already exists.')
    if not types or not 1 <= len(sections) <= MAX_SECTIONS:
        raise AgentError(f'An implement needs at least one type and 1 to {MAX_SECTIONS} sections.')
    implement = _new_implement(name, types, sections)
    changes = [_change('New implement', '', name), _change('Types', '', ', '.join(kind.value for kind in implement.types))]
    for number, section in enumerate(implement.sections, 1):
        position, turn = section.transform.T, section.transform.R
        extra = [value for value in (section.link_length, section.offset) if value is not None]
        if not all(math.isfinite(value) for value in (section.width, section.up, section.down, *position, *turn, *extra)) \
                or len(position) != 3 or len(turn) != 3:
            raise AgentError(f'Section {number} needs numbers, and 3 of them for T and R.')
        if not 0 < section.width <= MAX_WIDTH or max(map(abs, position)) > MAX_WIDTH or not (0 <= section.up <= 5 and 0 <= section.down <= 5):
            raise AgentError(f'Section {number} has a size or position that is not possible (width at most {MAX_WIDTH} m).')
        changes.append(_change(f'Section {section.id or number}', '', f'{section.width} m wide at T {position}'))
    return {'summary': f'Create implement "{name}"', 'changes': changes}


def apply_implement(proposal):
    implement = _new_implement(**proposal['arguments'])
    implement_manager.add_implement(implement.name, implement)


def plan_copy(field, new_name):
    existing_field(field)
    new_field_name(new_name)
    return {'summary': f'Copy field "{field}" to "{new_name}"', 'changes': [_change('New field', '', new_name)], 'source_field': field}


def plan_select(field):
    existing_field(field)
    active = redis_server.get_value('pc.field.name')
    if field == active:
        raise AgentError(f'Field "{field}" is already active.')
    return {'summary': f'Make "{field}" the active field', 'changes': [_change('Active field', active, field)]}


def apply_select(proposal):
    Fields().select_field(proposal['changes'][0]['after'])


# Definitions as the agent sees them
_TEXT = {'type': 'string'}
_POINTS = {'type': 'array', 'items': {'type': 'array', 'items': {'type': 'number'}, 'minItems': 2, 'maxItems': 2},
           'description': 'Points as [lat, lng] in WGS84 decimal degrees'}
_VECTOR = {'type': 'array', 'items': {'type': 'number'}, 'minItems': 3, 'maxItems': 3}
_REASON = {'type': 'string', 'maxLength': 500, 'description': 'Why this change is needed; the operator reads this before approving'}
_NOT_APPLIED = ' This only files a proposal: nothing changes until the operator approves it on the robot. Check it with get_proposal.'


def _tool(description, function, properties=None, required=(), permission=None):
    schema = {'type': 'object', 'properties': deepcopy(properties or {}), 'required': list(required), 'additionalProperties': False}
    if permission:
        schema['properties']['reason'] = _REASON
        schema['required'].append('reason')
        description += _NOT_APPLIED
    return {'description': description, 'function': function, 'schema': schema, 'permission': permission}


TOOLS = {
    'get_robot_status': _tool('Live state of the robot: navigation state, GPS fix, errors, simulation and active field.', get_robot_status),
    'list_fields': _tool('Names of all fields and which one is active.', list_fields),
    'get_field': _tool('Traject, geofence and tasks of a field.', get_field, {'field': _TEXT}, ['field']),
    'list_implements': _tool('Implements that tasks can use, and the hitches of the robot.', list_implements),
    'get_navigation_settings': _tool('Navigation settings (velocities, path-following gains) with their limits. '
                                     'The steady_state and rough gains only have effect when lateral_controller_enabled is true.', get_navigation_settings),
    'propose_navigation_settings': _tool(
        'Propose other navigation settings. Give only the ones to change.', plan_navigation,
        {'settings': {'type': 'object', 'properties': {name: {'type': 'number'} for name in NAVIGATION}, 'additionalProperties': False}},
        ['settings'], 'parameters'),
    'propose_field_shapes': _tool(
        'Propose a new traject (driving path) and/or geofence for a field, and new geometry for its existing tasks. The traject must '
        'stay inside the geofence. Put everything that belongs together in one proposal: once one is applied, other waiting proposals '
        'for the same field are refused.', plan_shapes,
        {'field': _TEXT, 'traject': _POINTS, 'geofence': _POINTS,
         'tasks': {'type': 'array', 'maxItems': MAX_TASKS, 'description': 'geometry as in propose_task', 'items': {
             'type': 'object', 'required': ['name', 'geometry'],
             'properties': {'name': _TEXT, 'geometry': {'type': 'array', 'items': {'type': 'array'}}}}}}, ['field'], 'fields'),
    'propose_task': _tool(
        'Propose a change to a task of a field, or a new task. Geometry: a list of [lat, lng] points for discrete and intermittent '
        'tasks, a list of polygons (each a list of [lat, lng] points) for the other types.', plan_task,
        {'field': _TEXT, 'task': _TEXT, 'type': {'type': 'string', 'enum': [kind.value for kind in HitchType]}, 'hitch': _TEXT,
         'implement': {'type': 'string', 'description': 'Name from list_implements, or empty for none'},
         'geometry': {'type': 'array', 'items': {'type': 'array'}},
         'values': {'type': 'array', 'items': {'type': 'number'}, 'maxItems': MAX_POINTS,
                    'description': 'Per feature: rate (continuous, cardan) or routine number (discrete, intermittent)'}},
        ['field', 'task'], 'fields'),
    'propose_implement': _tool(
        'Propose a new implement. A section is drawn at hitch position + T; T is [x right, y forward, z up] in m, so an implement on a '
        'hitch that is not in the middle of the robot needs an x in the other direction to be centred. See list_implements.', plan_implement,
        {'name': _TEXT, 'types': {'type': 'array', 'items': {'type': 'string', 'enum': [kind.value for kind in HitchType]}},
         'sections': {'type': 'array', 'maxItems': MAX_SECTIONS, 'items': {
             'type': 'object', 'required': ['id', 'width', 'transform'],
             'properties': {'id': _TEXT, 'width': {'type': 'number', 'description': 'm'}, 'up': {'type': 'number'}, 'down': {'type': 'number'},
                            'transform': {'type': 'object', 'properties': {'T': _VECTOR, 'R': _VECTOR}, 'required': ['T']}}}}},
        ['name', 'types', 'sections'], 'fields'),
    'propose_new_field': _tool(
        'Propose a new field with its geofence, traject (driving path, inside the geofence) and optionally its tasks. An implement that '
        'is proposed but not approved yet may be used: the operator approves the implement first.', plan_new_field,
        {'name': _TEXT, 'traject': _POINTS, 'geofence': _POINTS,
         'tasks': {'type': 'array', 'maxItems': MAX_TASKS, 'description': 'type, hitch, implement, geometry and values as in propose_task',
                   'items': {'type': 'object', 'required': ['name', 'type', 'hitch', 'geometry'], 'properties': {
                       'name': _TEXT, 'type': {'type': 'string', 'enum': [kind.value for kind in HitchType]}, 'hitch': _TEXT,
                       'implement': _TEXT, 'geometry': {'type': 'array', 'items': {'type': 'array'}},
                       'values': {'type': 'array', 'items': {'type': 'number'}}}}}},
        ['name', 'traject', 'geofence'], 'fields'),
    'propose_copy_field': _tool('Propose a copy of a field under a new name.', plan_copy,
                                {'field': _TEXT, 'new_name': _TEXT}, ['field', 'new_name'], 'fields'),
    'propose_select_field': _tool('Propose to make another field the active one.', plan_select, {'field': _TEXT}, ['field'], 'fields'),
}

_TYPES = {'string': str, 'array': list, 'object': dict}


def check_arguments(schema, arguments):
    """The part of JSON schema that the definitions above use at the top level; the tools check the rest."""
    if not isinstance(arguments, dict):
        raise AgentError('The arguments must be an object.')
    unknown = set(arguments) - set(schema['properties'])
    missing = [name for name in schema['required'] if name not in arguments]
    if unknown or missing:
        raise AgentError('; '.join([f'Unknown argument "{name}"' for name in sorted(unknown)] + [f'Missing argument "{name}"' for name in missing]))
    for name, value in arguments.items():
        spec = schema['properties'][name]
        if not isinstance(value, _TYPES[spec['type']]):
            raise AgentError(f'"{name}" must be of type {spec["type"]}.')
        if len(value) > spec.get('maxLength', spec.get('maxItems', MAX_POINTS)):
            raise AgentError(f'"{name}" is too long.')
