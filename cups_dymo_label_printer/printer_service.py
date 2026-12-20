"""
CUPS printer service module.

Handles communication with CUPS for printing labels.
"""

import logging
import os
import re
import signal
import tempfile
import threading
import time
from typing import Any, Optional
from PIL import Image
import cups

from .config import DEFAULT_PRINTER_NAME, LABEL_SIZES


log = logging.getLogger(__name__)
_MEDIA_RE = re.compile(r'w(\d+)h(\d+)')
_JOB_STATES = {
    3: 'pending',
    4: 'held',
    5: 'processing',
    6: 'stopped',
    7: 'canceled',
    8: 'aborted',
    9: 'completed',
}
_TERMINAL_JOB_STATES = {7, 8, 9}
_PRINTER_STATES = {
    3: 'idle',
    4: 'processing',
    5: 'stopped',
}
_DYMO_QUEUE_ERRORS = {
    'com.dymo.out-of-paper-error': 'Tape or labels are exhausted.',
    'com.dymo.read-error': 'CUPS cannot read the printer status.',
    'com.dymo.general-error': 'The printer reported a general error.',
    'com.dymo.head-overheat-error': 'The print head is overheated.',
    'com.dymo.slot-status-error': 'The tape or label path is blocked.',
    'com.dymo.busy-error': 'The printer is busy.',
    'com.dymo.paper-size-error': (
        'The selected stock width does not match the installed tape or labels.'
    ),
    'com.dymo.paper-size-undefine-error': (
        'The driver cannot determine the installed tape width. Check that a '
        'tape cassette is fully seated and its tape is fed correctly, then '
        'check the USB connection and printer status.'
    ),
}


def orient_for_media(image: Image.Image, label_size: str) -> Image.Image:
    """
    Rotate the rendered image 90 degrees when its aspect differs from the media's.

    The CUPS media (``wNNNhNNN``) fixes the paper orientation; a design drawn
    in the other shape is rotated here (clockwise) so it prints as previewed.
    """
    match = _MEDIA_RE.fullmatch(LABEL_SIZES[label_size]['cups'])
    media_w, media_h = int(match.group(1)), int(match.group(2))
    if (image.width > image.height) != (media_w > media_h):
        return image.transpose(Image.Transpose.ROTATE_270)
    return image


class PrinterService:
    """Service for interacting with CUPS printer."""

    def __init__(self, printer_name: str = DEFAULT_PRINTER_NAME):
        """
        Initialize the printer service.

        Args:
            printer_name: Name of the printer in CUPS
        """
        self.printer_name = printer_name
        self._connection: Optional[cups.Connection] = None
        self._job_lock = threading.Lock()
        self._job_states: dict[int, dict[str, Any]] = {}

    @property
    def connection(self) -> cups.Connection:
        """
        Get or create CUPS connection.

        Returns:
            Active CUPS connection
        """
        if self._connection is None:
            log.info('cups connection: opening connection')
            self._connection = cups.Connection()
            log.info('cups connection: ready')
        return self._connection

    def print_image(
        self,
        image: Image.Image,
        label_size: str,
        copies: int = 1,
        job_title: str = "Label"
    ) -> int:
        """
        Print a label image to the Dymo printer.

        Args:
            image: PIL Image to print
            label_size: Label size code (e.g., '11354')
            copies: Number of copies to print
            job_title: Title for the print job

        Returns:
            CUPS job ID

        Raises:
            ValueError: If label_size is not recognized
            RuntimeError: If printing fails
        """
        if label_size not in LABEL_SIZES:
            raise ValueError(f"Unknown label size: {label_size}")

        # Save image (rotated to the media's aspect) to temporary file
        oriented = orient_for_media(image, label_size)
        tmp_path = self._save_temp_image(oriented)
        log.info(
            'cups print: prepared stock=%s image=%sx%s mode=%s temp=%s',
            label_size, oriented.width, oriented.height, oriented.mode, tmp_path,
        )

        try:
            # Get print options
            options = self._get_print_options(label_size, copies)

            # Submit print jobs to the queue that owns this media type.
            printer_name = (
                self.printer_name
                if self.printer_name != DEFAULT_PRINTER_NAME
                else LABEL_SIZES[label_size]['printer']
            )
            log.info(
                'cups print: submitting queue=%s stock=%s title=%r options=%s',
                printer_name, label_size, job_title, options,
            )
            job_id = self.connection.printFile(
                printer_name,
                tmp_path,
                job_title,
                options
            )
            log.info('cups print: submitted queue=%s job_id=%s', printer_name, job_id)
            self._start_job_watcher(job_id, printer_name)

            return job_id

        except Exception as e:
            log.exception('cups print: submission failed stock=%s', label_size)
            raise RuntimeError(f"Failed to print: {str(e)}") from e

        finally:
            # Clean up temporary file
            self._cleanup_temp_file(tmp_path)

    def _save_temp_image(self, image: Image.Image) -> str:
        """
        Save image to a temporary file.

        Args:
            image: PIL Image to save

        Returns:
            Path to temporary file
        """
        with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as tmp:
            image.save(tmp.name, 'PNG')
            return tmp.name

    def _cleanup_temp_file(self, path: str) -> None:
        """
        Remove temporary file.

        Args:
            path: Path to file to remove
        """
        try:
            os.unlink(path)
            log.debug('cups print: removed temp file %s', path)
        except OSError as e:
            log.warning('cups print: could not remove temp file %s: %s', path, e)

    def _get_print_options(self, label_size: str, copies: int) -> dict[str, str]:
        """
        Get CUPS print options for the specified label.

        Args:
            label_size: Label size code
            copies: Number of copies

        Returns:
            Dictionary of CUPS print options
        """
        size_info = LABEL_SIZES[label_size]
        options = {
            'media': size_info['cups'],
            'fit-to-page': 'True',
            # portrait, no CUPS auto-rotation: the image is already oriented
            'orientation-requested': '3',
            'copies': str(copies),
        }
        if label_size.startswith('tape-'):
            options['DymoContinuousPaper'] = '1'
            options['DymoCutOptions'] = 'Cut'
        return options

    def _start_job_watcher(self, job_id: int, printer_name: str) -> None:
        """Observe CUPS processing after printFile has merely accepted the job."""
        thread = threading.Thread(
            target=self._watch_job,
            args=(job_id, printer_name),
            name=f'cups-job-{job_id}',
            daemon=True,
        )
        thread.start()

    def _watch_job(self, job_id: int, printer_name: str) -> None:
        previous: tuple = ()
        deadline = time.monotonic() + 90
        connection = cups.Connection()
        while time.monotonic() < deadline:
            try:
                attrs = connection.getJobAttributes(job_id)
                state = int(attrs.get('job-state', 0))
                summary = self._job_summary(job_id, attrs)
                marker = (state, tuple(summary['state_reasons']), summary['message'])
                with self._job_lock:
                    self._job_states[job_id] = summary
                if marker != previous:
                    level = logging.ERROR if state in (6, 7, 8) else logging.INFO
                    log.log(
                        level,
                        'cups job: job_id=%s queue=%s state=%s reasons=%s message=%r',
                        job_id, printer_name, summary['state_name'],
                        summary['state_reasons'], summary['message'],
                    )
                    previous = marker
                if state in _TERMINAL_JOB_STATES:
                    return
            except Exception as e:
                log.warning('cups job: job_id=%s queue=%s attributes unavailable: %s',
                            job_id, printer_name, e)
                try:
                    jobs = connection.getJobs(which_jobs='not-completed')
                    if job_id not in jobs:
                        log.info('cups job: job_id=%s queue=%s no longer active',
                                 job_id, printer_name)
                        return
                except Exception as query_error:
                    log.warning('cups job: job_id=%s queue=%s status query failed: %s',
                                job_id, printer_name, query_error)
            time.sleep(1)
        log.warning('cups job: job_id=%s queue=%s monitor timed out after 90s',
                    job_id, printer_name)

    @staticmethod
    def _job_summary(job_id: int, attrs: dict[str, Any]) -> dict[str, Any]:
        state = int(attrs.get('job-state', 0))
        reasons = attrs.get('job-state-reasons', [])
        if isinstance(reasons, str):
            reasons = [reasons]
        printer_uri = attrs.get('job-printer-uri', attrs.get('printer-uri', ''))
        return {
            'job_id': job_id,
            'state': state,
            'state_name': _JOB_STATES.get(state, f'unknown-{state}'),
            'state_reasons': list(reasons or []),
            'message': attrs.get('job-printer-state-message', attrs.get('job-state-message', '')),
            'printer': printer_uri,
            'queue': str(printer_uri).rstrip('/').rsplit('/', 1)[-1],
            'title': attrs.get('job-name', 'Untitled job'),
            'user': attrs.get('job-originating-user-name', ''),
            'size': attrs.get('job-k-octets', attrs.get('job-size', 0)),
            'queued_at': attrs.get('time-at-creation'),
        }

    def get_queues(self) -> list[dict[str, Any]]:
        """Return every CUPS queue with its non-completed jobs."""
        try:
            printers = self.connection.getPrinters()
            active_jobs = self.connection.getJobs(which_jobs='not-completed')
        except Exception as e:
            log.exception('cups queues: query failed')
            raise RuntimeError(f'Failed to query CUPS queues: {str(e)}') from e

        jobs = [
            self._job_summary(int(job_id), attrs)
            for job_id, attrs in active_jobs.items()
        ]
        queues = []
        for name in sorted(printers):
            attrs = printers[name]
            reasons = attrs.get('printer-state-reasons', [])
            if isinstance(reasons, str):
                reasons = [reasons]
            state = int(attrs.get('printer-state', 0))
            queues.append({
                'name': name,
                'state': state,
                'state_name': _PRINTER_STATES.get(state, f'unknown-{state}'),
                'state_message': attrs.get('printer-state-message', ''),
                'state_reasons': list(reasons or []),
                'jobs': [job for job in jobs if job['queue'] == name],
            })
        return queues

    def clear_queue(self, queue_name: str) -> list[int]:
        """Cancel all active jobs owned by one CUPS queue."""
        try:
            printers = self.connection.getPrinters()
        except Exception as e:
            log.exception('cups queue %s: discovery failed', queue_name)
            raise RuntimeError(f'Failed to query CUPS queue: {str(e)}') from e
        if queue_name not in printers:
            raise ValueError(f'Printer queue not found: {queue_name}')

        try:
            jobs = self.connection.getJobs(which_jobs='not-completed')
        except Exception as e:
            log.exception('cups queue %s: job query failed', queue_name)
            raise RuntimeError(f'Failed to query CUPS jobs: {str(e)}') from e

        canceled = []
        failures = []
        for raw_id, attrs in jobs.items():
            job = self._job_summary(int(raw_id), attrs)
            if job['queue'] != queue_name:
                continue
            try:
                self.connection.cancelJob(int(raw_id))
                canceled.append(int(raw_id))
                log.info('cups queue: canceled queue=%s job_id=%s', queue_name, raw_id)
            except Exception as e:
                log.exception(
                    'cups queue: cancel failed queue=%s job_id=%s', queue_name, raw_id)
                failures.append(f'job {raw_id}: {str(e)}')
        if failures:
            raise RuntimeError(
                'Some jobs could not be cleared: ' + '; '.join(failures))
        return canceled

    def flush_queue(self, queue_name: str) -> list[int]:
        """Restart CUPS so startup recreates its queues and releases pending jobs."""
        try:
            printers = self.connection.getPrinters()
        except Exception as e:
            log.exception('cups queue %s: discovery failed', queue_name)
            raise RuntimeError(f'Failed to query CUPS queue: {str(e)}') from e
        if queue_name not in printers:
            raise ValueError(f'Printer queue not found: {queue_name}')

        try:
            jobs = self.connection.getJobs(which_jobs='not-completed')
        except Exception as e:
            log.exception('cups queue %s: job query failed', queue_name)
            raise RuntimeError(f'Failed to query CUPS jobs: {str(e)}') from e

        pending = [
            int(raw_id)
            for raw_id, attrs in jobs.items()
            if self._job_summary(int(raw_id), attrs)['queue'] == queue_name
        ]

        try:
            cupsd_pid = int(os.environ['CUPSD_PID'])
        except (KeyError, ValueError) as e:
            raise RuntimeError(
                'Cannot restart CUPS because its process ID is unavailable'
            ) from e
        if cupsd_pid <= 1:
            raise RuntimeError('Cannot restart CUPS with an invalid process ID')

        def restart_cups():
            try:
                os.kill(cupsd_pid, signal.SIGTERM)
                log.warning(
                    'cups queue: stopped CUPS for flush queue=%s pending_jobs=%s',
                    queue_name, pending,
                )
            except ProcessLookupError:
                log.warning('cups queue: CUPS process already stopped pid=%s', cupsd_pid)
            except Exception:
                log.exception('cups queue: failed to stop CUPS pid=%s', cupsd_pid)

        timer = threading.Timer(0.5, restart_cups)
        timer.daemon = True
        timer.start()
        return pending

    def recent_job_states(self) -> list[dict[str, Any]]:
        by_id = {}
        try:
            jobs = self.connection.getJobs(which_jobs='all')
            by_id.update({int(job_id): self._job_summary(int(job_id), attrs)
                          for job_id, attrs in jobs.items()})
        except Exception as e:
            log.debug('cups status: could not list historical jobs: %s', e)
        with self._job_lock:
            by_id.update(self._job_states)
        return sorted(by_id.values(), key=lambda item: item['job_id'], reverse=True)[:10]

    @staticmethod
    def queue_alerts(queues: dict[str, Any]) -> list[dict[str, Any]]:
        """Translate DYMO driver reasons into actionable queue alerts."""
        alerts = []
        for name, queue in queues.items():
            reasons = queue.get('printer-state-reasons', [])
            if isinstance(reasons, str):
                reasons = [reasons]
            for reason in reasons:
                message = _DYMO_QUEUE_ERRORS.get(reason)
                if message:
                    alerts.append({
                        'queue': name,
                        'reason': reason,
                        'message': message,
                        'driver_message': queue.get('printer-state-message', ''),
                    })
                    break
        return alerts

    def get_printer_status(self) -> dict[str, Any]:
        """Get DUO queue states plus the latest observed CUPS job outcomes."""
        try:
            printers = self.connection.getPrinters()
            names = sorted(printers)
            log.info('cups status: discovered queues=%s', names)
            selected = printers.get(self.printer_name) or printers.get('dymo')
            if selected is None:
                log.warning('cups status: expected queue %s not found', self.printer_name)
                return {'error': 'Printer not found', 'queues': printers}
            status = dict(selected)
            status['queues'] = {
                name: printers[name]
                for name in ('dymo-label', 'dymo-tape')
                if name in printers
            }
            for name, queue in status['queues'].items():
                log.info(
                    'cups queue: queue=%s state=%s reasons=%s message=%r',
                    name, queue.get('printer-state'),
                    queue.get('printer-state-reasons', []),
                    queue.get('printer-state-message', ''),
                )
            status['alerts'] = self.queue_alerts(status['queues'])
            status['recent_jobs'] = self.recent_job_states()
            return status
        except Exception as e:
            log.exception('cups status: query failed')
            return {'error': str(e), 'recent_jobs': self.recent_job_states()}
