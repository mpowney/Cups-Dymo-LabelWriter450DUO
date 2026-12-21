"""The designer page and its static assets (Alpine is vendored; no external URLs)."""

import re
from pathlib import Path

import pytest

from cups_dymo_label_printer import web_app

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ('/static/vendor/alpine.min.js', '/static/app.js', '/static/app.css')


@pytest.fixture
def client():
    web_app.app.config['TESTING'] = True
    return web_app.app.test_client()


def test_index_references_the_vendored_assets(client):
    html = client.get('/').get_data(as_text=True)
    for asset in ASSETS:
        assert asset in html


@pytest.mark.parametrize('asset', ASSETS)
def test_each_asset_is_served(client, asset):
    response = client.get(asset)
    assert response.status_code == 200
    assert len(response.data) > 100


def test_page_has_no_external_script_or_stylesheet(client):
    html = client.get('/').get_data(as_text=True)
    urls = re.findall(r'(?:src|href)\s*=\s*["\'](https?:)?//', html)
    assert urls == []
    assert 'http://' not in html and 'https://' not in html


def test_alpine_is_the_pinned_release(client):
    js = client.get('/static/vendor/alpine.min.js').get_data(as_text=True)
    assert '3.14.1' in js
    assert (ROOT / 'cups_dymo_label_printer/static/vendor/LICENSE').is_file()


def test_page_controls_are_labelled(client):
    html = client.get('/').get_data(as_text=True)
    for hook in ('data-testid="name"', 'data-testid="stock"', 'data-testid="copies"',
                 'data-testid="save"', 'data-testid="print"', 'data-testid="history"'):
        assert hook in html


def test_kept_template_controls_and_saved_id_action_are_present(client):
    html = client.get('/').get_data(as_text=True)
    assert 'data-testid="add-kept-qr"' in html
    assert 'data-testid="kept-template-help"' in html
    assert 'spot_path' in html
    assert 'data-testid="h-copy-id"' in html
    assert "copyLabelId(l.id)" in html
    assert "this.addImage('qr:{{label_url}}')" in (
        ROOT / 'cups_dymo_label_printer/static/app.js').read_text()


def test_tape_box_width_placeholder_describes_natural_sizing():
    js = (ROOT / 'cups_dymo_label_printer/static/app.js').read_text()
    html = (ROOT / 'cups_dymo_label_printer/templates/index.html').read_text()

    assert "printer === 'dymo-tape'" in js
    assert "'auto (text width)'" in js
    assert ':placeholder="boxWidthPlaceholder()"' in html


def test_page_has_four_ordered_tabs_and_job_controls(client):
    html = client.get('/').get_data(as_text=True)
    designer = html.index('data-testid="tab-designer"')
    saved = html.index('data-testid="tab-saved"')
    queues = html.index('data-testid="tab-queues"')
    webhooks = html.index('data-testid="tab-webhooks"')

    assert designer < saved < queues < webhooks
    assert 'data-testid="queues-refresh"' in html
    assert 'data-testid="queue-clear"' in html
    assert ':disabled="queues.busy"' in html
    assert '@click="flushQueue(queue)"' in html
    assert '>Flush jobs</button>' in html
    assert 'data-testid="webhooks-refresh"' in html
    assert 'data-testid="webhook-jobs"' in html
    assert 'x-text="webhookStatus(job)"' in html
    assert ":class=\"job.success ? 'success' : 'error'\"" in html
    assert 'x-text="job.message"' in html
    assert all(panel in html for panel in (
        'panel-designer', 'panel-saved', 'panel-queues', 'panel-webhooks',
    ))


def test_app_js_flushes_pending_jobs_without_canceling_them():
    js = (ROOT / 'cups_dymo_label_printer/static/app.js').read_text()

    assert "encodeURIComponent(queueName) + '/flush'" in js
    assert "jsonRequest('POST')" in js
    assert "'/jobs'," not in js
    assert 'if (this.queues.busy) { return; }' in js
    assert "Restart CUPS and the label server" in js


def test_startup_exports_cups_pid_to_web_app():
    setup = (ROOT / 'setup.sh').read_text()

    assert 'CUPSD_PID="$CUPSD_PID" python3' in setup


def test_app_js_guards_every_local_storage_access():
    js = (ROOT / 'cups_dymo_label_printer/static/app.js').read_text()
    uses = [m.start() for m in re.finditer(r'localStorage', js)]
    assert uses
    for pos in uses:
        before = js[:pos]
        assert before.rfind('try {') > before.rfind('} catch'), pos


def test_app_js_surfaces_driver_queue_alerts():
    js = (ROOT / 'cups_dymo_label_printer/static/app.js').read_text()

    assert 'var alerts = s.alerts || [];' in js
    assert 'detail: alert.message' in js


def test_legacy_web_app_directory_is_gone():
    assert not (ROOT / 'web_app').exists()


def test_no_native_dialogs_and_text_inputs_are_capped(client):
    js = (ROOT / 'cups_dymo_label_printer/static/app.js').read_text()
    assert 'confirm(' not in js.replace('askConfirm(', '').replace('.confirm', '')
    assert 'alert(' not in js
    html = client.get('/').get_data(as_text=True)
    assert html.count('maxlength="2000"') == 2
    assert 'role="alertdialog"' in html
