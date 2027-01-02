# Stage 1: mimalloc 3.3.2, built from source.
# Debian's apt package is mimalloc 2.0.9 — too old; it fragments like glibc. 3.x's
# purge control returns freed memory to the OS. Only the resulting .so is copied
# into the final image (no cmake/curl in production).
FROM python:3.14-slim AS mimalloc
# Source is vendored: GitHub's archive endpoint 503s Cloud Build's egress IPs.
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential cmake
COPY vendor/mimalloc-3.3.2.tar.gz /tmp/
RUN echo "ca02384e007f46950598500dfaebde5ff9948c1d231f5a81b058799afa64bbbb  /tmp/mimalloc-3.3.2.tar.gz" | sha256sum -c - \
    && tar xzf /tmp/mimalloc-3.3.2.tar.gz \
    && cmake -S mimalloc-3.3.2 -B /mi -DCMAKE_BUILD_TYPE=Release \
        -DMI_BUILD_SHARED=ON -DMI_BUILD_STATIC=OFF -DMI_BUILD_OBJECT=OFF -DMI_BUILD_TESTS=OFF \
    && cmake --build /mi -j

# Stage 1b: the MiniLM model, byte-identical to worker.opteryx's (same mirror, same SHA-256s).
# `$search` embeds its prompt in this process (opteryx-core RAG design D-10) and compares it with
# vectors the worker made, so the model files are the embedding identity and can NEVER differ
# from the worker's.
FROM python:3.14-slim AS minilm
ARG MINILM_URL=https://storage.googleapis.com/opteryx/models/all-MiniLM-L6-v2/1110a243
RUN mkdir /minilm && python -c "import urllib.request; \
[urllib.request.urlretrieve(f'${MINILM_URL}/{f}', f'/minilm/{f}') for f in ('model.onnx', 'vocab.txt', 'LICENSE.md')]" \
    && printf '%s  %s\n' \
        6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452 /minilm/model.onnx \
        07eced375cec144d27c900241f3e339478dec958f92fddbc551f295c992038a3 /minilm/vocab.txt \
    | sha256sum -c -

# Stage 1c: the Qwen3-Embedding-0.6B model, byte-identical to worker.opteryx's (same mirror,
# same SHA-256s). `$search` embeds its prompt here, as a query, and compares it with document
# vectors the worker made, so the model files are the embedding identity and can NEVER differ
# from the worker's (opteryx-core docs/QWEN3_EMBEDDING_DESIGN.md §3.4).
# CI replaces this stage, by name, with a cached copy (.github/actions/qwen3-model).
FROM python:3.14-slim AS qwen3
ARG QWEN3_URL=https://storage.googleapis.com/opteryx/models/Qwen3-Embedding-0.6B/97b0c614
RUN mkdir /qwen3 && python -c "import urllib.request; \
[urllib.request.urlretrieve(f'${QWEN3_URL}/{f}', f'/qwen3/{f}') for f in ('model.onnx', 'model.onnx.data', 'tokenizer.json', 'README.md')]" \
    && printf '%s  %s\n' \
        432e901189007c4bea74d522bb94ed1ee9601a52e1237d9fc045e64c6a595879 /qwen3/model.onnx \
        7c7569e58783ee0ad8c5fb797d7944aa4f5928af53fb4c1f626f71885af22969 /qwen3/model.onnx.data \
        def76fb086971c7867b829c23a26261e38d9d74e02139253b38aeb9df8b4b50a /qwen3/tokenizer.json \
    | sha256sum -c -

# Stage 2: Final
FROM python:3.14-slim

# Create a non-root user 'norris'
RUN useradd --create-home norris
WORKDIR /home/norris

# Install build deps
RUN apt-get update \
    && apt-get upgrade -y \
    && apt-get install -y --no-install-recommends build-essential gcc \
    && rm -rf /var/lib/apt/lists/*

# Bring in the mimalloc 3.3.2 shared lib built in the mimalloc stage (preloaded below).
COPY --from=mimalloc /mi/libmimalloc.so.3.3 /usr/local/lib/libmimalloc.so.3

# Copy project pyproject from the build context (repository root) and install with uv.
# NOTE: Run this from the repository root so `pyproject.toml` is available in the
# build context. Example:
#   docker build -f Dockerfile -t opteryx-odata .
COPY pyproject.toml ./pyproject.toml
# Install uv, then install the project's dependencies into .venv (never the project
# itself); the service code is imported directly by uvicorn
# from ./app (copied below), not installed as a package.
# opteryx-core comes from Artifact Registry ([tool.uv.sources] in pyproject.toml), which needs a
# token: pass one as a BuildKit secret, so it is never in a layer or the image's history -
#   GAR_TOKEN="$(gcloud auth print-access-token)" docker build --secret id=gar_token,env=GAR_TOKEN .
# Without it the install fails with a 401; it never falls back to PyPI.
# --compile-bytecode, and compileall for ./app below: without them every new instance compiles
# the Python it imports before it can serve (about 2 s of each start, measured 2027-01-01 on Lambda).
RUN --mount=type=secret,id=gar_token,required=true \
    pip install --no-cache-dir uv && \
    uv venv && \
    UV_INDEX_OPTERYX_WHEELS_USERNAME=oauth2accesstoken \
    UV_INDEX_OPTERYX_WHEELS_PASSWORD="$(cat /run/secrets/gar_token)" \
    uv pip install --no-cache --compile-bytecode -r pyproject.toml || \
    (echo "uv pip install failed; ensure pyproject.toml is present and valid in the build context" && exit 1)
# onnxruntime for the Qwen3 capability. opteryx-core only dlopens its native library, so
# --no-deps keeps numpy/protobuf out; pinned exactly, as in worker.opteryx, so a rebuild cannot
# change the runtime under the embedding identity.
RUN uv pip install --no-cache --no-deps --python .venv/bin/python "onnxruntime==1.32.0"
# The MiniLM model is no longer loaded; the stage goes in opteryx-core's Qwen3 step 7.
COPY --from=minilm /minilm /opt/minilm
ENV OPTERYX_MINILM_MODEL_DIR=/opt/minilm
# The Qwen3 model, read at startup by load_qwen3_capability (app/main.py). 2.4 GB of
# weights, held in memory for the life of the process.
COPY --from=qwen3 /qwen3 /opt/qwen3
# The embedding identity's hash, made once here: load_qwen3_capability reads it at every start
# instead of hashing 2.4 GB. Its own layer, so the model's layer stays the one already pushed.
RUN cd /opt/qwen3 && cat model.onnx model.onnx.data tokenizer.json | sha256sum | cut -d' ' -f1 > model.sha256
ENV OPTERYX_QWEN3_MODEL_DIR=/opt/qwen3
# MATCH's floor, calibrated under MiniLM (0.5 dropped 15% of relevant rows). Not yet
# recalibrated for Qwen3 (opteryx-core docs/QWEN3_EMBEDDING_DESIGN.md §6, step 5).
ENV MATCH_THRESHOLD=0.3

# Copy service code
COPY app ./app
COPY .well-known ./.well-known
COPY LLM_INSTRUCTIONS.md ./LLM_INSTRUCTIONS.md
RUN .venv/bin/python -m compileall -q app && chown -R norris:norris /home/norris
USER norris

ENV PATH=/home/norris/.venv/bin:$PATH
ENV PORT=8080
# Route ALL process allocations through mimalloc 3.3 — see worker.opteryx
# Dockerfile for the full rationale. The native query engine's multi-threaded
# workers fragment glibc's per-thread arenas and never return the memory, so RSS
# climbs to OOM across queries; mimalloc returns freed pages to the OS. LD_PRELOAD
# is the only reliable global swap (ld.so reads it at exec, before Python — cannot
# be set in-process). PURGE_DELAY=100ms = the memory/speed knee (flat RSS, ~+4%).
ENV LD_PRELOAD="/usr/local/lib/libmimalloc.so.3"
ENV MIMALLOC_PURGE_DELAY=100
EXPOSE 8080

# One event loop for the whole process otherwise -- everything the ASGI layer
# does (request handling, the auth dependency, response compression) funnels
# through a single core no matter how many vCPUs the container gets. WEB_CONCURRENCY
# is a knob, not a fixed value: size it to the container's vCPU allocation. Keep it
# modest relative to vCPUs, though -- opteryx-core spawns its own native worker
# threads per query, and those multiply per uvicorn process too.
#
# ONE worker, deliberately. opteryx-core sizes its memory budgets per PROCESS from
# the whole container: the chunk cache (CHUNK_CACHE_MEMORY_PERCENT x container -
# reserve, 9.4 GiB of 16 GiB), the slab pool's retained slots (4 GiB) and the IO
# budget. Its cache gives way to query memory only in its OWN process, so two
# workers each fill a near-container-sized cache and neither sees the other. The
# 2026-11-14 ClickBench run OOM-killed a worker with one query in flight (224 MB
# left, the killed worker ~11 GB); Q32-Q34 are ~12 GB GROUP BYs on their own.
# Raise this only once opteryx-core divides its budgets by worker count.
ENV WEB_CONCURRENCY=1
# `app.preflight` runs FIRST and short-circuits the `&&`: it probes every
# dependency and exits non-zero if one is unreachable, so Cloud Run fails the
# revision and traffic stays on the one already serving. It cannot be only the
# ASGI lifespan -- the server's supervisor binds the socket in the parent and
# respawns dead children, so the port stays open. See app/preflight.py.
CMD python -m app.preflight && exec uvicorn app.main:service --host 0.0.0.0 --port $PORT --workers $WEB_CONCURRENCY
