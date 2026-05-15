FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1
LABEL license="GPL-3.0"
LABEL org.opencontainers.image.source="https://github.com/thatsonweb/meinwetter-bridge"
LABEL org.opencontainers.image.description="MeinWetter.jetzt Bridge – WeeWX to Cloud"

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libusb-1.0-0 libusb-dev usbutils curl \
    && pip install --no-cache-dir \
       weewx==5.1.0 requests==2.31.0 paho-mqtt==1.6.1 qrcode==7.4.2 zeroconf==0.131.0 \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

RUN weectl station create /etc/weewx --no-prompt --driver=weewx.drivers.simulator

COPY weewx-plugin/ /etc/weewx/bin/user/
COPY templates/ /etc/meinwetter/templates/
COPY entrypoint.sh local_ui.py /

RUN chmod +x /entrypoint.sh && mkdir -p /etc/meinwetter

RUN addgroup --system --gid 1001 meinwetter \
    && adduser --system --uid 1001 --ingroup meinwetter meinwetter

USER meinwetter

VOLUME ["/etc/meinwetter"]
EXPOSE 8765

ENTRYPOINT ["/entrypoint.sh"]
