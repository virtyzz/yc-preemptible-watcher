import json
import logging
import os
import re
import signal
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import jwt
import requests
from cryptography.hazmat.primitives import serialization


METADATA_TOKEN_URL = "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"
DEFAULT_COMPUTE_ENDPOINT = "https://compute.api.cloud.yandex.net/compute/v1"
DEFAULT_IAM_ENDPOINT = "https://iam.api.cloud.yandex.net/iam/v1/tokens"
TERMINAL_INSTANCE_STATUSES = {"STOPPED", "ERROR"}
TRANSITIONAL_INSTANCE_STATUSES = {"PROVISIONING", "STARTING", "STOPPING", "RESTARTING", "UPDATING"}


def env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_float(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None:
        return default
    return float(value)


@dataclass
class Config:
    instance_id: str
    auth_mode: str
    poll_interval_seconds: float
    request_timeout_seconds: float
    log_level: str
    compute_endpoint: str
    iam_endpoint: str
    service_account_key_file: str | None
    service_account_key_json: str | None
    start_on_error: bool
    start_cooldown_seconds: float
    healthcheck_host: str
    healthcheck_port: int

    @classmethod
    def from_env(cls) -> "Config":
        instance_id = os.getenv("YC_INSTANCE_ID", "").strip()
        if not instance_id:
            raise ValueError("YC_INSTANCE_ID is required")

        return cls(
            instance_id=instance_id,
            auth_mode=os.getenv("YC_AUTH_MODE", "auto").strip().lower(),
            poll_interval_seconds=env_float("POLL_INTERVAL_SECONDS", 2.0),
            request_timeout_seconds=env_float("REQUEST_TIMEOUT_SECONDS", 5.0),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            compute_endpoint=os.getenv("YC_COMPUTE_ENDPOINT", DEFAULT_COMPUTE_ENDPOINT).rstrip("/"),
            iam_endpoint=os.getenv("YC_IAM_ENDPOINT", DEFAULT_IAM_ENDPOINT),
            service_account_key_file=os.getenv("YC_SERVICE_ACCOUNT_KEY_FILE"),
            service_account_key_json=os.getenv("YC_SERVICE_ACCOUNT_KEY_JSON"),
            start_on_error=env_bool("START_ON_ERROR", True),
            start_cooldown_seconds=env_float("START_COOLDOWN_SECONDS", 20.0),
            healthcheck_host=os.getenv("HEALTHCHECK_HOST", "127.0.0.1").strip(),
            healthcheck_port=int(os.getenv("HEALTHCHECK_PORT", "8080")),
        )


class AuthProvider:
    def get_token(self) -> str:
        raise NotImplementedError


class MetadataAuthProvider(AuthProvider):
    def __init__(self, timeout_seconds: float):
        self.timeout_seconds = timeout_seconds
        self.cached_token: str | None = None
        self.expires_at = datetime.now(timezone.utc)

    def get_token(self) -> str:
        if self.cached_token and datetime.now(timezone.utc) < self.expires_at:
            return self.cached_token

        response = requests.get(
            METADATA_TOKEN_URL,
            headers={"Metadata-Flavor": "Google"},
            timeout=self.timeout_seconds,
        )
        response.raise_for_status()
        payload = response.json()

        access_token = payload["access_token"]
        expires_in = int(payload.get("expires_in", 3600))
        self.cached_token = access_token
        self.expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(60, expires_in - 300))
        return access_token


class ServiceAccountKeyAuthProvider(AuthProvider):
    def __init__(self, timeout_seconds: float, iam_endpoint: str, raw_key: str):
        self.timeout_seconds = timeout_seconds
        self.iam_endpoint = iam_endpoint
        self.key = json.loads(raw_key)
        self.private_key = load_private_key(self.key["private_key"])
        self.cached_token: str | None = None
        self.expires_at = datetime.now(timezone.utc)

    def get_token(self) -> str:
        if self.cached_token and datetime.now(timezone.utc) < self.expires_at:
            return self.cached_token

        now = datetime.now(timezone.utc)
        jwt_token = jwt.encode(
            payload={
                "aud": self.iam_endpoint,
                "iss": self.key["service_account_id"],
                "iat": int(now.timestamp()),
                "exp": int((now + timedelta(minutes=30)).timestamp()),
            },
            key=self.private_key,
            algorithm="PS256",
            headers={"kid": self.key["id"], "typ": "JWT"},
        )

        response = requests.post(
            self.iam_endpoint,
            json={"jwt": jwt_token},
            timeout=self.timeout_seconds,
        )
        response.raise_for_status()
        payload = response.json()

        self.cached_token = payload["iamToken"]
        expires_at = payload["expiresAt"]
        self.expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00")) - timedelta(minutes=5)
        return self.cached_token


class YandexComputeClient:
    def __init__(self, config: Config, auth_provider: AuthProvider):
        self.config = config
        self.auth_provider = auth_provider

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.auth_provider.get_token()}"}

    def get_instance(self) -> dict[str, Any]:
        response = requests.get(
            f"{self.config.compute_endpoint}/instances/{self.config.instance_id}",
            headers=self._headers(),
            timeout=self.config.request_timeout_seconds,
        )
        response.raise_for_status()
        return response.json()

    def start_instance(self) -> dict[str, Any]:
        response = requests.post(
            f"{self.config.compute_endpoint}/instances/{self.config.instance_id}:start",
            headers=self._headers(),
            timeout=self.config.request_timeout_seconds,
        )
        if not response.ok:
            details = response.text.strip()
            try:
                payload = response.json()
                message = payload.get("message") or payload.get("description") or payload
                details = json.dumps(message, ensure_ascii=False)
            except Exception:
                pass
            raise requests.HTTPError(
                f"{response.status_code} {response.reason} while starting instance: {details}",
                response=response,
            )
        return response.json()


class HealthState:
    def __init__(self) -> None:
        self.last_status = "unknown"
        self.last_error = ""
        self.last_check_at = ""


class HealthHandler(BaseHTTPRequestHandler):
    state: HealthState

    def do_GET(self) -> None:
        if self.path not in {"/", "/healthz"}:
            self.send_response(404)
            self.end_headers()
            return

        payload = {
            "ok": self.state.last_error == "",
            "last_status": self.state.last_status,
            "last_error": self.state.last_error,
            "last_check_at": self.state.last_check_at,
        }
        body = json.dumps(payload).encode("utf-8")

        self.send_response(200 if payload["ok"] else 503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


class Watcher:
    def __init__(self, config: Config, client: YandexComputeClient, health_state: HealthState):
        self.config = config
        self.client = client
        self.health_state = health_state
        self.stop_event = threading.Event()
        self.last_start_attempt_at = datetime.min.replace(tzinfo=timezone.utc)
        self.last_seen_status: str | None = None
        self.last_cooldown_log_at = datetime.min.replace(tzinfo=timezone.utc)

    def stop(self, *_args: Any) -> None:
        logging.info("Shutdown requested, stopping watcher loop")
        self.stop_event.set()

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                instance = self.client.get_instance()
                status = instance.get("status", "UNKNOWN")
                self.health_state.last_status = status
                self.health_state.last_error = ""
                self.health_state.last_check_at = datetime.now(timezone.utc).isoformat()

                if status != self.last_seen_status:
                    logging.info("Instance %s status changed: %s", self.config.instance_id, status)
                    self.last_seen_status = status

                should_start = status == "STOPPED" or (status == "ERROR" and self.config.start_on_error)
                if should_start:
                    now = datetime.now(timezone.utc)
                    cooldown_deadline = self.last_start_attempt_at + timedelta(seconds=self.config.start_cooldown_seconds)
                    if now >= cooldown_deadline:
                        self.last_start_attempt_at = now
                        logging.warning("Instance %s is %s, sending start request", self.config.instance_id, status)
                        try:
                            operation = self.client.start_instance()
                            logging.info(
                                "Start operation accepted: id=%s done=%s",
                                operation.get("id"),
                                operation.get("done"),
                            )
                        except requests.HTTPError as exc:
                            message = str(exc)
                            if "is in process" in message and "Stop operation" in message:
                                logging.warning(
                                    "Start is not ready yet for instance %s: %s",
                                    self.config.instance_id,
                                    message,
                                )
                            else:
                                raise
                    else:
                        if now >= self.last_cooldown_log_at + timedelta(seconds=max(10.0, self.config.poll_interval_seconds)):
                            logging.debug(
                                "Start cooldown active for instance %s, next attempt after %s",
                                self.config.instance_id,
                                cooldown_deadline.isoformat(),
                            )
                            self.last_cooldown_log_at = now
                elif status in TRANSITIONAL_INSTANCE_STATUSES:
                    logging.debug("Instance %s is already transitioning, waiting", self.config.instance_id)
                elif status not in {"RUNNING"} | TERMINAL_INSTANCE_STATUSES | TRANSITIONAL_INSTANCE_STATUSES:
                    logging.warning("Instance %s returned unexpected status=%s", self.config.instance_id, status)

            except Exception as exc:
                self.health_state.last_error = str(exc)
                self.health_state.last_check_at = datetime.now(timezone.utc).isoformat()
                logging.exception("Watcher iteration failed: %s", exc)

            self.stop_event.wait(self.config.poll_interval_seconds)


def load_service_account_key(config: Config) -> str:
    if config.service_account_key_json:
        return config.service_account_key_json
    if config.service_account_key_file:
        with open(config.service_account_key_file, "r", encoding="utf-8") as fh:
            return fh.read()
    raise ValueError(
        "Service account key auth selected, but neither YC_SERVICE_ACCOUNT_KEY_JSON nor YC_SERVICE_ACCOUNT_KEY_FILE is set"
    )


def normalize_private_key(private_key: str) -> str:
    normalized = private_key.strip()

    # Allow passing the key through env vars where newlines are often escaped.
    if "\\n" in normalized and "-----BEGIN" in normalized:
        normalized = normalized.replace("\\n", "\n")

    # Yandex Cloud authorized keys may start with a human-readable preamble line.
    # Yandex key files may include a human-readable preamble line before the PEM block.
    generic_begin_match = re.search(r"-----BEGIN ([A-Z ]*PRIVATE KEY)-----", normalized)
    if generic_begin_match:
        normalized = normalized[generic_begin_match.start() :]

    pem_match = re.search(
        r"-----BEGIN ([A-Z ]*PRIVATE KEY)-----(.*?)-----END \1-----",
        normalized,
        flags=re.DOTALL,
    )
    if pem_match:
        key_kind = pem_match.group(1)
        body = pem_match.group(2)
        body = re.sub(r"\s+", "", body)
        wrapped_body = "\n".join(body[i : i + 64] for i in range(0, len(body), 64))
        normalized = f"-----BEGIN {key_kind}-----\n{wrapped_body}\n-----END {key_kind}-----"

    if not normalized.endswith("\n"):
        normalized += "\n"

    return normalized


def load_private_key(private_key: str) -> Any:
    normalized = normalize_private_key(private_key)
    try:
        return serialization.load_pem_private_key(normalized.encode("utf-8"), password=None)
    except Exception as exc:
        raise ValueError(
            "Failed to parse YC service account private key. "
            "Make sure you are using an authorized key JSON for a service account, not an API key or OAuth token."
        ) from exc


def build_auth_provider(config: Config) -> AuthProvider:
    if config.auth_mode == "metadata":
        return MetadataAuthProvider(config.request_timeout_seconds)
    if config.auth_mode == "service_account_key":
        return ServiceAccountKeyAuthProvider(
            timeout_seconds=config.request_timeout_seconds,
            iam_endpoint=config.iam_endpoint,
            raw_key=load_service_account_key(config),
        )
    if config.auth_mode == "auto":
        if config.service_account_key_json or config.service_account_key_file:
            logging.info("Auth mode auto: using service account key")
            return ServiceAccountKeyAuthProvider(
                timeout_seconds=config.request_timeout_seconds,
                iam_endpoint=config.iam_endpoint,
                raw_key=load_service_account_key(config),
            )
        logging.info("Auth mode auto: using metadata token")
        return MetadataAuthProvider(config.request_timeout_seconds)
    raise ValueError("YC_AUTH_MODE must be one of: auto, metadata, service_account_key")


def start_health_server(host: str, port: int, health_state: HealthState) -> HTTPServer:
    handler = type("RuntimeHealthHandler", (HealthHandler,), {})
    handler.state = health_state
    server = HTTPServer((host, port), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def main() -> int:
    try:
        config = Config.from_env()
    except Exception as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=getattr(logging, config.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    auth_provider = build_auth_provider(config)
    client = YandexComputeClient(config, auth_provider)
    health_state = HealthState()
    watcher = Watcher(config, client, health_state)

    signal.signal(signal.SIGINT, watcher.stop)
    signal.signal(signal.SIGTERM, watcher.stop)

    server = start_health_server(config.healthcheck_host, config.healthcheck_port, health_state)
    logging.info(
        "Health endpoint listening on %s:%s",
        config.healthcheck_host,
        config.healthcheck_port,
    )

    try:
        watcher.run()
    finally:
        server.shutdown()
        server.server_close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
