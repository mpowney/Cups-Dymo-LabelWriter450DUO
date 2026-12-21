# Cups Dymo LabelWriter 450 DUO Printer

A web-based label and tape printing solution for the Dymo LabelWriter 450 DUO using CUPS in a Docker container.

## Features

### Label designer and printing

- 🎨 One web designer: live preview inside the label, in-place editing, fonts, images and icons, history with stars
- 📏 Existing label stocks plus 6, 9, 12, 19, and 24 mm continuous tape
- 📐 Continuous tape surfaces up to the DUO driver's 4,000-point (about 1.4 m) page limit
- ↔️ Text alignment options (left, center, right)
- 🔢 Customizable font size
- 🖨️ Multiple copy printing
- 🐳 Fully containerized with Docker
- 🔒 Secure CUPS admin authentication

### Kept integration

[Kept Inventory](https://github.com/keptinventory/kept) can send label-print requests to this service via a webhook. **Saved Labels** are used as templates for different Kept things (places, 
containers, things). A webhook call provides the _thing_ data and a label is printed without requiring the user to open a 
browser print dialog.

- 🗃️ Saved Labels for reusable designs and independent thing, container, and place label layouts
- 🔗 Kept `label.print` webhook integration with signed-request validation and template placeholders
- 📱 Locally generated Kept QR codes from `label_url`
- 🧪 Non-printing Kept webhook tests, delivery deduplication, and copy-count support

## Architecture

This project runs CUPS (Common Unix Printing System) and a Flask web application in a Docker container on a Raspberry Pi (or any Linux host), making the Dymo LabelWriter 450 DUO accessible over the network.

CUPS exposes two destinations for the DUO: `dymo-label` uses the die-cut label PPD, while `dymo-tape` uses the tape PPD. The application selects the appropriate destination from the chosen stock.

## Supported dimensions

The DUO driver PPD confirms the existing label media as `w162h90` (11354), `w79h252` (30252), `w154h286` (30323), `w167h288` (30256), and `w102h252` (99012). Continuous tape uses the driver page sizes `w18h4000`, `w26h4000`, `w35h4000`, `w55h4000`, and `w68h4000`; 4,000 points is approximately 1.4 metres. These are the driver's maximum page definitions, while actual printable areas are smaller because the PPD defines margins.

## Project Structure

```text
python-Cups-Dymo-LabelWriter450/
├── cups_dymo_label_printer/    # Main Python package
│   ├── __init__.py
│   ├── config.py               # Label sizes and configuration
│   ├── label_generator.py      # Label image generation
│   ├── printer_service.py      # CUPS interface
│   ├── web_app.py             # Flask web application
│   ├── static/                # app.js, app.css, vendored Alpine.js, icons
│   └── templates/             # HTML templates
├── tests/                      # Test suite (TDD)
├── docs/                       # Documentation
├── Dockerfile                  # Multi-stage Docker build
├── docker-compose.yml         # Container orchestration
├── cupsd.conf                 # CUPS configuration
├── setup.sh                   # Container startup script
├── pyproject.toml             # Poetry dependencies
└── README.md                  # This file
```

## Web UI and configuration

There is a single web UI (`cups_dymo_label_printer`, served on port 5000); the old top-level
`web_app/` copy is gone. It needs no network access: Alpine.js is vendored under `static/vendor/`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `LABEL_MEMORY_FILE` | `saved_labels.json` | the label history file |
| `LABEL_FONT_DIRS` | `/usr/share/fonts` | directories scanned for the curated font families |
| `LABEL_IMAGE_DIR` | `images/` beside the history file | uploaded images |
| `LABEL_MAX_UPLOAD_MB` | `5` | largest accepted image upload |
| `KEPT_WEBHOOK_SECRET` | empty | shared secret used to verify Kept's `Kept-Signature` |
| `KEPT_WEBHOOK_THING_LABEL_ID` | empty | saved design used for Kept things |
| `KEPT_WEBHOOK_CONTAINER_LABEL_ID` | empty | saved design used for Kept containers |
| `KEPT_WEBHOOK_PLACE_LABEL_ID` | empty | saved design used for Kept places |
| `KEPT_WEBHOOK_DELIVERY_FILE` | beside `LABEL_MEMORY_FILE` | durable Kept delivery-deduplication database |
| `KEPT_WEBHOOK_DELIVERY_RETENTION` | `10000` | maximum completed/in-flight delivery records retained |
| `LOG_LEVEL` | `INFO` | Python/CUPS diagnostic level (`DEBUG`, `INFO`, `WARNING`, or `ERROR`) |

The supplied Compose configuration bind-mounts `./data` at `/data` and sets
`LABEL_MEMORY_FILE` and `LABEL_IMAGE_DIR` there. Keep `data/` when replacing the
container so saved webhook templates, uploaded assets, print history, and the
delivery ledger remain available.

To trace a web print, follow the container output:

```bash
docker compose logs -f cups
```

If the tape queue reports `com.dymo.paper-size-undefine-error`, the DYMO
driver cannot determine which tape cassette width is installed. The configured
page sizes are valid; this is different from `com.dymo.paper-size-error`, which
indicates that the requested width does not match the detected cassette.
Check that the cassette is fully seated and its tape is fed correctly. A dirty
or damaged cassette sensor/contact, a USB status-read problem, or stale CUPS
state can produce the same reason. **Flush jobs** performs the same CUPS restart
triggered by a container restart, so pending jobs are preserved and the queue
is recreated by the startup process. The web interface is briefly unavailable
while the container comes back. Check the status with:

```bash
docker exec Cups lpstat -p dymo-tape
```

A browser print records `[print] submitting`, `[print] accepted`, or `[print] failed` in Developer Tools. Failed requests show a trace ID in the toast and `X-Print-Trace-ID` response header; match it to `trace=<id>` in the container log. The server logs request receipt, render completion, selected CUPS queue and options, job ID, and history update.

To try the UI without CUPS, run `python scripts/dev_server.py`; `scripts/capture_visual.py`
drives it in a browser and writes screenshots to the git-ignored `scripts/tmp/visual/`.

## Installation

### Prerequisites

- Docker and Docker Compose
- Dymo LabelWriter 450 DUO connected via USB
- Linux host (tested on Raspberry Pi Zero W)

### Setup

1. Clone the repository:

   ```bash
   git clone <repository-url>
   cd python-Cups-Dymo-LabelWriter450
   ```

2. Optionally create an environment file to override the defaults:

   ```bash
   cp .env.example .env
   ```

3. Edit `.env` and set your CUPS admin password:

   ```bash
   CUPS_ADMIN_PASSWORD=your_secure_password
   ```

4. Build and start the container:

   ```bash
   docker compose up -d --build
   ```

## Usage

### Web Interface

Access the label printing interface at:

```text
http://[raspberry-pi-ip]:5000
```

1. Enter your label text
2. Select a die-cut label or continuous tape stock (default: 11354 - 2-1/4" x 1-1/4")
3. Adjust block settings and orientation
4. Set the number of copies
5. Click "Print"; the application selects `dymo-label` or `dymo-tape` automatically

## Kept label webhook

Kept can send its **Print** action to this service instead of opening a browser
print dialog. This service authenticates Kept's signed `label.print` request,
expands one saved design for the incoming kind, generates a QR code for
`label_url`, and sends the result to CUPS.

1. In the designer, add text blocks containing fields such as
   `{{name}}`, `{{short_code}}`, `{{path}}`, `{{room}}`, `{{spot_path}}`,
   `{{location.name}}`, or `{{details.brand}}`. `{{short_code}}` is displayed
   with a dash between the first and final three characters (for example,
   `S04184` becomes `S04-184`). Use **Add Kept QR** to add a QR image encoding
   `{{label_url}}`.
2. Save a design for things, containers, and places. The same saved design can
   be copied and used for more than one kind.
3. In **Saved Labels**, use **Copy ID** and put the IDs into the corresponding
   `KEPT_WEBHOOK_*_LABEL_ID` environment variables.
4. Generate a long random secret on Linux:

   ```bash
   openssl rand -hex 32
   ```

   Set `KEPT_WEBHOOK_SECRET` in `.env` to the generated value, then restart the
   container.
5. In Kept, open **Location settings → Label webhook**:
   - Webhook address: `https://labels.example.com/webhooks/kept/label`
   - Header name: leave empty
   - Secret: the same `KEPT_WEBHOOK_SECRET`
6. Select **Test webhook**. The receiver validates and renders the sample but
   deliberately does not submit a CUPS job. Real requests return 2xx only
   after CUPS accepts the job.

The QR code is generated locally; the receiver never fetches `label_url`.
Completed `Kept-Delivery` IDs are stored in SQLite so replayed deliveries do not
print twice. Keep the delivery database on persistent storage with the saved
labels.

The default Compose mount persists saved designs and the Kept delivery ledger
in the ignored `data/` directory on the Docker host.

### Kept placeholder strings

Placeholders use `{{field_name}}` syntax and can be used in text blocks. They
can also be used in image sources, for example `qr:{{label_url}}` for a
locally generated QR code. A supported placeholder that is not available for
the incoming kind or is `null` expands to an empty string. Unknown placeholders
are rejected.

| Placeholder | Value | Available for |
| --- | --- | --- |
| `{{event}}` | Kept event name (`label.print`) | All kinds |
| `{{kind}}` | `thing`, `container`, or `place` | All kinds |
| `{{id}}` | Kept record ID | All kinds |
| `{{short_code}}` | Short code formatted as `XXX-XXX` (for example, `S04-184`) | All kinds |
| `{{label_url}}` | Public label URL | All kinds |
| `{{url}}` | Public record URL | All kinds |
| `{{own_codes}}` | Record-owned codes, joined with `, ` | All kinds |
| `{{name}}` | Display name | All kinds |
| `{{path}}` | Place path joined with ` / ` | All kinds |
| `{{room}}` | First place below the top-level location (`Home / Garage / Shelf 2` becomes `Garage`) | All kinds |
| `{{spot_path}}` | Everything below the room, joined with ` / ` (`Home / Garage / Shelf 2 / Bin 4` becomes `Shelf 2 / Bin 4`) | All kinds |
| `{{location.id}}` | Location ID | All kinds |
| `{{location.name}}` | Location name | All kinds |
| `{{copies}}` | Requested copy count | All kinds |
| `{{sent_at}}` | ISO 8601 event timestamp | All kinds |
| `{{test}}` | `true` or `false` | All kinds |
| `{{quantity}}` | Numeric quantity | Things and containers |
| `{{details.type}}` | Item type | Things and containers |
| `{{details.brand}}` | Brand | Things and containers |
| `{{details.model}}` | Model | Things and containers |
| `{{details.serial}}` | Serial number | Things and containers |
| `{{details.lifecycle}}` | Lifecycle value | Things and containers |
| `{{details.condition}}` | Condition | Things and containers |
| `{{details.container}}` | `true` for containers, otherwise `false` | Things and containers |
| `{{details.tags}}` | Tags joined with `, ` | Things and containers |
| `{{details.purchase.purchased_on}}` | Purchase date | Things and containers |
| `{{details.contents}}` | Number of contained things | Containers |
| `{{details.place_kind}}` | Place classification | Places |
| `{{details.children}}` | Number of child places | Places |
| `{{details.things}}` | Number of things at the place | Places |

Kept refuses private outbound addresses unless an instance administrator
enables **Allow private addresses**. If the receiver is on a LAN, prefer an
HTTPS reverse proxy and restrict ingress to Kept and trusted administration
traffic. The app itself does not terminate TLS.

### CUPS Admin Interface

Access CUPS administration at:

```text
http://[raspberry-pi-ip]:631
```

Login with:

- Username: `cupsadmin`
- Password: (from your `.env` file)

### Command Line Printing

Print from any computer on the network:

```bash
lp -h [pi-ip]:631 -d dymo-label -o media=w162h90 -o fit-to-page myfile.txt
lp -h [pi-ip]:631 -d dymo-tape -o media=w35h4000 -o fit-to-page my-tape.png
```

## Development

### With Poetry (Local Development)

1. Install Poetry:

   ```bash
   curl -sSL https://install.python-poetry.org | python3 -
   ```

2. Install dependencies:

   ```bash
   poetry install
   ```

3. Activate virtual environment:

   ```bash
   poetry shell
   ```

4. Run tests (when available):

   ```bash
   pytest
   pytest --cov  # With coverage
   ```

### Docker Development

Rebuild after code changes:

```bash
docker compose down
docker compose up --build -d
```

View logs:

```bash
docker logs -f Cups
```

## Testing

This project follows Test-Driven Development (TDD) principles. Tests will be located in the `tests/` directory and can be run with pytest.

```bash
poetry run pytest
poetry run pytest --cov=cups_dymo_label_printer
```

## Supported Label Sizes

| Code | Description | Dimensions |
| ------- | ------------- | ------------ |
| 11354 | Multipurpose | 2-1/4" x 1-1/4" (57x32mm) |
| 30252 | Address | 1-1/8" x 3-1/2" (28x89mm) |
| 30323 | Shipping | 2-1/8" x 4" (54x101mm) |
| 30256 | Shipping | 2-5/16" x 4" (59x101mm) |
| 99012 | Large Address | 3-1/2" x 1-1/8" (89x36mm) |

## API Endpoints

- `GET /` - Web interface
- `POST /preview` - Preview label (validation)
- `POST /print` - Print label
- `GET /status` - Printer status
- `POST /webhooks/kept/label` - Signed Kept `label.print` receiver
- `GET /webhook-jobs` - Received Kept webhook jobs, newest first

## Security Notes

- CUPS admin interface requires authentication
- Admin pages restricted to local network
- Environment variables for sensitive configuration
- No hardcoded credentials

## Troubleshooting

### Printer not detected

1. Check USB connection:

   ```bash
   lsusb
   ```

2. Check CUPS backend:

   ```bash
   docker exec Cups lpinfo -v
   ```

3. Restart container:

   ```bash
   docker compose restart
   ```

### Power issues (Raspberry Pi Zero)

The Pi Zero may not provide enough USB power for the printer. Consider:

- Using a powered USB hub
- Upgrading to Pi 3/4

## Contributing

This project follows TDD principles. Before contributing:

1. Write failing tests for new features
2. Implement minimal code to pass tests
3. Refactor while keeping tests passing
4. Ensure all tests pass before committing

## License

[Specify your license here]

## Acknowledgments

- Based on [Cups_Dymo-450](https://github.com/ScottGibb/Cups_Dymo-450)
- Uses [DYMO SDK for Linux](https://github.com/ScottGibb/DYMO-SDK-for-Linux)
- CUPS printing system
