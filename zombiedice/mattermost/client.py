"""Thin Mattermost REST v4 client on requests (Bearer bot token).

Only the handful of endpoints the game needs; 10s timeouts so a slow tenant
server can't pin gunicorn threads.
"""

import requests

TIMEOUT_SECONDS = 10


class MMApiError(Exception):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


class MMClient:
    def __init__(self, base_url, bot_token):
        self.base_url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {bot_token}"}

    def _request(self, method, path, json=None):
        try:
            res = requests.request(
                method,
                f"{self.base_url}/api/v4{path}",
                json=json,
                headers=self._headers,
                timeout=TIMEOUT_SECONDS,
            )
        except requests.RequestException as e:
            raise MMApiError(f"{method} {path} failed: {e}") from e
        if res.status_code >= 400:
            raise MMApiError(
                f"{method} {path} -> {res.status_code}: {res.text[:200]}",
                status_code=res.status_code,
            )
        return res.json()

    def create_post(self, channel_id, message, props=None):
        payload = {"channel_id": channel_id, "message": message}
        if props:
            payload["props"] = props
        return self._request("POST", "/posts", json=payload)

    def update_post(self, post_id, message, props=None):
        # PUT replaces the post's props wholesale — callers must always send
        # the complete attachments they want to remain visible.
        payload = {"id": post_id, "message": message, "props": props or {}}
        return self._request("PUT", f"/posts/{post_id}", json=payload)

    def create_direct_channel(self, user_a, user_b):
        """Get-or-create the DM channel between two users (the bot and a
        recipient). Idempotent server-side — returns the same channel each
        time — so it doubles as a lookup. Payload is the two-user id array."""
        return self._request("POST", "/channels/direct", json=[user_a, user_b])

    def get_user(self, user_id):
        return self._request("GET", f"/users/{user_id}")

    def get_me(self):
        return self._request("GET", "/users/me")
