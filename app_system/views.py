from django.shortcuts import render, redirect
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from .utils.job import AddonManager, ProcessManager
import artof_utils.paths as paths
from artof_utils.redis_instance import redis_server
from artof_utils.implement import implement_manager
from artof_utils.schemas.implement import Implement, Section
from artof_utils.schemas.settings import HitchName, HitchType, PlatformSettings, Transform, VehicleConfig
from pydantic import ValidationError

from os import path
import copy
import json
import re
import threading
import time


# Create your views here.
# Settings
def settings(request):
    return render(request, "system/settings.html")


SETTINGS_FILES = ('settings.json', 'config.json', 'types.json')
PLATFORM_SETTINGS_FILE = 'settings.json'


def _config_hitch_names():
    """
    Hitch names (as in settings.json, upper case) that config.json defines both PLC variable groups for:
    plc.control.hitch_<name> and plc.monitor.hitch_<name>. Other hitch names make artof-core throw
    RedisNoSuchVariableException.
    """
    try:
        with open(path.join(paths.base, 'config.json'), 'r') as f:
            plc = json.load(f)['variables']['plc']
    except (OSError, ValueError, KeyError, TypeError):
        return None
    groups = []
    for part in ('control', 'monitor'):
        groups.append({key[len('hitch_'):] for key in plc.get(part, {}) if key.startswith('hitch_')})
    return sorted(name.upper() for name in groups[0] & groups[1])


def _render_platform_edit(request, data, error=None, status=200, raw_json=None):
    context = {
        'settings_data': data,
        'raw_json': raw_json,
        'types': [t.value for t in HitchType],
        'hitch_names': [n.value for n in HitchName],
        'config_hitch_names': _config_hitch_names(),
        'vehicle_configs': [c.value for c in VehicleConfig],
        'error': error,
    }
    return render(request, "system/platform_edit.html", context, status=status)


def _validate_platform_settings(data):
    """Returns an error message, or None when `data` is valid for artof_utils' PlatformSettings."""
    if not isinstance(data, dict):
        return "The settings must be a JSON object."
    try:
        # The model fills in missing keys of the dict it is given: validate a copy.
        PlatformSettings.model_validate(copy.deepcopy(data))
    except ValidationError as e:
        return "Invalid settings: " + "; ".join(
            "%s: %s" % (".".join(str(p) for p in err['loc']), err['msg']) for err in e.errors())
    names = [hitch.get('name') for hitch in data.get('hitches', [])]
    if len({name.lower() for name in names}) < len(names):
        return "Each hitch needs a different name."
    configured = _config_hitch_names()
    if configured is not None:
        missing = [name for name in names if name not in configured]
        if missing:
            return ("config.json has no PLC variables for hitch %s: add plc.control.hitch_<name> and "
                    "plc.monitor.hitch_<name> for it (and the matching PLC data), or use one of: %s."
                    % (", ".join(missing), ", ".join(configured) or "none"))
    return None


def restart_system(request):
    """Asks ilvo-system-manager to restart itself, with all its processes and add-ons."""
    if request.method != 'POST':
        return HttpResponse("Method not allowed", status=405)
    system = redis_server.get_json_value("system")
    system["RestartCommand"] = True
    redis_server.set_json_value("system", system)
    redis_server.set_value("pc.execution.notification",
                           "The system is restarting. This page reconnects in a few seconds.")
    return redirect(reverse('system:settings'))


def edit_settings(request):
    if request.method == 'POST':
        filename = request.POST.get('name', '')
        if filename not in SETTINGS_FILES:
            return HttpResponse("Unknown settings file \"%s\"" % filename, status=400)
        raw = request.POST.get('data', '')
        if filename == PLATFORM_SETTINGS_FILE:
            try:
                data = json.loads(raw)
            except ValueError as e:
                return _render_platform_edit(request, {}, "Invalid JSON: %s" % e, 400, raw_json=raw)
            error = _validate_platform_settings(data)
            if error:
                return _render_platform_edit(request, data, error, 400)
        else:
            data = json.loads(raw)
        filepath = path.join(paths.base, filename)

        # Written as posted (not as the model dumps it), so keys outside the schema are kept.
        with open(filepath, 'w') as f:
            json.dump(data, f, indent=4)

        return redirect(reverse('system:settings'))
    elif request.method == 'GET':
        filename = request.GET.get('filename', '')
        if filename not in SETTINGS_FILES:
            return HttpResponse("Unknown settings file \"%s\"" % filename, status=404)
        filepath = path.join(paths.base, filename)

        context = {"Name": filename, "Json": ""}
        if path.exists(filepath):
            with open(filepath, 'r') as f:
                data = json.load(f)
        else:
            return HttpResponse("Filename \"%s\" does not exist" % filepath, status=404)

        if filename == PLATFORM_SETTINGS_FILE:
            return _render_platform_edit(request, data)
        context["Json"] = json.dumps(data, indent=4)
        return render(request, "system/editor.html", context)
    else:
        # Handle other HTTP methods if needed
        return HttpResponse('Unsupported method', status=405)


# Processes
def processes(request):
    manager = ProcessManager()
    return render(request, "system/process.html", context={"processes": manager.get()})


def start_process(request):
    manager = ProcessManager()
    manager.start(request.GET.get('name', ''))
    return redirect(reverse('system:process'))


def stop_process(request):
    manager = ProcessManager()
    manager.stop(request.GET.get('name', ''))
    return redirect(reverse('system:process'))


def edit_process(request):
    manager = ProcessManager()
    if request.method == 'POST':
        name = request.POST.get('name', '')
        data = json.loads(request.POST.get('data', ''))
        data["Name"] = name
        # Inhibit process editing via Json
        # manager.edit(name, data)

        return redirect(reverse('system:process'))
    elif request.method == 'GET':
        process_name = request.GET.get('name', '')
        process = [process for process in manager.get() if process["Name"] == process_name]
        if len(process) == 0:
            return HttpResponse("Process not found", status=404)

        return render(request, "system/editor.html", context=process[0])
    else:
        # Handle other HTTP methods if needed
        return HttpResponse('Unsupported method', status=405)


# Addons
def addons(request):
    manager = AddonManager()
    return render(request, "system/addon.html", context={"addons": manager.get()})


def start_addon(request):
    manager = AddonManager()
    manager.start(request.GET.get('name', ''))
    return redirect(reverse('system:addon'))


def stop_addon(request):
    manager = AddonManager()
    manager.stop(request.GET.get('name', ''))
    return redirect(reverse('system:addon'))


def update_addon(request):
    manager = AddonManager()
    manager.update(request.GET.get('name', ''))
    return redirect(reverse('system:addon'))


# Keys the system manager (artof-core IlvoJobData/IlvoAddon) keeps up to date itself.
ADDON_RUNTIME_KEYS = ('ContainerId', 'Running', 'Pid', 'ExitCode', 'ErrorMessage', 'StartTimeISO',
                      'StartCommand', 'StopCommand', 'UpdateCommand')
ADDON_IMAGE_PLACEHOLDER = 'registryserver/image_name'
# Docker container names: https://github.com/moby/moby/blob/master/daemon/names/names.go
DOCKER_NAME = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9_.-]+$')


def _addon_config(addon):
    """The part of an addon entry that is edited (everything except the runtime keys)."""
    return {key: value for key, value in addon.items() if key not in ADDON_RUNTIME_KEYS}


def _validate_addon(data, original_name, existing_names):
    """
    Returns an error message, or None when the system manager can use `data`.
    The manager crashes on an addon without DockerConfig.Image, and loops until it crashes when the image cannot be
    found or pulled, so those are refused here.
    """
    if not isinstance(data, dict):
        return "The addon must be a JSON object."
    name = data.get('Name')
    if not isinstance(name, str) or not DOCKER_NAME.match(name):
        return "The name must be at least 2 characters: letters, digits, '_', '.' or '-', starting with a letter or digit."
    if original_name and name != original_name:
        return "An addon cannot be renamed: the system manager would keep the old one. Delete it and add a new one."
    if not original_name and name in existing_names:
        return "An addon named \"%s\" already exists." % name
    config = data.get('DockerConfig')
    if not isinstance(config, dict):
        return "DockerConfig must be an object with at least an Image."
    image = config.get('Image')
    if not isinstance(image, str) or not image.strip() or image.strip() == ADDON_IMAGE_PLACEHOLDER:
        return "DockerConfig.Image must name a Docker image, e.g. axelwillekens/artof-taskmap-addon:dev."
    if any(c.isspace() for c in image):
        return "The image name cannot contain spaces."
    if not isinstance(data.get('DockerRegistry', {}), dict):
        return "DockerRegistry must be an object."
    host = config.get('HostConfig', {})
    if not isinstance(host, dict):
        return "DockerConfig.HostConfig must be an object."
    binds = host.get('Binds', [])
    if not isinstance(binds, list) or not all(isinstance(b, str) and ':' in b for b in binds):
        return "HostConfig.Binds must be a list of \"host path:container path\" strings."
    env = config.get('Env', [])
    if not isinstance(env, list) or not all(isinstance(e, str) and '=' in e for e in env):
        return "DockerConfig.Env must be a list of \"NAME=value\" strings."
    if 'AutoStart' in data and not isinstance(data['AutoStart'], bool):
        return "AutoStart must be true or false."
    return None


def _render_addon_edit(request, data, original_name, status_info=None, error=None, status=200, raw_json=None):
    context = {
        'addon_data': data,
        'original_name': original_name,
        'status_info': status_info,
        'error': error,
        'raw_json': raw_json,
    }
    return render(request, "system/addon_edit.html", context, status=status)


def edit_addon(request):
    manager = AddonManager()
    if request.method == 'POST':
        original_name = request.POST.get('original_name', '')
        raw = request.POST.get('data', '')
        existing = {addon.get('Name'): addon for addon in manager.jobs}
        if original_name and original_name not in existing:
            return HttpResponse("Addon not found", status=404)
        try:
            data = json.loads(raw)
        except ValueError as e:
            return _render_addon_edit(request, {'Name': original_name}, original_name, error="Invalid JSON: %s" % e,
                                      status=400, raw_json=raw)
        error = _validate_addon(data, original_name, existing.keys())
        if error:
            return _render_addon_edit(request, data, original_name, error=error, status=400)

        # Keep what the system manager reports (container id, state, commands); replace the configuration.
        entry = {key: value for key, value in existing.get(original_name, {}).items() if key in ADDON_RUNTIME_KEYS}
        entry.update(_addon_config(data))
        manager.edit(entry['Name'], entry)
        return redirect(reverse('system:addon'))

    elif request.method == 'GET':
        addon_name = request.GET.get('name', '')
        if addon_name == "new_addon":
            return _render_addon_edit(request, _addon_config(manager.new_addon()), '')
        addon = next((addon for addon in manager.get() if addon["Name"] == addon_name), None)
        if addon is None:
            return HttpResponse("Addon not found", status=404)
        status_info = {
            'running': addon['Status'] == 'Running',
            'container': addon['ContainerId'],
            'started': addon['StartTime'],
            'exit_code': addon.get('ExitCode'),
            'error': addon.get('ErrorMessage'),
        }
        config = _addon_config({k: v for k, v in addon.items() if k not in ('Json', 'Idx', 'StartTime', 'Status')})
        return _render_addon_edit(request, config, addon_name, status_info)
    else:
        # Handle other HTTP methods if needed
        return HttpResponse('Unsupported method', status=405)

def delete_addon(request):
    manager = AddonManager()
    manager.delete(request.GET.get('name', ''))
    return render(request, "system/addon.html", context={"addons": AddonManager().get()})

# Monitor
def monitor(request):
    return render(request, "system/monitor.html", context={"variables": redis_server.variables})

def monitor_edit(request):
    body_unicode = request.body.decode('utf-8')
    body = json.loads(body_unicode)
    redis_server.set_value(body["name"], body["value"])
    return JsonResponse({})

# How long a pulse holds a boolean at the opposite value (s).
PULSE_SECONDS = 0.5
# Booleans being pulsed: a second pulse would read the inverted value and leave it inverted.
_pulsing = set()
_pulsing_lock = threading.Lock()


def monitor_pulse(request):
    """Set a boolean Redis variable to the opposite value for PULSE_SECONDS, then restore it."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST only'}, status=405)
    try:
        name = json.loads(request.body.decode('utf-8'))['name']
    except (ValueError, KeyError, TypeError):
        return JsonResponse({'error': 'Expected JSON with a name'}, status=400)
    if redis_server.variables.get(name, {}).get('type') != 'bool':
        return JsonResponse({'error': f'{name} is not a boolean variable'}, status=400)

    with _pulsing_lock:
        if name in _pulsing:
            return JsonResponse({'error': f'{name} is already being pulsed'}, status=409)
        _pulsing.add(name)
    try:
        value = bool(redis_server.get_value(name))
        redis_server.set_value(name, not value)
        try:
            time.sleep(PULSE_SECONDS)
        finally:
            redis_server.set_value(name, value)
    finally:
        with _pulsing_lock:
            _pulsing.discard(name)
    return JsonResponse({'name': name, 'value': value})


# Implement
def implement(request):
    implements = []
    for idx, implement in enumerate(implement_manager.implements):
        implements.append({'idx': idx, 'name': implement.name})
    return render(request, "system/implement.html", context={'implements': implements})

def _platform_context():
    """Robot outline and hitches from settings.json, for the implement preview."""
    try:
        with open(paths.platform_settings, 'r') as f:
            platform = json.load(f)
    except (OSError, ValueError):
        return {'robot': None, 'hitches': []}
    hitches = [{key: hitch.get(key) for key in ('name', 'types', 'transform', 'link_length')}
               for hitch in platform.get('hitches', [])]
    return {'robot': platform.get('robot'), 'hitches': hitches}


def _unsafe_implement_name(name):
    """True when `name` would not stay inside the implement directory as `<name>.json`."""
    return any(c in name for c in '/\\') or name.startswith('.')


def _validate_implement_name(name, original_name):
    """Returns an error message, or None when `name` can be used as implement file name."""
    if not name or name.strip() != name:
        return "The implement needs a name without leading or trailing spaces."
    if _unsafe_implement_name(name):
        return "The name cannot contain slashes or start with a dot."
    if name != original_name and path.exists(path.join(paths.implements, '%s.json' % name)):
        return "An implement named \"%s\" already exists." % name
    return None


def _render_implement_edit(request, data, original_name, error=None, status=200, raw_json=None):
    context = {
        'implement_data': data,
        'raw_json': raw_json,
        'platform_data': _platform_context(),
        'original_name': original_name,
        'types': [t.value for t in HitchType],
        'error': error,
    }
    return render(request, "system/implement_edit.html", context, status=status)


def implement_edit(request):
    if request.method == 'POST':
        original_name = request.POST.get('original_name', '')
        raw = request.POST.get('data', '')
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("The implement must be a JSON object.")
            implement_ = Implement(**data)
        except ValidationError as e:
            errors = "; ".join("%s: %s" % (".".join(str(p) for p in err['loc']), err['msg']) for err in e.errors())
            return _render_implement_edit(request, data, original_name, "Invalid implement: %s" % errors, 400)
        except ValueError as e:
            return _render_implement_edit(request, {'name': original_name}, original_name,
                                          "Invalid JSON: %s" % e, 400, raw_json=raw)

        error = _validate_implement_name(implement_.name, original_name)
        if error:
            return _render_implement_edit(request, data, original_name, error, 400)

        implement_manager.update_implement(implement_.name, implement_)
        if original_name and original_name != implement_.name:
            implement_manager.remove_implement(original_name)
        return redirect(reverse('system:implement'))
    elif request.method == 'GET':
        name = request.GET.get('name')
        if name == 'new':
            section = Section(id='S', width=0.5, up=0.05, down=0.05, transform=Transform(T=[0.0, -1.0, 0.0]))
            return _render_implement_edit(request, Implement(name='', sections=[section]).context, '')
        if not name or _unsafe_implement_name(name) or not path.exists(path.join(paths.implements, '%s.json' % name)):
            return HttpResponse("Implement \"%s\" not found" % name, status=404)
        return _render_implement_edit(request, implement_manager.get_implement(name).context, name)
    else:
        # Handle other HTTP methods if needed
        return HttpResponse('Unsupported method', status=405)


def implement_remove(request):
    implement_manager.remove_implement(request.GET.get('name'))
    return implement(request)
