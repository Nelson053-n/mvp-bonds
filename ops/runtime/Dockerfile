# Hardening step for an existing Bond AI release, not a source-tree rebuild.
# Use the exact deployed image, no registry pulls, no new dependencies.
ARG RELEASE_IMAGE
FROM ${RELEASE_IMAGE} AS cleaned
USER 0:0
COPY requirements.txt /app/requirements.txt
RUN python -m pip --disable-pip-version-check uninstall -y pytest pytest-asyncio pytest-cov coverage iniconfig pluggy packaging \
 && python -m pip --disable-pip-version-check check \
 && python -m pip --disable-pip-version-check uninstall -y pip \
 && python -c "import pathlib,shutil,sysconfig; root=pathlib.Path(sysconfig.get_path('stdlib'))/'ensurepip'; assert root.resolve()==pathlib.Path('/usr/local/lib/python3.12/ensurepip'); shutil.rmtree(root); p=pathlib.Path('/usr/local/bin/pip'); assert not p.exists(); p.unlink(missing_ok=True)"

# Start a fresh layer tree: an uninstall-only overlay leaves the tools and
# the old ensurepip wheel recoverable from the lower image layers.
FROM scratch
COPY --from=cleaned / /
ARG RUNTIME_PATH
ARG RUNTIME_LANG
ARG PYTHON_GPG_KEY
ARG PYTHON_VERSION
ARG PYTHON_SHA256
ENV PATH=${RUNTIME_PATH} LANG=${RUNTIME_LANG} GPG_KEY=${PYTHON_GPG_KEY} PYTHON_VERSION=${PYTHON_VERSION} PYTHON_SHA256=${PYTHON_SHA256} PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
USER 10001:10001
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
