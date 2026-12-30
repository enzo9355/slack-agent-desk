"""One Socket Mode connection per client. The service alone decides when to open another."""
from threading import Event


def bounded_client(token, web, active):
    """Route SDK 3.39.0 disconnect frames through the one supervised retry budget."""
    from slack_sdk.socket_mode import SocketModeClient

    class SessionClient(SocketModeClient):
        def __init__(self):
            self.retired = Event()
            super().__init__(app_token=token,web_client=web,auto_reconnect_enabled=False,concurrency=1)

        def connect_to_new_endpoint(self, force=False):
            # The SDK calls this even for explicit disconnect frames when auto reconnect is off.
            self.retired.set()

        def is_connected(self):
            return not self.retired.is_set() and super().is_connected()

        def _run_current_session(self):
            # 3.39.0 clears state.terminated on entry, even during shutdown.
            # Each supervised client has just one connection and a fresh state.
            # Never restart its receive loop once close() has signalled it.
            session = self.current_session
            state = self.current_session_state
            if session is None or self.retired.is_set() or state.terminated:
                return
            try:
                if session.is_active():
                    session.run_until_completion(state)
            except Exception:
                self.retired.set()  # Only the supervisor may open another client.

        def issue_new_wss_url(self):
            # One open per attempt. In particular never recursively sleep/retry on rate limits.
            if self.retired.is_set() or not active():
                raise ConnectionAbortedError()
            result = self.web_client.apps_connections_open(app_token=self.app_token)
            if self.retired.is_set() or not active():
                raise ConnectionAbortedError()
            return result["url"]

        def close(self):
            self.retired.set()
            # Closing the socket alone leaves the SDK's receive loop sleeping
            # forever. Signal the loop before joining its interval thread.
            self.current_session_state.terminated = True
            try:
                super().close()
            finally:
                self.current_session_runner.shutdown()

    return SessionClient()
