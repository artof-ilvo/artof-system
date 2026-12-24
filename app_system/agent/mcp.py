"""
MCP endpoint (Streamable HTTP, stateless, JSON responses): POST /mcp with `Authorization: Bearer <token>`.
https://modelcontextprotocol.io/specification
"""
import json
import logging
from urllib.parse import urlsplit

from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from . import proposals, store
from .store import AgentError

logger = logging.getLogger(__name__)
VERSIONS = ('2025-11-25', '2025-06-18', '2025-03-26')
INSTRUCTIONS = (
    'Controls an agricultural field robot (ARTOF). You can read its state and file proposals; you cannot change anything '
    'yourself. A human operator reviews every proposal on the robot, and it is only applied while the robot stands still '
    'outside automatic mode. Read the current values before proposing, give a clear reason, and never report a change as '
    'done until get_proposal says "applied".')


def _refuse(status, message, **headers):
    return JsonResponse({'message': message}, status=status, headers=headers)


def _error(identifier, code, message):
    return JsonResponse({'jsonrpc': '2.0', 'id': identifier, 'error': {'code': code, 'message': message}})


def _call(params):
    try:
        result = proposals.call_tool('agent', params.get('name'), params.get('arguments') or {})
        return {'content': [{'type': 'text', 'text': json.dumps(result, default=str)}], 'isError': False}
    except AgentError as error:
        return {'content': [{'type': 'text', 'text': str(error)}], 'isError': True}
    except Exception:
        logger.exception('Agent tool failed')
        return {'content': [{'type': 'text', 'text': 'Internal error on the robot; nothing was changed.'}], 'isError': True}


# No cookies are used here, so CSRF protection does not apply: the token authenticates every request
@csrf_exempt
def endpoint(request):
    if not store.config()['enabled']:
        return _refuse(404, 'Agent access is switched off on this robot.')
    origin = request.headers.get('Origin')
    if origin and urlsplit(origin).netloc != request.get_host():
        return _refuse(403, 'Requests from other websites are not allowed.')
    scheme, _, token = request.headers.get('Authorization', '').partition(' ')
    if scheme.lower() != 'bearer' or not store.token_valid(token.strip()):
        store.audit('agent', 'connect', ok=False, detail=f'Invalid token from {request.META.get("REMOTE_ADDR")}')
        return _refuse(401, 'Invalid token.', **{'WWW-Authenticate': 'Bearer'})
    if request.method != 'POST':
        return _refuse(405, 'Use POST.', Allow='POST')

    try:
        message = json.loads(request.body)
    except (ValueError, RecursionError):
        return _error(None, -32700, 'Invalid JSON')
    if not isinstance(message, dict) or not isinstance(message.get('params', {}), dict):
        return _error(None, -32600, 'Expected one JSON-RPC message')
    if 'id' not in message or 'method' not in message:
        return HttpResponse(status=202)  # notification or response: nothing to answer

    identifier, method, params = message['id'], message['method'], message.get('params', {})
    if method == 'initialize':
        version = params.get('protocolVersion')
        result = {'protocolVersion': version if version in VERSIONS else VERSIONS[0], 'capabilities': {'tools': {}},
                  'serverInfo': {'name': 'artof-robot', 'version': '1.0.0'}, 'instructions': INSTRUCTIONS}
    elif method == 'ping':
        result = {}
    elif method == 'tools/list':
        result = {'tools': [{'name': name, 'description': tool['description'], 'inputSchema': tool['schema'],
                             'annotations': {'readOnlyHint': tool['permission'] is None, 'destructiveHint': False}}
                            for name, tool in proposals.available_tools().items()]}
    elif method == 'tools/call':
        result = _call(params)
    else:
        return _error(identifier, -32601, f'Unknown method {method}')
    return JsonResponse({'jsonrpc': '2.0', 'id': identifier, 'result': result})
