# The base image the official Git pull app pins (home-assistant/app-git-pull, 2026-12).
ARG BUILD_FROM=ghcr.io/home-assistant/base:3.24-2026.11.1@sha256:5021aac8a4b7f2a1397e23a9749dfe9f736463ffa471df6b200216c68d530fe6
FROM $BUILD_FROM

RUN apk add --no-cache python3 git openssh-client openssh-keygen

COPY installer.py /installer.py
COPY custom_components/component_installer /companion

# with-contenv hands the container environment (SUPERVISOR_TOKEN) to the program, as in the official Git pull app
CMD [ "/usr/bin/with-contenv", "python3", "-u", "/installer.py" ]
