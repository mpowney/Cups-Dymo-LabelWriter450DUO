"""Kept label-webhook authentication, validation, and template binding."""

import copy
import hashlib
import hmac
import json
import math
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from .document import ImageBlock, LabelDoc, TextBlock


MAX_BODY_BYTES = 64 * 1024
SIGNATURE_TOLERANCE_SECONDS = 300
_TOKEN_RE = re.compile(r'\{\{([A-Za-z_][A-Za-z0-9_.]*)\}\}')
_COMMON_FIELDS = {
    'event', 'kind', 'id', 'short_code', 'label_url', 'url', 'own_codes',
    'name', 'path', 'location', 'copies', 'params', 'sent_at', 'test',
    'details',
}
_THING_DETAIL_FIELDS = {
    'type', 'brand', 'model', 'serial', 'lifecycle', 'condition', 'container',
    'tags', 'purchase',
}
_PLACE_DETAIL_FIELDS = {'place_kind', 'children', 'things'}
_CONTAINER_DETAIL_FIELDS = _THING_DETAIL_FIELDS | {'contents'}
_JOINED_FIELDS = {
    'path': ' / ',
    'spot_path': ' / ',
    'own_codes': ', ',
    'details.tags': ', ',
}
_PLACEHOLDERS = {
    'event', 'kind', 'id', 'short_code', 'label_url', 'url', 'own_codes',
    'name', 'path', 'room', 'spot_path', 'location.id', 'location.name',
    'copies', 'sent_at', 'test', 'quantity',
    *{f'details.{field}' for field in _CONTAINER_DETAIL_FIELDS},
    'details.purchase.purchased_on',
    'details.place_kind', 'details.children', 'details.things',
}


class KeptWebhookError(ValueError):
    """A request/configuration failure that is safe to return to Kept."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True)
class KeptWebhookConfig:
    secret: str
    template_ids: dict[str, str]


def config_from_env() -> KeptWebhookConfig:
    secret = os.environ.get('KEPT_WEBHOOK_SECRET', '')
    if not secret:
        raise KeptWebhookError(
            'webhook_not_configured',
            'Kept webhook secret is not configured',
            503,
        )
    return KeptWebhookConfig(
        secret=secret,
        template_ids={
            'thing': os.environ.get('KEPT_WEBHOOK_THING_LABEL_ID', '').strip(),
            'container': os.environ.get('KEPT_WEBHOOK_CONTAINER_LABEL_ID', '').strip(),
            'place': os.environ.get('KEPT_WEBHOOK_PLACE_LABEL_ID', '').strip(),
        },
    )


def _signature_parts(header: str) -> tuple[int, str]:
    parts = {}
    for item in header.split(','):
        key, separator, value = item.partition('=')
        key, value = key.strip(), value.strip()
        if not separator or not key or not value or key in parts:
            raise KeptWebhookError(
                'invalid_signature', 'Kept signature is malformed', 401)
        parts[key] = value
    if set(parts) != {'t', 'v1'}:
        raise KeptWebhookError(
            'invalid_signature', 'Kept signature is malformed', 401)
    try:
        timestamp = int(parts['t'])
    except ValueError:
        raise KeptWebhookError(
            'invalid_signature', 'Kept signature is malformed', 401) from None
    if not re.fullmatch(r'[0-9a-f]{64}', parts['v1']):
        raise KeptWebhookError(
            'invalid_signature', 'Kept signature is malformed', 401)
    return timestamp, parts['v1']


def verify_signature(
    secret: str,
    header: Optional[str],
    raw_body: bytes,
    now: Optional[float] = None,
) -> str:
    if not header:
        raise KeptWebhookError(
            'invalid_signature', 'Kept signature is missing', 401)
    timestamp, supplied = _signature_parts(header)
    current = time.time() if now is None else now
    if abs(current - timestamp) > SIGNATURE_TOLERANCE_SECONDS:
        raise KeptWebhookError(
            'invalid_signature', 'Kept signature is stale', 401)
    signed = str(timestamp).encode('ascii') + b'.' + raw_body
    expected = hmac.new(
        secret.encode('utf-8'), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, supplied):
        raise KeptWebhookError(
            'invalid_signature', 'Kept signature is invalid', 401)
    return supplied


def _reject(code: str, message: str, status: int = 422):
    raise KeptWebhookError(code, message, status)


def _require_exact_keys(value: Any, keys: set[str], name: str) -> dict:
    if not isinstance(value, dict):
        _reject('invalid_payload', f'{name} must be an object')
    if set(value) != keys:
        _reject('invalid_payload', f'{name} has an unexpected shape')
    return value


def _string(value: Any, name: str, *, nullable: bool = False) -> Optional[str]:
    if value is None and nullable:
        return None
    if not isinstance(value, str):
        _reject('invalid_payload', f'{name} must be a string')
    return value


def _integer(value: Any, name: str, *, minimum: Optional[int] = None,
             maximum: Optional[int] = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        _reject('invalid_payload', f'{name} must be an integer')
    if minimum is not None and value < minimum:
        _reject('invalid_payload', f'{name} must be at least {minimum}')
    if maximum is not None and value > maximum:
        _reject('invalid_payload', f'{name} must not exceed {maximum}')
    return value


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _reject('invalid_payload', f'{name} must be a number')
    if not math.isfinite(value):
        _reject('invalid_payload', f'{name} must be finite')
    return value


def _string_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        _reject('invalid_payload', f'{name} must be a list of strings')
    return value


def validate_payload(raw: Any) -> dict:
    if not isinstance(raw, dict):
        _reject('invalid_payload', 'Payload must be a JSON object')
    kind = raw.get('kind')
    if kind not in ('thing', 'container', 'place'):
        _reject('invalid_payload', 'kind must be thing, container, or place')
    expected = _COMMON_FIELDS | ({'quantity'} if kind != 'place' else set())
    payload = _require_exact_keys(raw, expected, 'Payload')
    if payload['event'] != 'label.print':
        _reject('invalid_event', 'event must be label.print')
    for key in ('id', 'short_code', 'label_url', 'url', 'name', 'sent_at'):
        if not isinstance(payload[key], str):
            _reject('invalid_payload', f'{key} must be a string')
    if not payload['id'] or not payload['short_code']:
        _reject('invalid_payload', 'id and short_code must not be empty')
    try:
        datetime.fromisoformat(payload['sent_at'].replace('Z', '+00:00'))
    except ValueError:
        _reject('invalid_payload', 'sent_at must be an ISO 8601 timestamp')
    _string_list(payload['own_codes'], 'own_codes')
    _string_list(payload['path'], 'path')
    location = _require_exact_keys(payload['location'], {'id', 'name'}, 'location')
    _string(location['id'], 'location.id')
    _string(location['name'], 'location.name')
    copies = _integer(payload['copies'], 'copies', minimum=1, maximum=99)
    payload['copies'] = copies
    params = payload['params']
    if not isinstance(params, dict) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in params.items()
    ):
        _reject('invalid_payload', 'params must be an object of strings')
    if not isinstance(payload['test'], bool):
        _reject('invalid_payload', 'test must be a boolean')

    details = payload['details']
    if kind == 'thing':
        detail_keys = _THING_DETAIL_FIELDS
    elif kind == 'container':
        detail_keys = _CONTAINER_DETAIL_FIELDS
    else:
        detail_keys = _PLACE_DETAIL_FIELDS
    details = _require_exact_keys(details, detail_keys, 'details')
    if kind == 'place':
        _string(details['place_kind'], 'details.place_kind')
        _integer(details['children'], 'details.children', minimum=0)
        _integer(details['things'], 'details.things', minimum=0)
    else:
        _number(payload['quantity'], 'quantity')
        for key in ('type', 'brand', 'model', 'serial', 'condition'):
            _string(details[key], f'details.{key}', nullable=True)
        _string(details['lifecycle'], 'details.lifecycle')
        if not isinstance(details['container'], bool):
            _reject('invalid_payload', 'details.container must be a boolean')
        if (kind == 'thing' and details['container']) or (
            kind == 'container' and not details['container']
        ):
            _reject('invalid_payload', 'details.container does not match kind')
        _string_list(details['tags'], 'details.tags')
        purchase = details['purchase']
        if purchase is not None:
            purchase = _require_exact_keys(
                purchase, {'purchased_on'}, 'details.purchase')
            if purchase['purchased_on'] is not None:
                _string(purchase['purchased_on'], 'details.purchase.purchased_on')
        if kind == 'container':
            _integer(details['contents'], 'details.contents', minimum=0)
    return payload


def _field(payload: dict, path: str) -> Any:
    if path not in _PLACEHOLDERS:
        raise KeptWebhookError(
            'unknown_placeholder',
            f'Unknown Kept placeholder: {path}',
            422,
        )
    if path == 'room':
        place_path = payload['path']
        return place_path[1] if len(place_path) > 1 else None
    if path == 'spot_path':
        return payload['path'][2:]
    value: Any = payload
    for part in path.split('.'):
        if value is None or (
            isinstance(value, dict) and part not in value
        ):
            return None
        if not isinstance(value, dict):
            raise KeptWebhookError(
                'unknown_placeholder',
                f'Kept placeholder is not printable: {path}',
                422,
            )
        value = value[part]
    return value


def _field_text(payload: dict, path: str) -> str:
    value = _field(payload, path)
    if value is None:
        return ''
    if path == 'short_code':
        text = str(value)
        return f'{text[:3]}-{text[-3:]}'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, list):
        separator = _JOINED_FIELDS.get(path)
        if separator is None:
            raise KeptWebhookError(
                'unknown_placeholder',
                f'Kept placeholder is not printable: {path}',
                422,
            )
        if any(not isinstance(item, str) for item in value):
            raise KeptWebhookError(
                'unknown_placeholder',
                f'Kept placeholder is not printable: {path}',
                422,
            )
        return separator.join(value)
    if isinstance(value, dict):
        raise KeptWebhookError(
            'unknown_placeholder',
            f'Kept placeholder is not printable: {path}',
            422,
        )
    return str(value)


def _expand(value: str, payload: dict) -> str:
    def replace(match):
        return _field_text(payload, match.group(1))

    expanded = _TOKEN_RE.sub(replace, value)
    if '{{' in expanded or '}}' in expanded:
        raise KeptWebhookError(
            'invalid_placeholder',
            'Kept placeholder syntax is malformed',
            422,
        )
    return expanded


def bind_template(template: LabelDoc, payload: dict) -> LabelDoc:
    bound = copy.deepcopy(template)
    for block in bound.blocks:
        if isinstance(block, TextBlock):
            block.text = _expand(block.text, payload)
        elif isinstance(block, ImageBlock):
            block.src = _expand(block.src, payload)
    bound.copies = payload['copies']
    return LabelDoc.from_json(bound.to_json())


def parse_payload(raw_body: bytes) -> dict:
    try:
        raw = json.loads(raw_body.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise KeptWebhookError(
            'invalid_json', 'Request body must be valid UTF-8 JSON') from None
    return validate_payload(raw)

