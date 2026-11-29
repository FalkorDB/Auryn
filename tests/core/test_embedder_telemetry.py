"""onnxruntime (via fastembed) and the Hugging Face hub ship with telemetry ON by default; Auryn's
semantic search is local-only, so the embedder opts the user out automatically before either library
is imported. See issue #864 and auryn.core.embeddings.embedder._optout_third_party_telemetry."""

import os
import subprocess
import sys

from auryn.core.embeddings.embedder import _optout_third_party_telemetry

_VARS = ("ORT_DISABLE_TELEMETRY", "HF_HUB_DISABLE_TELEMETRY")


def test_optout_sets_defaults(monkeypatch):
    for v in _VARS:
        monkeypatch.delenv(v, raising=False)
    _optout_third_party_telemetry()
    assert all(os.environ[v] == "1" for v in _VARS)


def test_optout_never_overrides_user_choice(monkeypatch):
    # A user who deliberately re-enables telemetry (or picks any value) is honored -- setdefault
    # must not clobber it, so opting out stays the default without ever forcing the user's hand.
    for v in _VARS:
        monkeypatch.setenv(v, "0")
    _optout_third_party_telemetry()
    assert all(os.environ[v] == "0" for v in _VARS)


def test_set_at_import_before_fastembed_loads():
    """In a fresh interpreter with the vars unset, importing the embedder module must set them --
    and must do so WITHOUT importing fastembed/onnxruntime, i.e. before those libraries initialize
    (which is the only point at which the opt-out can take effect)."""
    env = {k: v for k, v in os.environ.items() if k not in _VARS}
    code = (
        "import os, sys; import auryn.core.embeddings.embedder;"
        "assert os.environ['ORT_DISABLE_TELEMETRY'] == '1', 'ORT not set at import';"
        "assert os.environ['HF_HUB_DISABLE_TELEMETRY'] == '1', 'HF not set at import';"
        "assert 'onnxruntime' not in sys.modules, 'onnxruntime imported before opt-out';"
        "assert 'fastembed' not in sys.modules, 'fastembed imported before opt-out';"
        "print('ok')"
    )
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ok"
