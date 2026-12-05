FROM python:3.13.16-slim-trixie@sha256:cf50a4f6ac4f026458b08d5222023d700ac806410dff5e9ca8728fa44f2b850f
RUN apt-get update && apt-get install -y --no-install-recommends e2fsprogs util-linux \
    && rm -rf /var/lib/apt/lists/*
ARG TASKFS_ENGINE_SHA=a5e603d163e6b75d3624d62836d6f0983bfcd167a2cc34ec8dbbec20f4c79bd3
ARG TASKFS_REGISTRY_SHA=7f86571b15a57841d67a68b2773aff35e93d2d84c9a41e936872cae6660f8eae
WORKDIR /opt/taskfs
COPY app/taskfs.py app/workspace_registry.py /opt/taskfs/app/
RUN python -c "import hashlib,os; from pathlib import Path; assert hashlib.sha256(Path('app/taskfs.py').read_bytes()).hexdigest() == os.environ['TASKFS_ENGINE_SHA']; assert hashlib.sha256(Path('app/workspace_registry.py').read_bytes()).hexdigest() == os.environ['TASKFS_REGISTRY_SHA']" \
    && touch /opt/taskfs/app/__init__.py && chmod -R a+rX /opt/taskfs/app
LABEL zoj.taskfs.protocol="v1" \
      zoj.taskfs.source.taskfs="${TASKFS_ENGINE_SHA}" \
      zoj.taskfs.source.workspace_registry="${TASKFS_REGISTRY_SHA}"
