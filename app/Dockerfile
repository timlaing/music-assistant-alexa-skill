# https://developers.home-assistant.io/docs/add-ons/configuration#add-on-dockerfile
# See the documentation for more information about add-on Dockerfiles.

ARG BUILD_FROM
FROM $BUILD_FROM

# Execute during the build of the image
ARG TEMPIO_VERSION BUILD_ARCH
RUN \
    curl --proto '=https' --proto-redir '=https' --tlsv1.2 -sSLf -o /usr/bin/tempio \
    "https://github.com/home-assistant/tempio/releases/download/${TEMPIO_VERSION}/tempio_${BUILD_ARCH}"

# Copy root filesystem
COPY rootfs /
# The consolidated add-on API lives in this repository alongside the add-on
# metadata; copy only the runtime source files, not build metadata or secrets.
COPY *.py requirements.lock.txt skill.json /app/src/
COPY alexa_api/ /app/src/alexa_api/
COPY assets/ /app/src/assets/
COPY endpoints/ /app/src/endpoints/
COPY locales/ /app/src/locales/
COPY models/ /app/src/models/
COPY music_assistant_api/ /app/src/music_assistant_api/
COPY skill/ /app/src/skill/
COPY templates/ /app/src/templates/
COPY translations/ /app/src/translations/

RUN apk add --update --no-cache \
    py3-pip \
    py3-virtualenv \
    python3

WORKDIR /app
RUN python3 -m venv venv && \
    . venv/bin/activate && \
    pip install --upgrade --only-binary :all: gunicorn==26.2.0 pip==26.2.1 && \
    pip install --require-hashes --only-binary :all: -r src/requirements.lock.txt

HEALTHCHECK --interval=30s --timeout=30s --start-period=5s --retries=3 CMD [ "curl", "-f", "http://localhost:5000/status" ]
