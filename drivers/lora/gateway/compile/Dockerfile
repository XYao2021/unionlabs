# The sandbox that compiles user firmware. firmware_build.py runs it with no network, a
# read-only root and no access to the gateway's files. Same core and library as the hex
# files in the LoRa_Sensing backup. Build it on the gateway machine:
#   docker build -t lora-compile compile/
FROM debian:bookworm-slim
ENV ARDUINO_DIRECTORIES_DATA=/opt/arduino/data \
    ARDUINO_DIRECTORIES_USER=/opt/arduino/user \
    ARDUINO_DIRECTORIES_DOWNLOADS=/tmp/arduino-downloads \
    ARDUINO_BOARD_MANAGER_ADDITIONAL_URLS=https://www.pjrc.com/teensy/package_teensy_index.json \
    HOME=/tmp
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
 && curl -fsSL https://github.com/arduino/arduino-cli/releases/download/v1.1.1/arduino-cli_1.1.1_Linux_64bit.tar.gz \
    | tar -xz -C /usr/local/bin arduino-cli \
 && arduino-cli core update-index \
 && arduino-cli core install teensy:avr@1.62.0 \
 && arduino-cli lib install LoRa@0.8.0 \
 && rm -rf /tmp/* /var/lib/apt/lists/* \
 && chmod -R a+rX /opt/arduino
