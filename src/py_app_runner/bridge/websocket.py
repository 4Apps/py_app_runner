import logging
import os
import time
import uuid
from asyncio import Future, get_event_loop
from typing import Any, Literal
from urllib.parse import urlparse

from database_wrapper_pgsql import DBWrapperPgsqlAsync
from tornado.websocket import WebSocketHandler as TornadoWebSocketHandler

from py_app_runner.api_keys.keys import expired
from py_app_runner.bridge.encoders import JsonEncoder, MessageEncoder, MsgpackEncoder
from py_app_runner.config import is_env_prod
from py_app_runner.http_exception import HTTPException
from py_app_runner.registry import AppRegistry
from py_app_runner.request_handler.handlers import RequestHandlerApiKeys
from py_app_runner.return_model import MessageModel, ReturnModel, StatusModel
from py_app_runner.utils import format_response_for_log
from py_app_runner.wbcm.ws_interface import WebSocketHandlerInterface

_UNSET: Any = object()


def allowed_ws_origins() -> set[str]:
    """Origins accepted for WebSocket upgrades.

    Read on demand rather than at import time: the value comes from the app config
    (with an env fallback), and neither is populated when this module is imported.
    An empty set means "accept any origin".
    """
    configured = AppRegistry.config().get("ws_allowed_origins")
    if configured is None:
        configured = os.environ.get("WS_ALLOWED_ORIGINS", "")

    if isinstance(configured, str):
        configured = configured.split(",")

    return {str(o).strip().lower().rstrip("/") for o in configured if str(o).strip()}


# * BaseWebSocketHandler - protocol-agnostic WebSocket handler
class BaseWebSocketHandler(RequestHandlerApiKeys, TornadoWebSocketHandler, WebSocketHandlerInterface):
    """Base WebSocket request handler with pluggable encoding."""

    encoder: MessageEncoder

    # How long a socket trusts its cached key record, the key's user and the token's user
    # before reading them again, i.e. how late a revoked key or disabled user is noticed.
    api_key_recheck_seconds: float = 30

    #########################
    ### Class lifecycle #####
    #########################

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        logger_name = f"{__name__}.{self.__class__.__name__}"
        self.logger = logging.getLogger(logger_name)

        self.loop = get_event_loop()

        self.uid = None
        self.msg_id = None
        self.service = None
        self.current_session_sid = None
        self.device_id: str | None = None
        self._api_key_valid: bool | None = None
        self._rejected_api_key: str | None = None
        self._api_key_checked_at = 0.0
        self._api_key_user_cache: Any = _UNSET
        self._auth_lookup_failed = False
        self._auth_checked_at = 0.0

        super().__init__(*args, **kwargs)

    ###############
    ### Helpers ###
    ###############

    def error_message(self, msg: str | HTTPException, code: int = -1, **kwargs: Any):
        error: dict[str, Any]
        if isinstance(msg, HTTPException):
            error = msg.to_dict()
        else:
            error = {"code": code, "msg": msg}

        message: dict[str, Any] = {"error": error}
        message.update(kwargs)
        self.write_custom_message(message)

    #################
    ### Overrides ###
    #################

    def write_custom_message(
        self,
        message: bytes | str | dict[str, Any] | list[Any],
        wrap_in_data: bool = True,
        **kwargs: Any,
    ) -> Future[None]:
        if isinstance(message, (StatusModel, MessageModel, ReturnModel)):
            message = message.to_dict()
        if wrap_in_data:
            message = {"data": message}

        response_message: str | bytes
        if isinstance(message, dict):
            # Add service
            if self.service and "service" not in message:
                message["service"] = self.service

            # Add msg_id
            if self.msg_id is not None and "msg_id" not in message:
                message["msg_id"] = self.msg_id

            # Add additional fields
            message.update(kwargs)

            # Encode message using the pluggable encoder
            response_message = self.encoder.encode(message)

        elif isinstance(message, (str, bytes)):
            # Already-encoded payload, pass through untouched
            response_message = message

        else:
            response_message = self.encoder.encode(message)  # type: ignore[arg-type]

        if self.ws_connection is not None and self.ws_connection.is_closing() is False:
            return super().write_message(response_message, binary=self.encoder.is_binary)  # type: ignore

        # Resolved, not dangling: callers may await the result.
        dropped: Future[None] = Future()
        dropped.set_result(None)
        return dropped

    ################
    ### API keys ###
    ################

    async def has_valid_api_key(self, custom_api_key: str | None = None) -> str | Literal[True]:
        status = await super().has_valid_api_key(custom_api_key)
        if status is True:
            self._api_key_checked_at = time.monotonic()
            self._api_key_user_cache = _UNSET
        return status

    async def _api_key_user(self, user_id: int) -> Any | None:
        if self._api_key_user_cache is _UNSET:
            self._api_key_user_cache = await self.load_user_by_id(user_id)
        return self._api_key_user_cache

    def _drop_api_key_user(self) -> None:
        # The key's user is applied per message, and only for services that require a
        # key. The fan-out assignment stays: it belongs to the connection.
        if self._api_key_user_applied:
            self._api_key_user_applied = False
            self._current_user_obj = None
            if hasattr(self, "_current_user"):
                del self._current_user

    async def _recheck_api_key(self) -> str | None:
        """Re-read the connection's key record once it is older than
        api_key_recheck_seconds, so revoking or narrowing a key reaches an open socket.
        Returns why the key was dropped, or None if it was kept."""
        record = self._current_api_key
        if record is None or not getattr(record, "id", None):
            return None

        refusal: str | None = None
        if time.monotonic() - self._api_key_checked_at >= self.api_key_recheck_seconds:
            async with self.db_pools.main_db_pool as (pg_conn, pg_cur):
                if not pg_cur or not pg_conn:
                    raise HTTPException("Database is not initialized", 500, http_status=500)
                fresh = await DBWrapperPgsqlAsync(pg_cur).get_by_key(
                    AppRegistry.api_keys_model()(), id_key="id", id_value=record.id
                )

            self._api_key_checked_at = time.monotonic()
            self._api_key_user_cache = _UNSET
            if fresh is None:
                refusal = "API key no longer exists"
            elif (fresh.key_prefix, fresh.secret_hash) != (record.key_prefix, record.secret_hash):
                # Same row, new key material: the secret this connection proved is no longer the key.
                refusal = "API key was replaced"
            else:
                self._current_api_key = fresh
                refusal = self.api_key_refusal(fresh)

        elif expired(getattr(record, "expires_at", None)):
            refusal = "API key has expired"

        if refusal:
            self._api_key_valid = False
            self._api_key_verified = False
            self._current_api_key = None
            if not self.auth_token:
                self._clear_current_user()

        return refusal

    ########################
    ### Request handling ###
    ########################

    async def reload_token(self, new_auth_token: str) -> None:
        if new_auth_token == self.auth_token and not self._auth_stale():
            return

        self.auth_token = new_auth_token
        try:
            await self._ensure_current_user()
        except BaseException:
            # A lookup that failed (as opposed to refused the token) is retried on the next
            # message; until then the socket is nobody, not the previous token's user.
            self._clear_current_user()
            self._auth_lookup_failed = True
            raise
        self._auth_lookup_failed = False

    def _auth_stale(self) -> bool:
        if self._auth_lookup_failed:
            return True

        if self._token_expires_at is not None and time.time() >= self._token_expires_at:
            return True

        return time.monotonic() - self._auth_checked_at >= self.api_key_recheck_seconds

    async def _ensure_current_user(self) -> None:
        await super()._ensure_current_user()
        self._auth_checked_at = time.monotonic()

    def check_origin(self, origin: str) -> bool:
        allowed = allowed_ws_origins()
        if not allowed:
            if is_env_prod():
                self.logger.warning(
                    "ws_allowed_origins is not configured; accepting WebSocket upgrade from origin %s."
                    " Set it to prevent cross-site WebSocket hijacking.",
                    origin,
                )
            return True

        normalized = origin.lower().rstrip("/")
        if normalized in allowed:
            return True

        # Also check just the scheme + host (ignoring path)
        parsed = urlparse(normalized)
        origin_host = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else normalized
        return origin_host in allowed

    async def open(self, *args: str, **kwargs: str) -> None:  # pyrefly: ignore[bad-override-mutable-attribute]
        # Cache the connection
        self.uid = str(uuid.uuid4())
        self.wb_connection_manager.user_connections.add_connection(self)

        self.logger.debug(
            "WS open uid=%s remote_ip=%s origin=%s",
            self.uid,
            self.request.remote_ip,
            self.request.headers.get("Origin", "<none>"),
        )

        # Validate API key from query param or header at connection time
        status = await self.has_valid_api_key()
        if status is True:
            self._api_key_valid = True
        elif status == "API key is missing":
            self._api_key_valid = None
        else:
            self._api_key_valid = False
            self.logger.debug("WS closing uid=%s reason=api_key_failed status=%s", self.uid, status)
            self.close(4401, f"API key validation failed: {status}")

    async def on_message(self, message: str | bytes) -> None:
        try:
            message_data = self.encoder.decode(message)
            if not isinstance(message_data, dict):
                raise ValueError("not an object")
        except Exception as e:
            # A client fault, sent before any authentication, and the frame can be megabytes
            # long and carry credentials: a short prefix at WARNING, not the frame at ERROR.
            self.logger.warning(
                "Unparseable %s frame, length %d: %s; starts %r", self.encoder.name, len(message), e, message[:64]
            )
            self.error_message("It was impossible to parse the given data", code=1000)
            return

        if self.logger.isEnabledFor(logging.DEBUG):
            self.logger.debug(
                "Received message (%s): %s",
                self.encoder.name,
                format_response_for_log(message_data, max_chars=4000, shrink_strings_to=256, cap_list_items=50),
            )

        try:
            self._drop_api_key_user()

            # Assign message id
            missing = [name for name in ("msg_id", "service") if message_data.get(name) in (None, "")]
            if missing:
                raise HTTPException(f"Missing input data: {', '.join(missing)}", code=1001, http_status=400)

            service = message_data["service"]
            self.msg_id = int(message_data["msg_id"])
            self.service = service
            res = self.find_service(service_name=service)
            if not res.result:
                raise HTTPException(
                    f"Could not find service by provided name: {str(self.service)[:100]}",
                    code=1002,
                    http_status=400,
                )

            bridge_request, requires_api_key = res.result
            if not bridge_request:
                raise HTTPException(f"Service not found: {self.service}", code=1003, http_status=400)

            # Every message, not only key-requiring ones: key_can() answers from the record.
            key_refusal = await self._recheck_api_key()

            # Check cached API key validation from connection handshake;
            # fall back to in-message api_key (browsers cannot send custom headers on WS)
            if requires_api_key is not False:
                if key_refusal:
                    raise HTTPException(f"Application is not authenticated: {key_refusal}", code=1401, http_status=401)

                if self._api_key_valid is None:
                    in_msg_api_key = message_data.get("api_key", None)
                    # Remember only the last rejected key, so retrying the same bad key
                    # costs nothing while a corrected one can still be accepted.
                    if in_msg_api_key and in_msg_api_key != self._rejected_api_key:
                        status = await self.has_valid_api_key(in_msg_api_key)
                        if status is True:
                            self._api_key_valid = True
                        else:
                            self._rejected_api_key = in_msg_api_key

                if self._api_key_valid is not True:
                    raise HTTPException(
                        "Application is not authenticated: API key is missing or invalid",
                        code=1401,
                        http_status=401,
                    )

            # The connection's standing token too: it expires, and its user can be disabled,
            # while the socket stays open.
            auth_token = message_data.get("auth_token", None) or self.auth_token
            if auth_token:
                await self.reload_token(auth_token)

            # Device session token auth
            device_session_token = message_data.get("device_session_token", None)
            if device_session_token and not self.device_id:
                await self._authenticate_device(device_session_token)

            # Timer
            async with self.timer.aenter("bridge.websockets.on_message.runRequestHandler"):
                req_data = message_data.get("data", {})
                action = req_data.get("action", None)
                input_data = req_data.get("data", {})

                if not action:
                    raise HTTPException("Missing action", code=1005, http_status=400)

                if requires_api_key is not False:
                    await self.enforce_api_key(str(self.service), action)

                # Run request handler
                return_data = await bridge_request(action, input_data, self)
                if return_data is not None:
                    self.write_custom_message(return_data)

        except HTTPException as e:
            self.log_request(error=e)
            self.error_message(str(e.message), e.code or -1)
            return

        except Exception as e:
            self.log_request(error=e)
            self.logger.exception(f"Error processing request with exception: {e}")
            self.error_message(
                "Found an error while processing your request. Please try again later."
                " Send us a message if the problem persists."
            )
            return

        finally:
            self.msg_id = None
            self.service = None

            self.timer.print_timer_stats()
            self.timer.reset_timers()

    async def _authenticate_device(self, session_token: str) -> None:
        """Validate a device session token and register the device connection.
        Override in subclasses to implement project-specific device authentication."""
        pass

    def on_close(self):
        self.logger.debug(
            "WS close uid=%s code=%s reason=%s",
            self.uid,
            self.close_code,
            self.close_reason or "<none>",
        )
        if self.uid:
            self.wb_connection_manager.user_connections.remove_connection(self)
            if self.device_id:
                self.wb_connection_manager.device_connections.remove_connection(self)
                self.device_id = None
            self.uid = None
        self.auth_token = None
        self.current_user = None
        self.current_session_sid = None


# * WebSocketHandler - JSON WebSocket handler (backward compatible)
class WebSocketHandler(BaseWebSocketHandler):
    """JSON WebSocket handler at /v1/socket."""

    encoder = JsonEncoder()


# * MsgpackWebSocketHandler - MessagePack WebSocket handler
class MsgpackWebSocketHandler(BaseWebSocketHandler):
    """MessagePack WebSocket handler at /v1/socket/msgpack."""

    encoder = MsgpackEncoder()
