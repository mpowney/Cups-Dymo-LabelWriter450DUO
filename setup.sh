#!/bin/bash
# Set admin password from environment variable or use default
CUPS_ADMIN_PASSWORD=${CUPS_ADMIN_PASSWORD:-admin}
echo "cupsadmin:${CUPS_ADMIN_PASSWORD}" | chpasswd
echo "CUPS admin user password set"

# Keep cupsd attached to container stdout/stderr so filter/backend failures
# appear in `docker compose logs` alongside the application logs.
echo "Starting Cups Daemon"
/usr/sbin/cupsd -f &
CUPSD_PID=$!
trap 'kill "$CUPSD_PID" 2>/dev/null || true' EXIT INT TERM

# Wait for CUPS to be ready
sleep 2

echo "Cups Information:"
# Print Cups Info
lpinfo -v

echo "Detecting USB devices:"
lsusb

echo "Checking USB backend:"
ls -la /usr/lib/cups/backend/usb
file /usr/lib/cups/backend/usb

echo "Checking /dev/bus/usb permissions:"
ls -la /dev/bus/usb/
ls -la /dev/bus/usb/*/ 2>/dev/null || echo "No USB devices found in /dev/bus/usb"

echo "Running USB backend directly:"
/usr/lib/cups/backend/usb

echo "Adding Printer to Cups"
# Add the printer - try to auto-detect the USB URI first
DYMO_URI=$(lpinfo -v | grep -i dymo | grep usb | awk '{print $2}' | head -1)
if [ -z "$DYMO_URI" ]; then
    echo "WARNING: Could not auto-detect Dymo printer, using default URI"
    DYMO_URI="usb://DYMO/LabelWriter%20450?serial=01010112345600"
fi
echo "Using printer URI: $DYMO_URI"

# Cancel any jobs left behind while CUPS retrying a failed shared-USB job.
for queue in dymo dymo-label dymo-tape; do
    cancel -a "$queue" 2>/dev/null || true
done

# The DUO exposes die-cut label and tape heads as separate CUPS queues.
if lpstat -p dymo >/dev/null 2>&1; then
    lpadmin -x dymo
fi
lpadmin -p dymo-label -v "$DYMO_URI" -P /usr/share/cups/model/lw450dl.ppd -E
lpadmin -p dymo-tape -v "$DYMO_URI" -P /usr/share/cups/model/lw450dt.ppd -E
lpadmin -p dymo-label -o printer-error-policy=abort-job
lpadmin -p dymo-tape -o printer-error-policy=abort-job \
    -o DymoContinuousPaper-default=1 -o DymoCutOptions-default=Cut

echo "Print Cups Stats"
# Stats
lpstat -v
lpstat -t

echo "Start Dymo Printers and accept new Jobs"
# Start and Accept Jobs
cupsenable dymo-label dymo-tape
cupsaccept dymo-label dymo-tape

echo "Setting Default Printer"
# Set Default Printer
lpoptions -d dymo-label

echo "Printer Status:"
lpstat -p dymo-label -p dymo-tape

echo "Finished Setup! XD"

# Start Flask web server in background
echo "Starting Label Web Interface on port 5000..."
cd /app && python3 -u -m cups_dymo_label_printer.web_app &

# Keep the container running while CUPS remains attached to container logs.
wait "$CUPSD_PID"
