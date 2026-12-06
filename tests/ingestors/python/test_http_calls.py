"""The Python HTTP-caller seam (ADR 0006): `requests`/`httpx` client calls become a route + verb on
the RawCall, which resolution turns into `caller -CALLS_API-> APIEndpoint{route}` -- the route-keyed
placeholder the http-endpoints hook resolves to a handler (e.g. a Python service calling a Java one).
Offline: parse + resolve, no FalkorDB."""

from __future__ import annotations

from auryn.core.graph_model import GraphEdge, GraphNode
from auryn.ingestors.python import resolution
from auryn.ingestors.python.file_parser import parse_module

_PROJ = "python://demo"


def _all_calls(module):
    """Every RawCall in the module -- module scope, functions, methods, and nested defs/classes."""
    def fn_calls(fn):
        out = list(fn.calls)
        for n in fn.nested:
            out += fn_calls(n)
        return out

    def cls_calls(cls):
        out = []
        for m in cls.methods:
            out += fn_calls(m)
        for nc in cls.nested:
            out += cls_calls(nc)
        return out

    out = list(module.calls)
    for fn in module.functions:
        out += fn_calls(fn)
    for cls in module.classes:
        out += cls_calls(cls)
    return out


def _http(src: str) -> list[tuple[str, str]]:
    """Every (method, route) an HTTP-client call produced -- preserves each pair (no same-verb overwrite)."""
    return sorted((c.http_method, c.http_url) for c in _all_calls(parse_module(src, "svc/client.py")) if c.http_url)


def test_requests_absolute_url_keeps_only_the_path():
    assert _http("import requests\ndef f():\n    requests.post('http://identity:8080/api/auth/verify', json={})\n") \
        == [("POST", "/api/auth/verify")]


def test_requests_fstring_local_var_renders_host_as_param():
    src = ("import requests\n"
           "def f(self):\n"
           "    url = f'{self.base}/api/auth/verify'\n"
           "    requests.get(url)\n")
    assert _http(src) == [("GET", "{param}/api/auth/verify")]


def test_httpx_async_client_context_manager_is_an_http_client():
    src = ("import httpx\n"
           "async def f():\n"
           "    verify_url = f'{BASE}/identity/api/auth/verify'\n"
           "    async with httpx.AsyncClient() as client:\n"
           "        await client.post(verify_url, json={})\n")
    assert _http(src) == [("POST", "{param}/identity/api/auth/verify")]


def test_dot_format_template_fields_become_param():
    src = ("import requests\n"
           "def f():\n"
           "    requests.get('http://{}/identity/api/auth/verify'.format(host))\n")
    assert _http(src) == [("GET", "/identity/api/auth/verify")]


def test_interpolation_in_the_path_renders_param_not_dropped():
    src = ("import requests\n"
           "def f(uid):\n"
           "    requests.get(f'http://h/api/user/{uid}/profile')\n")
    assert _http(src) == [("GET", "/api/user/{param}/profile")]


def test_import_alias_binds_the_client_name():
    assert _http("import requests as r\ndef f():\n    r.get('http://h/api/x')\n") == [("GET", "/api/x")]


def test_non_http_dot_get_is_not_an_http_call():
    # precision: a file that never imports requests/httpx does NO detection; dict.get / os.environ.get etc.
    src = ("import os\n"
           "def f(cache, qs):\n"
           "    cache.get('key')\n"
           "    os.environ.get('HOME')\n"
           "    qs.get(id=1)\n")
    assert _http(src) == []


def test_param_shadows_the_imported_client_name():
    # `requests` is a param here -> it is NOT the imported module, so `.get` is not an HTTP call
    assert _http("import requests\ndef f(requests):\n    requests.get('/x')\n") == []


def test_position_aware_url_each_call_sees_its_own_binding():
    src = ("import requests\n"
           "def f():\n"
           "    url = '/a'\n"
           "    requests.get(url)\n"
           "    url = '/b'\n"
           "    requests.get(url)\n")
    assert _http(src) == [("GET", "/a"), ("GET", "/b")]


def test_reassigning_a_url_to_an_unresolvable_value_forgets_it():
    src = ("import requests\n"
           "def f():\n"
           "    url = '/a'\n"
           "    url = compute()\n"
           "    requests.get(url)\n")
    assert _http(src) == []


def test_client_var_reassigned_to_non_client_is_no_longer_a_client():
    src = ("import httpx\n"
           "def f():\n"
           "    client = httpx.Client()\n"
           "    client = {}\n"
           "    client.get('/x')\n")
    assert _http(src) == []


def test_request_generic_form_method_and_url():
    src = ("import requests\n"
           "def f():\n"
           "    requests.request('POST', 'http://h/api/x')\n"
           "    requests.request(method='PUT', url='/y')\n")
    assert _http(src) == [("POST", "/api/x"), ("PUT", "/y")]


def test_all_param_route_is_skipped():
    # f"{base}{path}" -> "/{param}" has no concrete segment: it would match any /{id} endpoint
    src = ("import requests\n"
           "def f(base, path):\n"
           "    requests.get(f'{base}{path}')\n")
    assert _http(src) == []


def test_query_and_fragment_stripped_before_scheme_detection():
    # the inner https:// is in the query, not the scheme -> the route is the leading path
    src = ("import requests\n"
           "def f():\n"
           "    requests.get('/redirect?next=https://evil/api/x')\n")
    assert _http(src) == [("GET", "/redirect")]


def test_http_call_in_a_nested_def_is_collected():
    src = ("import requests\n"
           "def outer():\n"
           "    def inner():\n"
           "        requests.post('http://h/api/inner')\n"
           "    return inner\n")
    assert _http(src) == [("POST", "/api/inner")]


def test_resolution_emits_calls_api_edge_and_no_plain_calls_edge():
    src = ("import requests\n"
           "def verify():\n"
           "    requests.post('http://identity:8080/identity/api/auth/verify', json={})\n")
    items = list(resolution.resolve([parse_module(src, "svc/auth.py")], _PROJ))
    endpoints = [n for n in items if isinstance(n, GraphNode) and n.label == "APIEndpoint"]
    calls_api = [e for e in items if isinstance(e, GraphEdge) and e.rel_type == "CALLS_API"]
    plain_calls = [e for e in items if isinstance(e, GraphEdge) and e.rel_type == "CALLS"]
    assert len(endpoints) == 1
    assert endpoints[0].properties["route"] == "/identity/api/auth/verify"
    assert endpoints[0].properties["http_method"] == "POST"
    assert endpoints[0].properties["resolved"] is False
    assert len(calls_api) == 1 and calls_api[0].to_key["id"] == endpoints[0].key["id"]
    assert plain_calls == []  # the HTTP call is NOT also emitted as a generic CALLS to requests.post
