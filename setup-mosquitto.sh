#!/bin/bash
#
# Example script to set up a Mosquitto broker on a fresh RaspberryPi.
#
set -e -o pipefail

PASSWORDS_FILE="/etc/mosquitto/passwords"
CONF_FILE="/etc/mosquitto/mosquitto.conf"

echo "[INFO] install packages and enable systemd service"
sudo apt update
sudo apt-get install -y mosquitto mosquitto-clients
sudo systemctl enable mosquitto.service

echo "[INFO] ensure mosquitto users exist in $PASSWORDS_FILE"
for user in nuki sesami android; do
    if ! sudo test -s "$PASSWORDS_FILE"; then
        echo "[INFO] create passwords file and set password for user '$user'"
        sudo mosquitto_passwd -c "$PASSWORDS_FILE" "$user"
    elif ! sudo grep -q "^${user}:" "$PASSWORDS_FILE"; then
        echo "[INFO] set password for user '$user'"
        sudo mosquitto_passwd "$PASSWORDS_FILE" "$user"
    fi
done
sudo chown root:mosquitto "$PASSWORDS_FILE"
sudo chmod 0640 "$PASSWORDS_FILE"

echo "[INFO] configure mosquitto; disallow anonymous access, set path to passwords file"
sudo touch "$CONF_FILE"
for line in \
    "listener 1883" \
    "allow_anonymous false" \
    "password_file $PASSWORDS_FILE"; do
    if ! sudo grep -qxF "$line" "$CONF_FILE"; then
        echo "$line" | sudo tee -a "$CONF_FILE" > /dev/null
    fi
done
sudo systemctl restart mosquitto.service

echo "[INFO] verify if systemd service is running"
sudo systemctl status --no-pager mosquitto.service
