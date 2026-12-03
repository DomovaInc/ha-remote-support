ARG BUILD_FROM
FROM docker.io/netbirdio/netbird:0.83.2 AS netbird

FROM ${BUILD_FROM}
RUN apk add --no-cache iptables ip6tables iproute2 jq openssl libqrencode-tools \
 && pip install --no-cache-dir "aiohttp>=3.11,<4"
COPY --from=netbird /usr/local/bin/netbird /usr/local/bin/netbird
COPY agent /opt/agent
COPY run.sh /run.sh
RUN chmod +x /run.sh
CMD ["/run.sh"]
