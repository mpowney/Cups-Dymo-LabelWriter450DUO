import hashlib
import hmac
import importlib
import json
import os
import time

import pytest

from cups_dymo_label_printer.document import ImageBlock, LabelDoc, TextBlock
from cups_dymo_label_printer.kept_delivery_store import KeptDeliveryStore
from cups_dymo_label_printer.kept_webhook import (
    KeptWebhookError,
    bind_template,
    parse_payload,
    validate_payload,
    verify_signature,
)


SECRET = 'whsec_test'


def payload(kind='thing', **overrides):
    common = {
        'event': 'label.print',
        'kind': kind,
        'id': 'thing-123',
        'short_code': 'K7D2QX',
        'label_url': 'https://kept.example/l/K7D2QX',
        'url': 'https://kept.example/t/K7D2QX',
        'own_codes': ['G-03'],
        'name': 'Cordless drill',
        'path': ['Home', 'Garage', 'Shelf 2'],
        'location': {'id': 'location-123', 'name': 'Home'},
        'copies': 2,
        'params': {'printer': 'garage'},
        'sent_at': '2026-12-02T09:30:00.000Z',
        'test': False,
    }
    if kind == 'place':
        common['details'] = {
            'place_kind': 'shelf', 'children': 2, 'things': 14,
        }
    else:
        common['quantity'] = 1
        common['details'] = {
            'type': 'Power tool',
            'brand': 'ExampleBrand',
            'model': 'X200',
            'serial': 'SN-0000',
            'lifecycle': 'in_use',
            'condition': 'good',
            'container': kind == 'container',
            'tags': ['tools', 'garage'],
            'purchase': {'purchased_on': '2026-01-15'},
        }
        if kind == 'container':
            common['details']['contents'] = 12
    common.update(overrides)
    return common


def raw_payload(value=None):
    return json.dumps(
        payload() if value is None else value,
        separators=(',', ':'),
    ).encode()


def signature(raw, timestamp=None):
    timestamp = int(time.time()) if timestamp is None else timestamp
    digest = hmac.new(
        SECRET.encode(),
        str(timestamp).encode() + b'.' + raw,
        hashlib.sha256,
    ).hexdigest()
    return f't={timestamp},v1={digest}'


def headers(raw, delivery='evt_123', test=False):
    result = {
        'Content-Type': 'application/json',
        'Kept-Event': 'label.print',
        'Kept-Delivery': delivery,
        'Kept-Signature': signature(raw),
    }
    if test:
        result['Kept-Test'] = 'true'
    return result


def test_signature_verifies_the_exact_raw_body():
    raw = raw_payload()
    timestamp = int(time.time())
    verify_signature(SECRET, signature(raw, timestamp), raw, timestamp)

    with pytest.raises(KeptWebhookError, match='invalid'):
        verify_signature(SECRET, signature(raw, timestamp), raw + b' ', timestamp)


def test_signature_rejects_stale_and_malformed_values():
    raw = raw_payload()
    with pytest.raises(KeptWebhookError, match='stale'):
        verify_signature(SECRET, signature(raw, 1), raw, 1 + 301)
    with pytest.raises(KeptWebhookError, match='malformed'):
        verify_signature(SECRET, 't=x,v1=nope', raw)


def test_payload_parser_accepts_all_documented_kinds():
    for kind in ('thing', 'container', 'place'):
        assert validate_payload(payload(kind))['kind'] == kind


@pytest.mark.parametrize('change,match', [
    ({'copies': 0}, 'at least 1'),
    ({'copies': 100}, 'not exceed'),
    ({'event': 'something.else'}, 'event'),
    ({'unexpected': True}, 'shape'),
])
def test_payload_parser_rejects_invalid_shapes(change, match):
    value = payload()
    value.update(change)
    with pytest.raises(KeptWebhookError, match=match):
        validate_payload(value)


def test_payload_parser_rejects_invalid_json():
    with pytest.raises(KeptWebhookError, match='UTF-8 JSON'):
        parse_payload(b'not json')


def test_bind_template_expands_text_lists_nulls_and_qr():
    template = LabelDoc.from_json({
        'label_size': '11354',
        'copies': 99,
        'blocks': [
            {
                'type': 'text',
                'text': '{{name}}\n{{path}} / {{details.brand}}\n{{short_code}}',
            },
            {'type': 'text', 'text': '{{details.model}}\n{{own_codes}}'},
            {'type': 'image', 'src': 'qr:{{label_url}}', 'width_mm': 20},
        ],
    })
    value = payload(short_code='S04184')
    value['details']['model'] = None
    bound = bind_template(template, value)

    assert isinstance(bound.blocks[0], TextBlock)
    assert bound.blocks[0].text == (
        'Cordless drill\nHome / Garage / Shelf 2 / ExampleBrand\nS04-184')
    assert bound.blocks[1].text == '\nG-03'
    assert isinstance(bound.blocks[2], ImageBlock)
    assert bound.blocks[2].src == 'qr:https://kept.example/l/K7D2QX'
    assert bound.copies == 2
    assert template.blocks[0].text.startswith('{{name}}')


def test_bind_template_extracts_room_and_spot_path_from_place_path():
    template = LabelDoc.from_json({
        'blocks': [{
            'type': 'text',
            'text': '{{room}}\n{{spot_path}}',
        }],
    })

    assert bind_template(
        template, payload(path=['Home', 'Garage', 'Shelf 2'])
    ).blocks[0].text == 'Garage\nShelf 2'
    assert bind_template(
        template, payload(path=['Home', 'Garage', 'Shelf 2', 'Bin 4'])
    ).blocks[0].text == 'Garage\nShelf 2 / Bin 4'
    assert bind_template(
        template, payload(path=['Home', 'Garage'])
    ).blocks[0].text == 'Garage\n'
    assert bind_template(
        template, payload(path=['Home'])
    ).blocks[0].text == '\n'


@pytest.mark.parametrize('value,placeholder', [
    (payload(details={**payload()['details'], 'purchase': None}),
     'details.purchase.purchased_on'),
    (payload('place'), 'details.brand'),
])
def test_bind_template_renders_unavailable_known_fields_as_blank(
        value, placeholder):
    template = LabelDoc.from_json({
        'blocks': [{
            'type': 'text',
            'text': f'before{{{{{placeholder}}}}}after',
        }],
    })

    bound = bind_template(template, value)

    assert bound.blocks[0].text == 'beforeafter'


def test_bind_template_rejects_unknown_placeholders():
    template = LabelDoc.from_json({
        'blocks': [{'type': 'text', 'text': '{{secret}}'}],
    })
    with pytest.raises(KeptWebhookError, match='Unknown Kept placeholder'):
        bind_template(template, payload())


def test_delivery_ledger_prunes_old_records(monkeypatch, tmp_path):
    monkeypatch.setenv('KEPT_WEBHOOK_DELIVERY_RETENTION', '2')
    store = KeptDeliveryStore(str(tmp_path / 'deliveries.sqlite3'))
    for number in range(3):
        delivery = f'evt_{number}'
        body_hash = str(number) * 64
        assert store.claim(
            delivery, body_hash, f'2026-12-0{number + 1}T00:00:00.000Z') is None
        store.complete(
            delivery, number, f'2026-12-0{number + 1}T00:00:01.000Z')

    assert store.claim('evt_0', '0' * 64,
                       '2026-12-20T00:00:00.000Z') is None


class _Printer:
    def __init__(self):
        self.calls = []

    def print_image(self, image, label_size, copies, job_title):
        self.calls.append((image, label_size, copies, job_title))
        return 77


def _load(monkeypatch, tmp_path):
    monkeypatch.setenv('LABEL_MEMORY_FILE', str(tmp_path / 'saved_labels.json'))
    monkeypatch.setenv('LABEL_IMAGE_DIR', str(tmp_path / 'images'))
    monkeypatch.setenv('KEPT_WEBHOOK_DELIVERY_FILE',
                       str(tmp_path / 'kept-deliveries.sqlite3'))
    monkeypatch.setenv('KEPT_WEBHOOK_SECRET', SECRET)
    import cups_dymo_label_printer.web_app as web_app
    importlib.reload(web_app)
    web_app.app.config['TESTING'] = True
    web_app.printer_service = _Printer()
    return web_app.app.test_client(), web_app


def _saved_templates(web_app):
    base = {
        'label_size': '11354',
        'blocks': [
            {'type': 'text', 'id': 'title', 'text': '{{name}}\n{{path}}'},
            {
                'type': 'image', 'id': 'qr', 'src': 'qr:{{label_url}}',
                'x_mm': 2, 'y_mm': 20, 'width_mm': 10,
            },
        ],
    }
    return {
        kind: web_app.store.create(LabelDoc.from_json({
            **base, 'name': f'{kind} template',
        }))['id']
        for kind in ('thing', 'container', 'place')
    }


def _configure(monkeypatch, templates):
    for kind, label_id in templates.items():
        monkeypatch.setenv(f'KEPT_WEBHOOK_{kind.upper()}_LABEL_ID', label_id)


def test_test_webhook_validates_and_renders_without_printing(monkeypatch, tmp_path):
    client, web_app = _load(monkeypatch, tmp_path)
    _configure(monkeypatch, _saved_templates(web_app))
    value = payload(test=True)
    raw = raw_payload(value)

    response = client.post(
        '/webhooks/kept/label', data=raw,
        headers=headers(raw, test=True),
    )

    assert response.status_code == 200
    assert response.get_json()['printed'] is False
    assert web_app.printer_service.calls == []
    assert all(label['print_count'] == 0 for label in web_app.store.list())


@pytest.mark.parametrize('kind', ['thing', 'container', 'place'])
def test_real_webhook_selects_template_for_kind(monkeypatch, tmp_path, kind):
    client, web_app = _load(monkeypatch, tmp_path)
    templates = _saved_templates(web_app)
    _configure(monkeypatch, templates)
    raw = raw_payload(payload(kind))

    response = client.post(
        '/webhooks/kept/label', data=raw, headers=headers(raw, f'evt_{kind}'))

    assert response.status_code == 200
    assert response.get_json()['job_id'] == 77
    assert web_app.printer_service.calls[0][1:] == ('11354', 2, 'Label')
    assert web_app.store.get(templates[kind])['print_count'] == 1
    other = {key: value for key, value in templates.items() if key != kind}
    assert all(web_app.store.get(label_id)['print_count'] == 0
               for label_id in other.values())


def test_duplicate_delivery_is_replayed_without_a_second_print(monkeypatch, tmp_path):
    client, web_app = _load(monkeypatch, tmp_path)
    templates = _saved_templates(web_app)
    _configure(monkeypatch, templates)
    raw = raw_payload()

    first = client.post(
        '/webhooks/kept/label', data=raw, headers=headers(raw, 'evt_same'))
    second = client.post(
        '/webhooks/kept/label', data=raw, headers=headers(raw, 'evt_same'))

    assert first.status_code == second.status_code == 200
    assert second.get_json()['replayed'] is True
    assert len(web_app.printer_service.calls) == 1


def test_same_delivery_with_different_body_is_rejected(monkeypatch, tmp_path):
    client, web_app = _load(monkeypatch, tmp_path)
    _configure(monkeypatch, _saved_templates(web_app))
    first = raw_payload()
    changed = raw_payload(payload(name='Different'))

    assert client.post(
        '/webhooks/kept/label',
        data=first,
        headers=headers(first, 'evt_conflict'),
    ).status_code == 200
    response = client.post(
        '/webhooks/kept/label',
        data=changed,
        headers=headers(changed, 'evt_conflict'),
    )

    assert response.status_code == 409
    assert len(web_app.printer_service.calls) == 1


def test_missing_or_bad_signature_never_prints(monkeypatch, tmp_path):
    client, web_app = _load(monkeypatch, tmp_path)
    _configure(monkeypatch, _saved_templates(web_app))
    raw = raw_payload()
    request_headers = headers(raw)
    request_headers.pop('Kept-Signature')

    missing = client.post(
        '/webhooks/kept/label', data=raw, headers=request_headers)
    request_headers['Kept-Signature'] = 't=1,v1=' + ('0' * 64)
    bad = client.post(
        '/webhooks/kept/label', data=raw, headers=request_headers)

    assert missing.status_code == bad.status_code == 401
    assert web_app.printer_service.calls == []


def test_missing_kind_template_fails_closed(monkeypatch, tmp_path):
    client, web_app = _load(monkeypatch, tmp_path)
    raw = raw_payload()

    response = client.post(
        '/webhooks/kept/label', data=raw, headers=headers(raw))

    assert response.status_code == 503
    assert response.get_json()['error'] == 'template_not_configured'
    assert web_app.printer_service.calls == []


def test_cups_failure_is_non_2xx_and_delivery_can_retry(monkeypatch, tmp_path):
    client, web_app = _load(monkeypatch, tmp_path)
    _configure(monkeypatch, _saved_templates(web_app))
    web_app.printer_service.print_image = lambda *_: (_ for _ in ()).throw(
        RuntimeError('printer down'))
    raw = raw_payload()

    response = client.post(
        '/webhooks/kept/label', data=raw, headers=headers(raw, 'evt_retry'))

    assert response.status_code == 503
    [job] = client.get('/webhook-jobs').get_json()['jobs']
    assert job['error'] == 'printer_failed'
    assert job['message'] == 'printer down'
    assert web_app.delivery_store.claim(
        'evt_retry',
        web_app.delivery_store.body_hash(raw),
        '2026-12-20T00:00:00.000Z',
    ) is None


def test_webhook_jobs_include_detailed_failure_and_success(
        monkeypatch, tmp_path):
    client, web_app = _load(monkeypatch, tmp_path)
    _configure(monkeypatch, _saved_templates(web_app))
    invalid = raw_payload(payload(copies=0))

    failed = client.post(
        '/webhooks/kept/label', data=invalid,
        headers=headers(invalid, 'evt_invalid'),
    )
    valid = raw_payload()
    succeeded = client.post(
        '/webhooks/kept/label', data=valid,
        headers=headers(valid, 'evt_success'),
    )

    response = client.get('/webhook-jobs')
    jobs = response.get_json()['jobs']

    assert failed.status_code == 422
    assert succeeded.status_code == 200
    assert response.status_code == 200
    assert [job['delivery'] for job in jobs] == [
        'evt_success', 'evt_invalid',
    ]
    assert jobs[0]['success'] is True
    assert jobs[0]['name'] == 'Cordless drill'
    assert jobs[0]['job_id'] == 77
    assert jobs[1]['success'] is False
    assert jobs[1]['http_status'] == 422
    assert jobs[1]['error'] == 'invalid_payload'
    assert 'at least 1' in jobs[1]['message']


def test_webhook_jobs_are_persisted_across_store_instances(
        monkeypatch, tmp_path):
    client, web_app = _load(monkeypatch, tmp_path)
    _configure(monkeypatch, _saved_templates(web_app))
    raw = raw_payload()

    client.post(
        '/webhooks/kept/label', data=raw,
        headers=headers(raw, 'evt_persisted'),
    )

    store = KeptDeliveryStore(os.environ['KEPT_WEBHOOK_DELIVERY_FILE'])
    [job] = store.list_jobs()
    assert job['delivery'] == 'evt_persisted'
    assert job['http_status'] == 200
