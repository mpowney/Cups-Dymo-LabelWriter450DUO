import importlib
import os
import sys
import types

import pytest
from PIL import Image


def _fake_cups_module(fake_connection):
    """Return a fake cups module exposing a Connection factory."""
    return types.SimpleNamespace(Connection=lambda: fake_connection)


@pytest.fixture()
def printer_service(monkeypatch):
    class FakeConnection:
        def __init__(self):
            self.print_calls = []
            self.printFile_return = 123
            self.raise_on_print = False
            self.printers = {"dymo": {"status": "ready"}}
            self.jobs = {}
            self.cancel_calls = []
            self.enabled = []
            self.accepted = []
            self.job_attributes = {
                123: {
                    "job-state": 9,
                    "job-state-reasons": ["job-completed-successfully"],
                    "job-printer-state-message": "Print completed",
                    "job-printer-uri": "ipp://localhost/printers/dymo-label",
                }
            }

        def printFile(self, printer, path, job_title, options):
            if self.raise_on_print:
                raise Exception("connection error")
            self.print_calls.append((printer, path, job_title, options))
            return self.printFile_return

        def getPrinters(self):
            return self.printers

        def getJobAttributes(self, job_id):
            return self.job_attributes[job_id]

        def getJobs(self, which_jobs="not-completed"):
            return self.jobs

        def cancelJob(self, job_id):
            self.cancel_calls.append(job_id)

        def enablePrinter(self, queue_name):
            self.enabled.append(queue_name)

        def acceptJobs(self, queue_name):
            self.accepted.append(queue_name)

    fake_conn = FakeConnection()
    fake_module = _fake_cups_module(fake_conn)
    monkeypatch.setitem(sys.modules, "cups", fake_module)

    import cups_dymo_label_printer.printer_service as ps

    importlib.reload(ps)
    service = ps.PrinterService()
    return service, fake_conn, ps


def test_print_builds_options_and_cleans_temp(printer_service):
    service, fake_conn, _ = printer_service
    fake_conn.printFile_return = 999
    image = Image.new("RGB", (10, 10), "white")

    job_id = service.print_image(image, label_size="11354", copies=2, job_title="Label")

    assert job_id == 999
    assert len(fake_conn.print_calls) == 1
    printer, path, job_title, options = fake_conn.print_calls[0]
    assert printer == "dymo-label"
    assert job_title == "Label"
    assert options == {
        "media": "w162h90",
        "fit-to-page": "True",
        "orientation-requested": "3",
        "copies": "2",
    }
    assert not os.path.exists(path)


@pytest.mark.parametrize(
    "label_size,media",
    [
        ("tape-6-continuous", "w18h4000"),
        ("tape-9-continuous", "w26h4000"),
        ("tape-12-continuous", "w35h4000"),
        ("tape-19-continuous", "w55h4000"),
        ("tape-24-continuous", "w68h4000"),
    ],
)
def test_print_continuous_tape_uses_tape_queue(printer_service, label_size, media):
    service, fake_conn, _ = printer_service

    service.print_image(Image.new("1", (1, 1), 1), label_size=label_size)

    printer, _, _, options = fake_conn.print_calls[0]
    assert printer == "dymo-tape"
    assert options["media"] == media
    assert options["DymoContinuousPaper"] == "1"
    assert options["DymoCutOptions"] == "Cut"


def test_reject_invalid_label_size(printer_service):
    service, fake_conn, _ = printer_service

    with pytest.raises(ValueError):
        service.print_image(Image.new("RGB", (10, 10), "white"), label_size="BAD")

    assert fake_conn.print_calls == []


def test_surface_cups_failure_as_runtime_error(printer_service):
    service, fake_conn, _ = printer_service
    fake_conn.raise_on_print = True

    with pytest.raises(RuntimeError) as exc:
        service.print_image(Image.new("RGB", (10, 10), "white"), label_size="11354")

    assert "Failed to print" in str(exc.value)


def test_report_printer_status_found(printer_service):
    service, fake_conn, _ = printer_service
    fake_conn.printers = {"dymo": {"state": "idle"}}

    status = service.get_printer_status()

    assert status == {"state": "idle", "queues": {}, "alerts": [], "recent_jobs": []}


def test_report_printer_status_missing(printer_service):
    service, fake_conn, _ = printer_service
    fake_conn.printers = {}

    status = service.get_printer_status()

    assert status == {"error": "Printer not found", "queues": {}}


def test_status_reports_both_queues_and_failed_tape_job(printer_service):
    service, fake_conn, _ = printer_service
    fake_conn.printers = {
        "dymo-label": {"printer-state": 3, "printer-state-message": "ready"},
        "dymo-tape": {"printer-state": 5, "printer-state-message": "filter failed"},
    }
    fake_conn.jobs = {
        2: {
            "job-state": 8,
            "job-state-reasons": ["filter-failed"],
            "job-printer-state-message": "raster2dymolm exited with status 1",
            "job-printer-uri": "ipp://localhost/printers/dymo-tape",
        }
    }

    status = service.get_printer_status()

    assert set(status["queues"]) == {"dymo-label", "dymo-tape"}
    assert status["recent_jobs"][0]["job_id"] == 2
    assert status["recent_jobs"][0]["state_name"] == "aborted"
    assert status["recent_jobs"][0]["state_reasons"] == ["filter-failed"]
    assert "raster2dymolm" in status["recent_jobs"][0]["message"]


def test_status_explains_undefined_tape_cassette(printer_service):
    service, fake_conn, _ = printer_service
    fake_conn.printers = {
        "dymo-label": {"printer-state": 3, "printer-state-reasons": ["none"]},
        "dymo-tape": {
            "printer-state": 4,
            "printer-state-reasons": ["com.dymo.paper-size-undefine-error"],
            "printer-state-message": "Formatting page 1.",
        },
    }

    status = service.get_printer_status()

    assert status["alerts"] == [{
        "queue": "dymo-tape",
        "reason": "com.dymo.paper-size-undefine-error",
        "message": (
            "The driver cannot determine the installed tape width. Check that a "
            "tape cassette is fully seated and its tape is fed correctly, then "
            "check the USB connection and printer status."
        ),
        "driver_message": "Formatting page 1.",
    }]


def test_job_summary_reports_aborted_driver_failure(printer_service):
    _, fake_conn, ps = printer_service
    fake_conn.job_attributes[123] = {
        "job-state": 8,
        "job-state-reasons": ["job-canceled-by-user", "filter-failed"],
        "job-printer-state-message": "raster2dymolm exited with status 1",
        "job-printer-uri": "ipp://localhost/printers/dymo-tape",
    }

    attrs = fake_conn.getJobAttributes(123)
    summary = ps.PrinterService._job_summary(123, attrs)

    assert summary == {
        "job_id": 123,
        "state": 8,
        "state_name": "aborted",
        "state_reasons": ["job-canceled-by-user", "filter-failed"],
        "message": "raster2dymolm exited with status 1",
        "printer": "ipp://localhost/printers/dymo-tape",
        "queue": "dymo-tape",
        "title": "Untitled job",
        "user": "",
        "size": 0,
        "queued_at": None,
    }


def test_get_queues_groups_active_jobs_by_destination(printer_service):
    service, fake_conn, _ = printer_service
    fake_conn.printers = {
        "dymo-tape": {
            "printer-state": 4,
            "printer-state-message": "Printing",
            "printer-state-reasons": ["none"],
        },
        "dymo-label": {"printer-state": 3, "printer-state-reasons": ["none"]},
    }
    fake_conn.jobs = {
        7: {
            "job-state": 5,
            "job-printer-uri": "ipp://localhost/printers/dymo-tape",
            "job-name": "Cable label",
            "job-originating-user-name": "mark",
        },
        8: {
            "job-state": 3,
            "job-printer-uri": "ipp://localhost/printers/dymo-label",
        },
    }

    queues = service.get_queues()

    assert [queue["name"] for queue in queues] == ["dymo-label", "dymo-tape"]
    assert [job["job_id"] for job in queues[0]["jobs"]] == [8]
    assert queues[1]["jobs"][0]["title"] == "Cable label"


def test_clear_queue_only_cancels_jobs_from_that_queue(printer_service):
    service, fake_conn, _ = printer_service
    fake_conn.printers = {"dymo-label": {}, "dymo-tape": {}}
    fake_conn.jobs = {
        10: {"job-printer-uri": "ipp://localhost/printers/dymo-label"},
        11: {"job-printer-uri": "ipp://localhost/printers/dymo-tape"},
    }

    canceled = service.clear_queue("dymo-tape")

    assert canceled == [11]
    assert fake_conn.cancel_calls == [11]


def test_clear_queue_rejects_unknown_queue_without_canceling(printer_service):
    service, fake_conn, _ = printer_service

    with pytest.raises(ValueError, match="not found"):
        service.clear_queue("missing")

    assert fake_conn.cancel_calls == []


def test_clear_queue_surfaces_cups_cancellation_failure(printer_service):
    service, fake_conn, _ = printer_service
    fake_conn.printers = {"dymo-label": {}}
    fake_conn.jobs = {
        12: {"job-printer-uri": "ipp://localhost/printers/dymo-label"},
    }

    def fail_cancel(_job_id):
        raise RuntimeError("permission denied")

    fake_conn.cancelJob = fail_cancel

    with pytest.raises(RuntimeError, match="permission denied"):
        service.clear_queue("dymo-label")


def test_flush_queue_restarts_cups_without_canceling_jobs(printer_service, monkeypatch):
    service, fake_conn, ps = printer_service
    fake_conn.printers = {"dymo-label": {}, "dymo-tape": {}}
    fake_conn.jobs = {
        20: {"job-printer-uri": "ipp://localhost/printers/dymo-label"},
        21: {"job-printer-uri": "ipp://localhost/printers/dymo-tape"},
    }
    timers = []
    kills = []

    class FakeTimer:
        def __init__(self, delay, callback):
            self.delay = delay
            self.callback = callback
            self.daemon = False
            timers.append(self)

        def start(self):
            pass

    monkeypatch.setenv("CUPSD_PID", "1234")
    monkeypatch.setattr(ps.threading, "Timer", FakeTimer)
    monkeypatch.setattr(ps.os, "kill", lambda pid, sig: kills.append((pid, sig)))

    flushed = service.flush_queue("dymo-label")

    assert flushed == [20]
    assert len(timers) == 1
    assert timers[0].delay == 0.5
    assert timers[0].daemon is True
    timers[0].callback()
    assert kills == [(1234, ps.signal.SIGTERM)]
    assert fake_conn.cancel_calls == []


def test_flush_queue_requires_cups_process_id(printer_service, monkeypatch):
    service, fake_conn, _ = printer_service
    fake_conn.printers = {"dymo-label": {}}
    fake_conn.jobs = {
        22: {"job-printer-uri": "ipp://localhost/printers/dymo-label"},
    }
    monkeypatch.delenv("CUPSD_PID", raising=False)

    with pytest.raises(RuntimeError, match="process ID is unavailable"):
        service.flush_queue("dymo-label")

    assert fake_conn.cancel_calls == []


@pytest.mark.parametrize(
    "label_size,size,rotated",
    [
        ("30252", (28, 89), False),
        ("30252", (89, 28), True),
        ("11354", (57, 32), False),
        ("11354", (32, 57), True),
    ],
)
def test_orient_for_media_rotates_only_when_aspect_differs(printer_service, label_size, size, rotated):
    _, _, ps = printer_service
    image = Image.new("1", size, 1)

    result = ps.orient_for_media(image, label_size)

    assert result.size == (size[::-1] if rotated else size)


def test_orient_for_media_rotates_270(printer_service):
    _, _, ps = printer_service
    image = Image.new("L", (4, 2), 255)
    image.putpixel((0, 0), 0)  # top-left black

    result = ps.orient_for_media(image, "30252")

    # ROTATE_270 (clockwise 90): top-left lands at top-right
    assert result.size == (2, 4)
    assert result.getpixel((1, 0)) == 0


def test_print_image_sends_rotated_file(printer_service):
    service, fake_conn, _ = printer_service
    sent = []
    original = fake_conn.printFile

    def capture(printer, path, title, options):
        with Image.open(path) as sent_img:
            sent.append(sent_img.size)
        return original(printer, path, title, options)

    fake_conn.printFile = capture

    service.print_image(Image.new("1", (89, 28), 1), label_size="30252")

    assert sent == [(28, 89)]
