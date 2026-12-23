"""Test helper: run a block with a clean, controlled set of model/judge settings."""
import os
from contextlib import contextmanager

SETTINGS = ["LLM_PROVIDER", "LLM_URL", "LLM_API_KEY", "LLM_MODEL",
            "JUDGE_ENABLED", "JUDGE_PROVIDER", "JUDGE_URL", "JUDGE_API_KEY", "JUDGE_MODEL"]


@contextmanager
def settings(**values):
    """Clear every model/judge setting, apply `values`, restore the environment afterwards.
    (Live hosts registered meanwhile are kept, exactly as in a real process.)"""
    keys = set(SETTINGS) | set(values)
    old = {k: os.environ.pop(k, None) for k in keys}
    os.environ.update({k: v for k, v in values.items() if v is not None})
    try:
        yield
    finally:
        for k in keys:
            os.environ.pop(k, None)
            if old[k] is not None:
                os.environ[k] = old[k]
