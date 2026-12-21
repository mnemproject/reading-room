"""Validate physical-layer yObjs against the schema drafts.

These JSON-Schema drafts (`schemas/*.schema.json`) are the data shapes for the to-be-added
yettagam yTypes (`machine`, `hardware_wallet`, `network_policy`). Graduating them to formal
meta-schema-1.0.1 yTypes + a YIP is the operator's step (an outward action). Here we just load,
self-check (the schemas are valid JSON Schema), and validate instances.
"""
from __future__ import annotations

import json
import os
from typing import Any

import jsonschema

SCHEMA_DIR = os.path.join(os.path.dirname(__file__), "schemas")
_SUFFIX = ".schema.json"
_cache: dict[str, dict] = {}


def schema_names() -> list[str]:
    return sorted(f[: -len(_SUFFIX)] for f in os.listdir(SCHEMA_DIR) if f.endswith(_SUFFIX))


def load_schema(name: str) -> dict:
    if name not in _cache:
        path = os.path.join(SCHEMA_DIR, name + _SUFFIX)  # ship-closure: optional (a schema in this package's own schema folder, named by the caller)
        if not os.path.exists(path):
            raise KeyError(f"unknown schema {name!r}; have {schema_names()}")
        with open(path, encoding="utf-8") as f:
            _cache[name] = json.load(f)
    return _cache[name]


def check_schema(name: str) -> None:
    """Raise if the schema itself is not a valid JSON Schema (draft-07)."""
    jsonschema.Draft7Validator.check_schema(load_schema(name))


def validate(name: str, instance: Any) -> None:
    """Validate `instance` against the named schema. Raises jsonschema.ValidationError on failure."""
    jsonschema.validate(instance=instance, schema=load_schema(name))


def is_valid(name: str, instance: Any) -> bool:
    try:
        validate(name, instance)
        return True
    except jsonschema.ValidationError:
        return False
