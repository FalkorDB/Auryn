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
    calls = list(module.calls)
    for fn in module.functions:
        calls += fn.calls
    for cls in module.classes:
        for m in cls.methods:
            calls += m.calls
    return calls


def _http(src: str) -> dict[str, str]:
    """{http_method: route} for every HTTP-client call parse_module finds in src."""
    calls = _all_calls(parse_module(src, "svc/client.py"))
    return {c.http_method: c.http_url for c in calls if c.http_url}


def test_requests_absolute_url_keeps_only_the_path():
    # service-to-service call: the host is opaque, the route is the path
    assert _http("import requests\ndef f():\n    requests.post('http://identity:8080/api/auth/verify', json={})\n") \
        == {"POST": "/api/auth/verify"}


def test_requests_fstring_local_var_renders_host_as_param():
    src = ("import requests\n"
           "def f(self):\n"
           "    url = f'{self.base}/api/auth/verify'\n"
           "    requests.get(url)\n")
    assert _http(src) == {"GET": "{param}/api/auth/verify"}


def test_httpx_async_client_context_manager_is_an_http_client():
    src = ("import httpx\n"
           "async def f():\n"
           "    verify_url = f'{BASE}/identity/api/auth/verify'\n"
           "    async with httpx.AsyncClient() as client:\n"
           "        await client.post(verify_url, json={})\n")
    assert _http(src) == {"POST": "{param}/identity/api/auth/verify"}


def test_dot_format_template_fields_become_param():
    src = ("import requests\n"
           "def f():\n"
           "    requests.get('http://{}/identity/api/auth/verify'.format(host))\n")
    assert _http(src) == {"GET": "/identity/api/auth/verify"}


def test_non_http_dot_get_is_not_an_http_call():
    # precision: dict.get / os.environ.get / queryset.get must NEVER be mistaken for HTTP
    src = ("import os\n"
           "def f(cache, qs):\n"
           "    cache.get('key')\n"
           "    os.environ.get('HOME')\n"
           "    qs.get(id=1)\n")
    assert _http(src) == {}


def test_resolution_emits_calls_api_edge_and_endpoint():
    src = ("import requests\n"
           "def verify():\n"
           "    requests.post('http://identity:8080/identity/api/auth/verify', json={})\n")
    items = list(resolution.resolve([parse_module(src, "svc/auth.py")], _PROJ))
    endpoints = [n for n in items if isinstance(n, GraphNode) and n.label == "APIEndpoint"]
    calls_api = [e for e in items if isinstance(e, GraphEdge) and e.rel_type == "CALLS_API"]
    assert len(endpoints) == 1
    assert endpoints[0].properties["route"] == "/identity/api/auth/verify"
    assert endpoints[0].properties["http_method"] == "POST"
    assert endpoints[0].properties["resolved"] is False
    assert len(calls_api) == 1 and calls_api[0].to_key["id"] == endpoints[0].key["id"]
