"""
Configuration for Dymo label sizes and printer settings.
"""

from typing import TypedDict


class LabelSize(TypedDict):
    """Definition of a Dymo label or tape stock."""
    name: str
    width_mm: float
    height_mm: float
    cups: str
    printer: str


LABEL_PRINTER_NAME = 'dymo-label'
TAPE_PRINTER_NAME = 'dymo-tape'

# Common DUO label and tape sizes (in mm and CUPS points).
LABEL_SIZES: dict[str, LabelSize] = {
    '11354': {
        'name': '2-1/4" x 1-1/4" (57x32mm) Multipurpose',
        'width_mm': 57,
        'height_mm': 32,
        'cups': 'w162h90',
        'printer': LABEL_PRINTER_NAME,
    },
    '30252': {
        'name': '1-1/8" x 3-1/2" (28x89mm) Address',
        'width_mm': 28,
        'height_mm': 89,
        'cups': 'w79h252',
        'printer': LABEL_PRINTER_NAME,
    },
    '30323': {
        'name': '2-1/8" x 4" (54x101mm) Shipping',
        'width_mm': 54,
        'height_mm': 101,
        'cups': 'w154h286',
        'printer': LABEL_PRINTER_NAME,
    },
    '30256': {
        'name': '2-5/16" x 4" (59x101mm) Shipping',
        'width_mm': 59,
        'height_mm': 101,
        'cups': 'w167h288',
        'printer': LABEL_PRINTER_NAME,
    },
    '99012': {
        'name': '3-1/2" x 1-1/8" (89x36mm) Large Address',
        'width_mm': 89,
        'height_mm': 36,
        'cups': 'w102h252',
        'printer': LABEL_PRINTER_NAME,
    },
    'tape-6-continuous': {
        'name': '6mm Tape - up to 1.4m continuous',
        'width_mm': 17.6 * 25.4 / 72,
        'height_mm': 4000 * 25.4 / 72,
        'cups': 'w18h4000',
        'printer': TAPE_PRINTER_NAME,
    },
    'tape-9-continuous': {
        'name': '9mm Tape - up to 1.4m continuous',
        'width_mm': 25.6 * 25.4 / 72,
        'height_mm': 4000 * 25.4 / 72,
        'cups': 'w26h4000',
        'printer': TAPE_PRINTER_NAME,
    },
    'tape-12-continuous': {
        'name': '12mm Tape - up to 1.4m continuous',
        'width_mm': 34.4 * 25.4 / 72,
        'height_mm': 4000 * 25.4 / 72,
        'cups': 'w35h4000',
        'printer': TAPE_PRINTER_NAME,
    },
    'tape-19-continuous': {
        'name': '19mm Tape - up to 1.4m continuous',
        'width_mm': 54.4 * 25.4 / 72,
        'height_mm': 4000 * 25.4 / 72,
        'cups': 'w55h4000',
        'printer': TAPE_PRINTER_NAME,
    },
    'tape-24-continuous': {
        'name': '24mm Tape - up to 1.4m continuous',
        'width_mm': 68 * 25.4 / 72,
        'height_mm': 4000 * 25.4 / 72,
        'cups': 'w68h4000',
        'printer': TAPE_PRINTER_NAME,
    },
}

# Default label size
DEFAULT_LABEL_SIZE = '11354'

# Default destination is the DUO die-cut label side.
DEFAULT_PRINTER_NAME = LABEL_PRINTER_NAME

# Image generation settings
DEFAULT_DPI = 300
DEFAULT_FONT_SIZE = 40
DEFAULT_FONT_FAMILY = 'DejaVu Sans'
DEFAULT_FONT_BOLD = True
