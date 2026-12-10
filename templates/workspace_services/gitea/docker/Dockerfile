ARG GITEA_TAG=28.4.0

FROM gitea/gitea:${GITEA_TAG}
# Azure Database for MySQL uses roots included in the Alpine CA bundle.
ENV GITEA__actions__ENABLED=false
ARG CERTIFICATE_URL
RUN apk add --no-cache 'ca-certificates>=20261020-r0' 'ca-certificates-bundle>=20261020-r0' \
    && if [ -n "$CERTIFICATE_URL" ]; then \
        wget -q -O /usr/local/share/ca-certificates/mysql.crt "$CERTIFICATE_URL" && update-ca-certificates; \
    fi
COPY . /

ENTRYPOINT ["/bin/bash", "-c",  "bash /configure_gitea.sh & exec /usr/bin/entrypoint"]
