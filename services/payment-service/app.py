#!/usr/bin/env python3
"""
Payment Service — a downstream dependency of checkout-service.

Adds a realistic *dependency chain* (checkout → payment) so the platform can
observe cascading failures: when this provider degrades or goes down, checkout's
error rate spikes even though checkout itself is healthy. This surfaces the
"downstream dependency failure" incident class.

Chaos knobs (env or POST /admin/config):
  - error_rate:    fraction of charges that fail (default 0.05)
  - slow_rate:     fraction of charges that are slow (default 0.10)
  - provider_down: hard outage — every charge 503s, payment_provider_up=0

provider_down describes the third-party provider, not this process, so when
PROVIDER_STATE_CONFIGMAP is set it lives in that ConfigMap: POST /admin/config
writes it there and a poller reads it back every PROVIDER_STATE_POLL_SECONDS.
Restarting or rolling back payment-service therefore cannot clear an outage —
exactly as it could not clear a real provider's.
"""

import asyncio
import json
import logging
import os
import random
import ssl
import time
import urllib.error
import urllib.request

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from pydantic import BaseModel


class JSONFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "service": "payment-service",
            "message": record.getMessage(),
            **({"exception": self.formatException(record.exc_info)} if record.exc_info else {}),
        })


handler = logging.StreamHandler()
handler.setFormatter(JSONFormatter())
logger = logging.getLogger("payment")
logger.addHandler(handler)
logger.setLevel(logging.INFO)

REQUEST_COUNT   = Counter("http_requests_total",             "Total requests",   ["service", "method", "endpoint", "status"])
REQUEST_LATENCY = Histogram("http_request_duration_seconds", "Request latency",  ["service", "endpoint"],
                            buckets=[0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0])
ERROR_COUNT     = Counter("http_errors_total",               "Total errors",     ["service", "endpoint", "error_type"])
PAYMENT_FAILURES = Counter("payment_failures_total",         "Payment failures", ["reason"])
PROVIDER_UP     = Gauge("payment_provider_up",               "1 if the payment provider is up, else 0", ["service"])

config = {
    "error_rate":    float(os.getenv("ERROR_RATE", "0.05")),
    "slow_rate":     float(os.getenv("SLOW_RATE", "0.10")),
    "provider_down": os.getenv("PROVIDER_DOWN", "false").lower() == "true",
}

app = FastAPI(title="payment-service")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

@app.middleware("http")
async def record_unhandled_exceptions(request, call_next):
    # ASGI middleware sits inside Starlette's ServerErrorMiddleware, so we can
    # observe (and count) an exception here before it's turned into a generic
    # 500 for the client -- endpoint code that raises without going through
    # our own ERROR_COUNT/.inc() calls would otherwise be invisible to metrics.
    try:
        return await call_next(request)
    except Exception:
        REQUEST_COUNT.labels(service="payment-service", method=request.method, endpoint=request.url.path, status="500").inc()
        ERROR_COUNT.labels(service="payment-service", endpoint=request.url.path, error_type="unhandled_exception").inc()
        raise


# ── External provider state ────────────────────────────────────────────────
PROVIDER_STATE_CONFIGMAP = os.getenv("PROVIDER_STATE_CONFIGMAP", "").strip()
PROVIDER_STATE_POLL_SECONDS = float(os.getenv("PROVIDER_STATE_POLL_SECONDS", "2"))
_SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
_K8S_API = "https://kubernetes.default.svc"


def _set_provider_down(down: bool) -> None:
    config["provider_down"] = down
    PROVIDER_UP.labels(service="payment-service").set(0 if down else 1)


def _configmap_request(method: str, body: dict | None = None) -> dict:
    with open(f"{_SA_DIR}/namespace") as fh:
        namespace = fh.read().strip()
    with open(f"{_SA_DIR}/token") as fh:
        token = fh.read().strip()
    req = urllib.request.Request(
        f"{_K8S_API}/api/v1/namespaces/{namespace}/configmaps/{PROVIDER_STATE_CONFIGMAP}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/merge-patch+json",
        },
    )
    ctx = ssl.create_default_context(cafile=f"{_SA_DIR}/ca.crt")
    with urllib.request.urlopen(req, timeout=5, context=ctx) as resp:
        return json.loads(resp.read())


def _read_provider_state() -> bool:
    data = _configmap_request("GET").get("data") or {}
    return str(data.get("provider_down", "false")).lower() == "true"


def _write_provider_state(down: bool) -> None:
    _configmap_request("PATCH", {"data": {"provider_down": "true" if down else "false"}})


async def _poll_provider_state() -> None:
    failing = False
    while True:
        try:
            down = await asyncio.to_thread(_read_provider_state)
            if down != config["provider_down"]:
                logger.warning(f"Payment provider state changed provider_down={down}")
            _set_provider_down(down)
            failing = False
        except Exception as exc:
            # Keep the last known state: a blip reading the ConfigMap is not
            # a provider recovery.
            if not failing:
                logger.error(f"Provider state read failed: {exc}")
            failing = True
        await asyncio.sleep(PROVIDER_STATE_POLL_SECONDS)


_set_provider_down(config["provider_down"])


@app.on_event("startup")
async def load_provider_state():
    if not PROVIDER_STATE_CONFIGMAP:
        return
    try:
        _set_provider_down(await asyncio.to_thread(_read_provider_state))
    except Exception as exc:
        logger.error(f"Provider state read failed at startup: {exc}")
    app.state.provider_poller = asyncio.create_task(_poll_provider_state())


class ConfigUpdate(BaseModel):
    error_rate: float | None = None
    slow_rate: float | None = None
    provider_down: bool | None = None


@app.get("/admin/config")
def get_config():
    return config


@app.post("/admin/config")
def set_config(update: ConfigUpdate):
    if update.error_rate is not None:
        config["error_rate"] = max(0.0, min(1.0, update.error_rate))
    if update.slow_rate is not None:
        config["slow_rate"] = max(0.0, min(1.0, update.slow_rate))
    if update.provider_down is not None:
        if PROVIDER_STATE_CONFIGMAP:
            try:
                _write_provider_state(update.provider_down)
            except (OSError, urllib.error.URLError) as exc:
                raise HTTPException(status_code=503, detail=f"provider state not written: {exc}")
        _set_provider_down(update.provider_down)
    logger.info(f"Config updated: {config}")
    return config


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/health")
def health():
    return {"status": "ok", "service": "payment-service", "provider_down": config["provider_down"]}


@app.post("/charge")
async def charge(order_id: str = "unknown", amount: float = 0.0):
    start = time.time()

    # Hard outage: the whole provider is down.
    if config["provider_down"]:
        ERROR_COUNT.labels(service="payment-service", endpoint="/charge", error_type="provider_down").inc()
        PAYMENT_FAILURES.labels(reason="provider_down").inc()
        REQUEST_COUNT.labels(service="payment-service", method="POST", endpoint="/charge", status="503").inc()
        logger.error(f"Payment provider DOWN order={order_id}")
        raise HTTPException(status_code=503, detail="Payment provider unavailable")

    # Transient failures.
    if random.random() < config["error_rate"]:
        reason = random.choice(["card_declined", "insufficient_funds", "provider_timeout"])
        ERROR_COUNT.labels(service="payment-service", endpoint="/charge", error_type=reason).inc()
        PAYMENT_FAILURES.labels(reason=reason).inc()
        REQUEST_COUNT.labels(service="payment-service", method="POST", endpoint="/charge", status="502").inc()
        logger.error(f"Charge failed order={order_id} reason={reason}")
        raise HTTPException(status_code=502, detail=f"Charge failed: {reason}")

    if random.random() < config["slow_rate"]:
        delay = random.uniform(1.0, 3.0)
        logger.warning(f"Slow charge order={order_id} delay_seconds={delay:.2f}")
        await asyncio.sleep(delay)

    # Award loyalty points proportional to order amount. order_id is a
    # string identifier (e.g. "ord-8vyr7mz3"), never numeric, so it cannot be
    # used as a modulus.
    loyalty_points = int(amount) % 100

    duration = time.time() - start
    REQUEST_LATENCY.labels(service="payment-service", endpoint="/charge").observe(duration)
    REQUEST_COUNT.labels(service="payment-service", method="POST", endpoint="/charge", status="200").inc()
    logger.info(f"Charge ok order={order_id} amount={amount} duration_ms={round(duration * 1000)}")
    return {"order_id": order_id, "status": "charged", "amount": amount, "loyalty_points": loyalty_points}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8004)
