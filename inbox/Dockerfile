# The inbox image. A plain `docker build inbox/` builds the runtime stage, which depends on the test
# stage, so every build runs the unit tests first. Override PYTHON_IMAGE only with another Python 3.14
# image pinned by digest.
ARG PYTHON_IMAGE=python:3.14-alpine@sha256:fc403c2c50f4565c87acd31ec1c134cd3bbd7819a35f3018307515d7ed1f6c86

FROM ${PYTHON_IMAGE} AS base
# ffprobe validates every video before it is placed. The package is not pinned by version.
RUN apk add --no-cache ffmpeg
WORKDIR /opt/inbox
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt ./
RUN pip install --require-hashes --only-binary=:all: --no-cache-dir -r requirements.txt
COPY media_inbox/ media_inbox/
USER 1500:1500

FROM base AS test
USER root
COPY requirements-test.txt ./
# Both files in one resolve: test-only packages stay pinned against the runtime set.
RUN pip install --require-hashes --only-binary=:all: --no-cache-dir -r requirements.txt -r requirements-test.txt
COPY tests/ tests/
# Tells the suite it runs inside this image, where files outside inbox/ are not available.
ENV MEDIA_INBOX_IMAGE_TESTS=1
USER 1500:1500
RUN python -c "import guessit" && ffprobe -version && python -m media_inbox --smoke \
    && python -m pytest -p no:cacheprovider -v -rs tests \
    && touch /tmp/tests-passed
CMD ["python", "-m", "pytest", "-p", "no:cacheprovider", "-v", "-rs", "tests"]

FROM base AS runtime
# Ties this stage to the test stage, so a build without --target cannot skip the tests.
COPY --from=test /tmp/tests-passed /opt/inbox/.tests-passed
ARG VERSION=""
ARG REVISION=""
ARG SOURCE=""
ARG LICENSES=""
LABEL org.opencontainers.image.title="media-inbox" \
      org.opencontainers.image.description="Queues submitted links, fetches them through a guarded aria2, validates and places the files in a media library folder." \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.source="${SOURCE}" \
      org.opencontainers.image.licenses="${LICENSES}"
ENTRYPOINT ["python", "-m", "media_inbox"]
CMD ["--smoke"]
