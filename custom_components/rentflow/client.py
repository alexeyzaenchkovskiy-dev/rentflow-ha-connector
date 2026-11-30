"""Thin, thread-safe wrapper around a paho-mqtt client.

This module does not import Home Assistant. Blocking calls (``start``,
``stop`` and ``probe_connection``) must run in an executor; ``publish`` is
thread-safe and non-blocking and may be called from the event loop.
Connection changes are handed to the event loop with
``loop.call_soon_threadsafe``.
"""

from __future__ import annotations

import asyncio
import logging
import ssl
import threading
import time
from typing import Any, Callable, Optional

import paho.mqtt.client as mqtt

from .const import (
    CONNECT_TIMEOUT,
    MQTT_KEEPALIVE,
    MQTT_QOS,
    MQTT_RETAIN,
    RECONNECT_MAX_DELAY,
    RECONNECT_MIN_DELAY,
)

_LOGGER = logging.getLogger(__name__)
_PAHO_LOGGER = logging.getLogger(f"{__name__}.paho")

ERROR_CANNOT_CONNECT = "cannot_connect"
ERROR_INVALID_AUTH = "invalid_auth"
ERROR_TLS = "tls_error"

# CONNACK codes meaning "bad credentials / not authorized":
# MQTT 3.1.1 return codes 4 and 5, and their MQTT 5 reason codes 134 and 135
# (paho 2.x reports 3.1.1 refusals as MQTT 5 reason codes).
_AUTH_FAILURE_CODES = frozenset({4, 5, 134, 135})

ConnectionCallback = Callable[[bool, Optional[str]], None]


def _new_paho_client(client_id: str) -> mqtt.Client:
    """Create a paho client using the 2.x callback API when available."""
    api = getattr(mqtt, "CallbackAPIVersion", None)
    if api is not None:
        return mqtt.Client(
            api.VERSION2,
            client_id=client_id,
            protocol=mqtt.MQTTv311,
            clean_session=True,
        )
    return mqtt.Client(  # pragma: no cover - paho 1.x fallback
        client_id=client_id, protocol=mqtt.MQTTv311, clean_session=True
    )


def _configure(
    client: mqtt.Client, *, username: str, password: str, use_tls: bool
) -> None:
    """Apply credentials, TLS and reconnect policy (blocking: loads CA certs)."""
    client.username_pw_set(username, password or None)
    if use_tls:
        client.tls_set_context(ssl.create_default_context())
    client.reconnect_delay_set(
        min_delay=RECONNECT_MIN_DELAY, max_delay=RECONNECT_MAX_DELAY
    )


def _reason_value(reason_code: Any) -> int:
    """Return the numeric value of a paho 1.x int or 2.x ReasonCode."""
    value = getattr(reason_code, "value", reason_code)
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


def _reason_text(reason_code: Any) -> str:
    if isinstance(reason_code, int):
        return mqtt.connack_string(reason_code)
    return str(reason_code)


def _connack_error(reason_code: Any) -> Optional[str]:
    """Map a CONNACK reason to None (accepted) or a config flow error key."""
    value = _reason_value(reason_code)
    if value == 0:
        return None
    if value in _AUTH_FAILURE_CODES:
        return ERROR_INVALID_AUTH
    return ERROR_CANNOT_CONNECT


def probe_connection(
    *,
    host: str,
    port: int,
    use_tls: bool,
    username: str,
    password: str,
    client_id: str,
    timeout: float = CONNECT_TIMEOUT,
) -> Optional[str]:
    """Connect once and disconnect. Blocking: run in an executor.

    Returns None on success, otherwise ``cannot_connect``, ``invalid_auth`` or
    ``tls_error``.
    """
    deadline = time.monotonic() + timeout
    client = _new_paho_client(client_id)
    result: dict = {}
    done = threading.Event()

    def _on_connect(_client: Any, _userdata: Any, _flags: Any, reason_code: Any, *_args: Any) -> None:
        result["reason_code"] = reason_code
        done.set()

    client.on_connect = _on_connect
    client.enable_logger(_PAHO_LOGGER)
    try:
        _configure(client, username=username, password=password, use_tls=use_tls)
    except ssl.SSLError as err:
        _LOGGER.debug("TLS setup failed: %s", err)
        return ERROR_TLS
    if hasattr(type(client), "connect_timeout"):
        client.connect_timeout = float(timeout)

    try:
        # keepalive also bounds paho's TLS handshake timeout.
        client.connect(host, int(port), keepalive=max(int(timeout), 5))
    except ssl.SSLError as err:  # includes certificate verification errors
        _LOGGER.debug("TLS handshake with %s:%s failed: %s", host, port, err)
        return ERROR_TLS
    except (OSError, ValueError) as err:
        _LOGGER.debug("Cannot connect to %s:%s: %s", host, port, err)
        return ERROR_CANNOT_CONNECT

    client.loop_start()
    try:
        done.wait(max(0.0, deadline - time.monotonic()))
    finally:
        try:
            client.disconnect()
        except Exception:  # noqa: BLE001 - best effort cleanup
            pass
        client.loop_stop()

    if "reason_code" not in result:
        _LOGGER.debug("No CONNACK from %s:%s within %s s", host, port, timeout)
        return ERROR_CANNOT_CONNECT
    error = _connack_error(result["reason_code"])
    if error is not None:
        _LOGGER.debug(
            "Broker %s:%s refused connection: %s",
            host,
            port,
            _reason_text(result["reason_code"]),
        )
    return error


class RentFlowMqttClient:
    """Long-running MQTT client with automatic reconnect."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        use_tls: bool,
        username: str,
        password: str,
        client_id: str,
        loop: asyncio.AbstractEventLoop,
        on_connection_change: ConnectionCallback,
    ) -> None:
        self._host = host
        self._port = int(port)
        self._use_tls = use_tls
        self._username = username
        self._password = password
        self._client_id = client_id
        self._loop = loop
        self._on_connection_change = on_connection_change
        self._client: Optional[mqtt.Client] = None
        self._connected = False
        self._stopping = False
        self._lock = threading.Lock()

    @property
    def connected(self) -> bool:
        """Return True while the broker has accepted the connection."""
        return self._connected

    def start(self) -> None:
        """Create the client and connect in the background. Blocking."""
        client = _new_paho_client(self._client_id)
        _configure(
            client,
            username=self._username,
            password=self._password,
            use_tls=self._use_tls,
        )
        client.enable_logger(_PAHO_LOGGER)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_connect_fail = self._on_connect_fail
        with self._lock:
            self._stopping = False
            self._client = client
        client.connect_async(self._host, self._port, keepalive=MQTT_KEEPALIVE)
        client.loop_start()

    def stop(self) -> None:
        """Disconnect and stop the network thread. Blocking."""
        with self._lock:
            client = self._client
            self._client = None
            self._stopping = True
        self._connected = False
        if client is None:
            return
        try:
            client.disconnect()
        except Exception:  # noqa: BLE001 - best effort cleanup
            _LOGGER.debug("Error while disconnecting", exc_info=True)
        client.loop_stop()

    def publish(self, topic: str, payload: str) -> bool:
        """Queue one message (thread-safe, non-blocking).

        Returns False without queueing anything while disconnected.
        """
        client = self._client
        if client is None or not self._connected:
            return False
        try:
            info = client.publish(topic, payload, qos=MQTT_QOS, retain=MQTT_RETAIN)
        except (TypeError, ValueError) as err:
            _LOGGER.warning("Cannot publish to topic %r: %s", topic, err)
            return False
        return info.rc == mqtt.MQTT_ERR_SUCCESS

    # paho callbacks: run in the paho network thread.

    def _on_connect(
        self, _client: Any, _userdata: Any, _flags: Any, reason_code: Any, *_args: Any
    ) -> None:
        error = _connack_error(reason_code)
        if error is None:
            self._connected = True
            self._notify(True, None)
        else:
            self._connected = False
            self._notify(False, f"{error} ({_reason_text(reason_code)})")

    def _on_disconnect(self, _client: Any, _userdata: Any, *args: Any) -> None:
        # paho 2.x: (disconnect_flags, reason_code, properties); 1.x: (rc,)
        if len(args) >= 2:
            reason = str(args[1])
        elif args:
            reason = mqtt.error_string(_reason_value(args[0]))
        else:
            reason = None
        self._connected = False
        self._notify(False, reason)

    def _on_connect_fail(self, _client: Any, _userdata: Any) -> None:
        self._connected = False
        self._notify(False, "broker unreachable")

    def _notify(self, connected: bool, reason: Optional[str]) -> None:
        if self._stopping:
            return
        try:
            self._loop.call_soon_threadsafe(
                self._on_connection_change, connected, reason
            )
        except RuntimeError:
            # Event loop already closed (Home Assistant shutting down).
            pass
