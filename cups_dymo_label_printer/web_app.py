"""
Flask web application for Dymo label printing.

Provides a web interface for designing and printing labels.
"""

from collections import OrderedDict
from datetime import datetime, timezone
from io import BytesIO
import base64
import hashlib
import logging
import os
import threading
from typing import Optional
from uuid import uuid4

from flask import Flask, Response, g, render_template, request, jsonify, send_file

from .config import LABEL_SIZES
from . import fonts, images
from .document import LabelDoc, TextBlock, ImageBlock, canvas_mm, content_key, from_flat
from .kept_delivery_store import DeliveryStoreError, KeptDeliveryStore
from .kept_webhook import (
    MAX_BODY_BYTES,
    KeptWebhookError,
    bind_template,
    config_from_env,
    parse_payload,
    verify_signature,
)
from .label_generator import render
from .printer_service import PrinterService
from .store import DEFAULT_SORT, LabelNotFound, LabelStore, StoreError, doc_of, flat_fields


UPLOAD_OVERHEAD_BYTES = 64 * 1024  # multipart framing on top of the file itself

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = images.max_upload_bytes() + UPLOAD_OVERHEAD_BYTES
printer_service = PrinterService()
_MEMORY_FILE = os.getenv('LABEL_MEMORY_FILE', 'saved_labels.json')
store = LabelStore(_MEMORY_FILE)
delivery_store = KeptDeliveryStore()
_LOG_LEVEL = os.getenv('LOG_LEVEL', 'INFO').upper()
logging.basicConfig(
    level=getattr(logging, _LOG_LEVEL, logging.INFO),
    format='%(asctime)s %(levelname)s %(name)s %(message)s',
)
logging.getLogger('cups_dymo_label_printer').setLevel(
    getattr(logging, _LOG_LEVEL, logging.INFO))
log = logging.getLogger(__name__)
THUMBNAIL_DPI = 100
HISTORY_WARNING = 'Printed, but the label history could not be updated'


@app.before_request
def _start_print_trace():
    if (request.path == '/print' or request.path.endswith('/print')
            or request.path == '/webhooks/kept/label'):
        g.print_trace_id = uuid4().hex[:12]
        g.request_received_at = datetime.now(timezone.utc).isoformat(
            timespec='milliseconds').replace('+00:00', 'Z')
        log.info(
            'print request: received trace=%s path=%s content_length=%s',
            g.print_trace_id, request.path, request.content_length,
        )


@app.after_request
def _finish_print_trace(response):
    trace_id = getattr(g, 'print_trace_id', None)
    if trace_id:
        if request.path == '/webhooks/kept/label':
            body = response.get_json(silent=True) or {}
            completed_at = datetime.now(timezone.utc).isoformat(
                timespec='milliseconds').replace('+00:00', 'Z')
            try:
                delivery_store.record_job({
                    'id': trace_id,
                    'delivery': request.headers.get('Kept-Delivery'),
                    'event': request.headers.get('Kept-Event'),
                    'kind': getattr(g, 'webhook_kind', None),
                    'name': getattr(g, 'webhook_name', None),
                    'http_status': response.status_code,
                    'success': response.status_code < 400
                    and body.get('success') is not False,
                    'error': body.get('error'),
                    'message': body.get('message') or body.get('warning')
                    or getattr(g, 'webhook_error_message', None)
                    or (body.get('error') if body.get('success') is False
                        else None),
                    'job_id': body.get('job_id'),
                    'replayed': body.get('replayed', False),
                    'test': body.get('test', False),
                    'created_at': g.request_received_at,
                    'completed_at': completed_at,
                })
            except DeliveryStoreError:
                log.exception(
                    'Kept webhook trace=%s result could not be recorded',
                    trace_id,
                )
        response.headers['X-Print-Trace-ID'] = trace_id
        log.info(
            'print request: completed trace=%s status=%s',
            trace_id, response.status_code,
        )
    return response


@app.route('/')
def index():
    """Render the main label design page."""
    return render_template('index.html', label_sizes=LABEL_SIZES)


@app.errorhandler(413)
def _too_large(_error):
    return jsonify({'success': False, 'error': 'Upload is too large'}), 413


def _doc_from_request(data: dict, default_text: str = '') -> LabelDoc:
    """Build a document from a doc payload (``{doc}`` or bare) or a v1 flat payload."""
    if not isinstance(data, dict):
        raise ValueError('Request body must be a JSON object')
    raw = data.get('doc', data if 'blocks' in data else None)
    if raw is not None:
        return LabelDoc.from_json(raw)
    return from_flat({**data, 'text': data.get('text', default_text)})


def _png_data_url(image) -> str:
    buffered = BytesIO()
    image.save(buffered, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(buffered.getvalue()).decode('utf-8')


def _has_content(doc: LabelDoc) -> bool:
    return any(
        isinstance(b, ImageBlock) or (isinstance(b, TextBlock) and b.text.strip())
        for b in doc.blocks
    )


@app.route('/fonts', methods=['GET'])
def list_fonts():
    """List the curated font families found on this host."""
    return jsonify(fonts.list_fonts())


@app.route('/icons', methods=['GET'])
def list_icons():
    """List the built-in icons."""
    return jsonify(images.list_icons())


@app.route('/images', methods=['POST'])
def upload_image():
    """Store an uploaded PNG, JPEG or SVG; returns its reference."""
    upload = request.files.get('file')
    if upload is None:
        return jsonify({'success': False, 'error': 'No file provided'}), 400
    try:
        ref = images.store_upload(upload.read(), upload.filename or '')
    except images.ImageTooLarge as e:
        return jsonify({'success': False, 'error': str(e)}), 413
    except images.UnsupportedImage as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    return jsonify({'success': True, 'ref': ref})


@app.route('/images/<name>', methods=['GET'])
def get_image(name: str):
    """Serve a stored upload."""
    try:
        path = images.upload_path(name)
    except images.ImageMissing:
        return jsonify({'success': False, 'error': 'Image not found'}), 404
    mimetype = {'png': 'image/png', 'jpg': 'image/jpeg', 'svg': 'image/svg+xml'}[name.rsplit('.', 1)[1]]
    response = send_file(path, mimetype=mimetype)
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Content-Security-Policy'] = (
        "default-src 'none'; style-src 'unsafe-inline'; sandbox")
    if mimetype == 'image/svg+xml':
        response.headers['Content-Disposition'] = 'attachment'
    return response


@app.route('/render', methods=['POST'])
def render_label():
    """Render a label document; returns the PNG plus per-block layout results."""
    try:
        doc = _doc_from_request(request.get_json(silent=True) or {})
        result = render(doc)
        width_mm, height_mm = canvas_mm(doc)
        keys = ('id', 'bbox_mm', 'overflow', 'font_substituted', 'missing')
        return jsonify({
            'success': True,
            'image': _png_data_url(result.image),
            'width_mm': width_mm,
            'height_mm': height_mm,
            'blocks': [{k: b[k] for k in keys} for b in result.blocks],
        })
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': f'Unexpected error: {str(e)}'}), 500


@app.route('/preview', methods=['POST'])
def preview():
    """
    Compatibility alias: preview a label from the old flat payload (or a doc).

    Returns the image data URL that can be directly used in an <img> src attribute.
    """
    try:
        doc = _doc_from_request(request.json, default_text='Sample Text')
        return jsonify({'success': True, 'image': _png_data_url(render(doc).image)})
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': f'Unexpected error: {str(e)}'}), 500


def _render_for_print(doc: LabelDoc):
    """Render ``doc`` for the printer; ValueError (a 400) if it has nothing to print."""
    trace_id = getattr(g, 'print_trace_id', '-')
    if not _has_content(doc):
        log.warning('print trace=%s render: rejected empty document', trace_id)
        raise ValueError('No text provided')
    log.info(
        'print trace=%s render: starting stock=%s orientation=%s blocks=%s',
        trace_id, doc.label_size, doc.orientation, len(doc.blocks),
    )
    result = render(doc)
    for block in result.blocks:
        if block['missing']:
            log.warning(
                'print trace=%s render: missing image block=%s', trace_id, block['id'])
            raise ValueError(f"Image missing for block {block['id']}")
    log.info(
        'print trace=%s render: complete image=%sx%s mode=%s',
        trace_id, result.image.width, result.image.height, result.image.mode,
    )
    return result


def _print_and_record(doc: LabelDoc, label_id: Optional[str], result, saved=None):
    """Print an already-rendered ``doc`` and bump its history entry (R16).

    A history failure after CUPS accepted the job is not a print failure: the
    response still succeeds, with a ``warning`` and the last known entry.
    """
    trace_id = getattr(g, 'print_trace_id', '-')
    log.info(
        'print trace=%s cups: starting stock=%s copies=%s',
        trace_id, doc.label_size, doc.copies,
    )
    job_id = printer_service.print_image(result.image, doc.label_size, doc.copies, 'Label')
    log.info('print trace=%s cups: accepted job_id=%s', trace_id, job_id)
    body = {
        'success': True,
        'message': f'Print job {job_id} submitted successfully',
        'job_id': job_id,
    }
    try:
        body['label'] = store.record_print(doc, label_id)
        log.info('print trace=%s history: updated label=%s', trace_id, body['label']['id'])
    except Exception:  # the job is printed; any history error is only a warning
        log.exception(
            'print trace=%s cups job %s submitted but history not updated', trace_id, job_id)
        body['label'] = saved
        body['warning'] = HISTORY_WARNING
    return jsonify(body)


@app.route('/print', methods=['POST'])
def print_label():
    """Print a document (``{doc, id?, copies}``) or the old flat payload.

    With ``id`` the design is saved over that entry first; if that save fails
    nothing is printed (R16).
    """
    try:
        data = request.json
        doc = _doc_from_request(data)
        doc.copies = int(data.get('copies', doc.copies))
        label_id = data.get('id') or None

        result = _render_for_print(doc)

        saved = None
        if label_id is not None:
            try:
                saved = store.update(str(label_id), doc)
                log.info(
                    'print trace=%s history: saved label=%s before print',
                    g.print_trace_id, saved['id'],
                )
            except LabelNotFound:
                log.warning('print trace=%s label %s not found', g.print_trace_id, label_id)
                return jsonify({'success': False, 'error': 'Label not found'}), 404
            except StoreError as e:
                log.exception('print trace=%s pre-print save failed', g.print_trace_id)
                return jsonify({'success': False, 'error': str(e)}), 500
            label_id = saved['id']

        return _print_and_record(doc, label_id, result, saved)

    except ValueError as e:
        log.warning(
            'print trace=%s validation failed: %s',
            getattr(g, 'print_trace_id', '-'), e,
        )
        return jsonify({'success': False, 'error': str(e)}), 400
    except RuntimeError as e:
        log.error(
            'print trace=%s CUPS submission failed: %s',
            getattr(g, 'print_trace_id', '-'), e,
        )
        return jsonify({'success': False, 'error': str(e)}), 500
    except Exception as e:
        log.exception('print trace=%s unexpected failure', getattr(g, 'print_trace_id', '-'))
        return jsonify({'success': False, 'error': f'Unexpected error: {str(e)}'}), 500


def _webhook_failure(error: KeptWebhookError):
    log.warning(
        'Kept webhook trace=%s rejected code=%s detail=%s',
        getattr(g, 'print_trace_id', '-'), error.code, error,
    )
    return jsonify({
        'success': False,
        'error': error.code,
        'message': str(error),
    }), error.status


def _kept_template_id(config, kind: str) -> str:
    label_id = config.template_ids[kind]
    if not label_id:
        raise KeptWebhookError(
            'template_not_configured',
            f'No saved label is configured for kind {kind}',
            503,
        )
    return label_id


@app.route('/webhooks/kept/label', methods=['POST'])
def kept_label_webhook():
    """Receive, authenticate and print Kept's signed ``label.print`` event."""
    if (request.content_length or 0) > MAX_BODY_BYTES:
        return _webhook_failure(KeptWebhookError(
            'invalid_body', 'Request body is too large', 413))
    raw_body = request.get_data(cache=True)
    if not raw_body or len(raw_body) > MAX_BODY_BYTES:
        return _webhook_failure(KeptWebhookError(
            'invalid_body', 'Request body is missing or too large', 413))
    if request.mimetype != 'application/json':
        return _webhook_failure(KeptWebhookError(
            'invalid_content_type', 'Content-Type must be application/json', 415))
    if request.headers.get('Kept-Event') != 'label.print':
        return _webhook_failure(KeptWebhookError(
            'invalid_event', 'Kept-Event must be label.print', 400))
    delivery = (request.headers.get('Kept-Delivery') or '').strip()
    if not delivery or len(delivery) > 200:
        return _webhook_failure(KeptWebhookError(
            'invalid_delivery', 'Kept-Delivery is missing or invalid', 400))

    try:
        config = config_from_env()
        verify_signature(
            config.secret, request.headers.get('Kept-Signature'), raw_body)
        payload = parse_payload(raw_body)
        g.webhook_kind = payload['kind']
        g.webhook_name = payload['name']
        test_header = request.headers.get('Kept-Test')
        if test_header not in (None, 'true'):
            raise KeptWebhookError(
                'invalid_test_header', 'Kept-Test header is invalid', 400)
        if payload['test'] != (test_header == 'true'):
            raise KeptWebhookError(
                'invalid_test_header',
                'Kept-Test header does not match the payload',
                400,
            )
        template_id = _kept_template_id(config, payload['kind'])
    except KeptWebhookError as error:
        return _webhook_failure(error)

    body_hash = KeptDeliveryStore.body_hash(raw_body)
    now = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace(
        '+00:00', 'Z')
    with delivery_store.lock:
        try:
            saved = store.get(template_id)
            doc = bind_template(doc_of(saved), payload)
            result = _render_for_print(doc)
        except LabelNotFound:
            return _webhook_failure(KeptWebhookError(
                'template_not_found', 'Configured saved label was not found', 503))
        except KeptWebhookError as error:
            return _webhook_failure(error)
        except ValueError as error:
            log.warning(
                'Kept webhook trace=%s template validation failed: %s',
                g.print_trace_id, error,
            )
            return _webhook_failure(KeptWebhookError(
                'template_invalid', 'Configured saved label cannot be rendered', 503))

        if payload['test']:
            return jsonify({
                'success': True,
                'test': True,
                'printed': False,
                'template_id': template_id,
            })

        try:
            previous = delivery_store.claim(delivery, body_hash, now)
        except ValueError:
            return _webhook_failure(KeptWebhookError(
                'delivery_conflict',
                'Kept-Delivery was reused with another body',
                409,
            ))
        except DeliveryStoreError:
            log.exception('Kept webhook trace=%s delivery claim failed',
                          g.print_trace_id)
            return jsonify({'success': False, 'error': 'delivery_store_failed'}), 503
        if previous is not None:
            return jsonify({
                'success': True,
                'replayed': True,
                'delivery': delivery,
                'job_id': previous['job_id'],
            })

        try:
            response = _print_and_record(doc, template_id, result, saved)
            response_body = response.get_json()
            job_id = int(response_body['job_id'])
        except RuntimeError as error:
            delivery_store.abandon(delivery)
            g.webhook_error_message = str(error)
            log.error(
                'Kept webhook trace=%s CUPS submission failed: %s',
                g.print_trace_id, error,
            )
            return jsonify({'success': False, 'error': 'printer_failed'}), 503
        except DeliveryStoreError:
            log.exception('Kept webhook trace=%s delivery ledger failed',
                          g.print_trace_id)
            return jsonify({'success': False, 'error': 'delivery_store_failed'}), 503

        try:
            completed_at = datetime.now(timezone.utc).isoformat(
                timespec='milliseconds').replace('+00:00', 'Z')
            delivery_store.complete(delivery, job_id, completed_at)
        except DeliveryStoreError:
            log.exception(
                'Kept webhook trace=%s CUPS job %s accepted but delivery not completed',
                g.print_trace_id, job_id,
            )
            response_body['warning'] = 'Printed, but the webhook delivery could not be recorded'
            return jsonify(response_body), 200
        return jsonify(response_body), 200


@app.route('/status', methods=['GET'])
def printer_status():
    """Get the current printer status."""
    status = printer_service.get_printer_status()
    return jsonify(status)


@app.route('/webhook-jobs', methods=['GET'])
def list_webhook_jobs():
    """List received Kept webhook jobs, most recent first."""
    try:
        return jsonify({
            'success': True,
            'jobs': delivery_store.list_jobs(),
        })
    except DeliveryStoreError as error:
        log.exception('Could not load Kept webhook jobs')
        return jsonify({
            'success': False,
            'error': 'webhook_jobs_failed',
            'message': str(error),
        }), 503


def _with_flat_fields(labels: list) -> list:
    return [{**label, **flat_fields(label)} for label in labels]


@app.route('/memory', methods=['GET', 'DELETE'])
def memory():
    """Compatibility alias of ``/labels``: v2 labels plus the flat v1 fields (R13)."""
    if request.method == 'DELETE':
        try:
            store.delete(_ids_from_request())
        except ValueError as e:
            return _fail(str(e), 400)
        except StoreError as e:
            return _fail(str(e), 500)
        return jsonify({'success': True, 'remaining': _with_flat_fields(store.list())})
    return jsonify(_with_flat_fields(store.list()))


def _fail(error: str, status: int):
    return jsonify({'success': False, 'error': error}), status


def _label_route(handler):
    """Map store/validation errors of a ``/labels`` handler to 404 / 400 / 500."""
    def wrapped(*args, **kwargs):
        try:
            return handler(*args, **kwargs)
        except LabelNotFound:
            log.warning('request trace=%s label not found', getattr(g, 'print_trace_id', '-'))
            return _fail('Label not found', 404)
        except StoreError as e:
            log.exception('request trace=%s history operation failed', getattr(g, 'print_trace_id', '-'))
            return _fail(str(e), 500)
        except ValueError as e:
            log.warning(
                'request trace=%s validation failed: %s',
                getattr(g, 'print_trace_id', '-'), e,
            )
            return _fail(str(e), 400)
        except RuntimeError as e:  # CUPS
            log.error(
                'request trace=%s CUPS operation failed: %s',
                getattr(g, 'print_trace_id', '-'), e,
            )
            return _fail(str(e), 500)
        except Exception as e:
            log.exception('request trace=%s unexpected failure', getattr(g, 'print_trace_id', '-'))
            return _fail(f'Unexpected error: {str(e)}', 500)
    wrapped.__name__ = handler.__name__
    return wrapped


def _request_doc() -> LabelDoc:
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValueError('Request body must be a JSON object')
    return LabelDoc.from_json(data.get('doc', data))


def _json_object() -> dict:
    """The request's JSON body as an object; no body is ``{}``, anything else a 400."""
    data = request.get_json(silent=True)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError('Request body must be a JSON object')
    return data


def _ids_from_request() -> list:
    ids = _json_object().get('ids', [])
    if not isinstance(ids, list):
        raise ValueError('ids must be a list')
    return [str(i) for i in ids]


@app.route('/queues', methods=['GET'])
@_label_route
def list_queues():
    """List every CUPS queue and its active jobs."""
    return jsonify({'success': True, 'queues': printer_service.get_queues()})


@app.route('/queues/<path:queue_name>/jobs', methods=['DELETE'])
@_label_route
def clear_queue_jobs(queue_name: str):
    """Cancel every active job in a CUPS queue."""
    canceled = printer_service.clear_queue(queue_name)
    return jsonify({'success': True, 'queue': queue_name, 'canceled': canceled})


@app.route('/queues/<path:queue_name>/flush', methods=['POST'])
@_label_route
def flush_queue_jobs(queue_name: str):
    """Restart CUPS through the container supervisor to flush pending jobs."""
    flushed = printer_service.flush_queue(queue_name)
    return jsonify({
        'success': True,
        'queue': queue_name,
        'flushed': flushed,
        'restarting': True,
    }), 202


@app.route('/labels', methods=['GET'])
@_label_route
def list_labels():
    """Saved labels: ``q`` searches name + text, ``sort``, ``starred`` filters (R13, R15)."""
    starred = request.args.get('starred', '').lower() in ('1', 'true', 'yes')
    labels = store.list(q=request.args.get('q'),
                        sort=request.args.get('sort') or DEFAULT_SORT,
                        starred_only=starred)
    return jsonify({'success': True, 'labels': labels})


@app.route('/labels', methods=['POST'])
@_label_route
def create_label():
    return jsonify({'success': True, 'label': store.create(_request_doc())}), 201


@app.route('/labels', methods=['DELETE'])
@_label_route
def delete_labels():
    return jsonify({'success': True, 'deleted': store.delete(_ids_from_request())})


@app.route('/labels/<label_id>', methods=['GET'])
@_label_route
def get_label(label_id: str):
    return jsonify({'success': True, 'label': store.get(label_id)})


@app.route('/labels/<label_id>', methods=['PUT'])
@_label_route
def update_label(label_id: str):
    """Save over an entry in place, name included (R14, R25)."""
    return jsonify({'success': True, 'label': store.update(label_id, _request_doc())})


@app.route('/labels/<label_id>', methods=['DELETE'])
@_label_route
def delete_label(label_id: str):
    if not store.delete([label_id]):
        raise LabelNotFound(label_id)
    return jsonify({'success': True})


@app.route('/labels/<label_id>/duplicate', methods=['POST'])
@_label_route
def duplicate_label(label_id: str):
    return jsonify({'success': True, 'label': store.duplicate(label_id)}), 201


@app.route('/labels/<label_id>/star', methods=['PUT'])
@_label_route
def star_label(label_id: str):
    starred = _json_object().get('starred')
    if not isinstance(starred, bool):
        raise ValueError('starred must be a boolean')
    return jsonify({'success': True, 'label': store.set_star(label_id, starred)})


@app.route('/labels/<label_id>/print', methods=['POST'])
@_label_route
def reprint_label(label_id: str):
    """Re-print a saved label as stored (optionally with other ``copies``) and bump it."""
    saved = store.get(label_id)
    doc = doc_of(saved)
    data = _json_object()
    try:
        doc.copies = int(data.get('copies', doc.copies))
    except (TypeError, ValueError):
        raise ValueError('copies must be an integer') from None
    return _print_and_record(doc, label_id, _render_for_print(doc), saved)


@app.route('/labels/<label_id>/thumbnail.png', methods=['GET'])
@_label_route
def label_thumbnail(label_id: str):
    """The renderer's output at 100 DPI; a missing image is simply absent (R13).

    ``?v=`` marks a versioned URL, cached for good; otherwise the client
    revalidates with an ETag of (id, updated_at, content key) - the content key
    guards two edits within one timestamp tick. Renders are memoised on the same key.
    """
    label = store.get(label_id)
    doc = doc_of(label)
    key = (label['id'], label['updated_at'], content_key(doc))
    etag = hashlib.sha256('\0'.join(map(str, key)).encode()).hexdigest()[:32]
    if 'v' not in request.args and request.if_none_match.contains(etag):
        response = Response(status=304)
    else:
        response = Response(_thumbnail_png(key, doc), mimetype='image/png')
    response.set_etag(etag)
    response.headers['Cache-Control'] = (
        'public, max-age=31536000, immutable' if 'v' in request.args else 'no-cache')
    return response


_THUMBNAILS: 'OrderedDict[tuple, bytes]' = OrderedDict()
_THUMBNAILS_LOCK = threading.Lock()
THUMBNAIL_CACHE_SIZE = 128


def _thumbnail_png(key: tuple, doc: LabelDoc) -> bytes:
    """LRU (``THUMBNAIL_CACHE_SIZE`` entries) of rendered thumbnail PNGs."""
    with _THUMBNAILS_LOCK:
        if key in _THUMBNAILS:
            _THUMBNAILS.move_to_end(key)
            return _THUMBNAILS[key]
    buffered = BytesIO()
    render(doc, dpi=THUMBNAIL_DPI).image.save(buffered, format='PNG')
    png = buffered.getvalue()
    with _THUMBNAILS_LOCK:
        _THUMBNAILS[key] = png
        while len(_THUMBNAILS) > THUMBNAIL_CACHE_SIZE:
            _THUMBNAILS.popitem(last=False)
    return png


def run_app(host: str = '0.0.0.0', port: int = 5000, debug: bool = False):
    """
    Run the Flask application.
    
    Args:
        host: Host address to bind to
        port: Port number to listen on
        debug: Enable debug mode
    """
    app.run(host=host, port=port, debug=debug)


if __name__ == '__main__':
    run_app()
