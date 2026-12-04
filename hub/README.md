# Hub HTTP API

The Hub is an offline-only `aiohttp` service. It authenticates every route with `X-API-Key`, resolves that key to one configured `device_id`, and uses a separate bounded FIFO queue and worker per terminal. Requests from different terminals are processed independently; requests for one terminal are handled sequentially.

## Setup

Install dependencies into the project's virtual environment:

```sh
.venv/bin/pip install -r hub/requirements.txt
```

Before starting, replace every `REPLACE_WITH_RANDOM_SECRET_*` value in `config/assistant.yaml` with a unique random secret of at least 24 characters. The Hub refuses to start while example keys remain. GPU endpoints must be local loopback services; remote URLs are rejected. The default local backend API is llama.cpp's `POST /completion`.

Run from the repository root (or set `JAMES_CONFIG` to the config file):

```sh
JAMES_CONFIG=config/assistant.yaml .venv/bin/python -m hub.main
```

## API

`POST /v1/interact` requires `X-API-Key` and JSON containing non-empty `text`. Optional `gpu_role` selects one of the configured GPU roles; otherwise `hub.default_gpu_role`, or `llm_main`, is used. The output includes the authenticated `device_id` and its `output_profile`; no client-supplied device ID is trusted.

```sh
curl -X POST http://127.0.0.1:8000/v1/interact \
  -H 'X-API-Key: YOUR_DEVICE_SECRET' \
  -H 'Content-Type: application/json' \
  -d '{"text":"Hello, James"}'
```

`GET /healthz` also requires a valid device key. Queues have a configurable per-device bound (`hub.queue_size_per_device`, default 8); saturation returns HTTP 429. GPU timeout or failure returns HTTP 502 and is logged without terminating the device worker. All GPU URLs are constrained to HTTP loopback to keep inference traffic on-host and offline.
