# -*- coding: utf-8 -*-

import os
from typing import Optional

import yaml

CONFIG_ENV = 'FLEXGET_PLUGINS_CONFIG'
DEFAULT_PATH = '~/.config/flexget-plugins/config.yml'


def _load() -> dict:
    path = os.path.expanduser(os.environ.get(CONFIG_ENV) or DEFAULT_PATH)
    with open(path, 'r', encoding='utf-8') as stream:
        return yaml.safe_load(stream)


def get_secrets(name: str) -> dict:
    """Return the secrets section as is."""
    return _load()['secrets'][name]


def find_endpoint(name: str) -> Optional[str]:
    """Return the service endpoint, or None if it is not configured."""
    value = _load().get(name)
    if isinstance(value, dict):
        value = value.get('endpoint')
    return value or None


def get_endpoint(name: str) -> str:
    """Return the service endpoint, or fail if it is not configured."""
    endpoint = find_endpoint(name)
    if not endpoint:
        raise KeyError(name)
    return endpoint
