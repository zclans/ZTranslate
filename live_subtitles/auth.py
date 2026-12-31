from __future__ import annotations

import base64
import hashlib
import secrets
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

import jwt
import requests

from .storage import RUNTIME, atomic_json, load_secret, read_json, save_secret

ISSUER = "https://auth.openai.com"
AUTHORIZE = ISSUER + "/api/accounts/authorize"
TOKEN = ISSUER + "/api/accounts/oauth/token"
RESOURCE = "https://api.openai.com/v1"
SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"


class AuthError(RuntimeError):
    pass


class ChatGPTAccount:
    """Official SIWC public-client flow. Does not read other apps' credentials."""

    def __init__(self, directory=RUNTIME):
        self.directory = directory
        self.secret_file = directory / "accounts.dpapi"
        self.lock = threading.RLock()
        self.data = load_secret(self.secret_file)
        self.host_file = directory / "host.json"
        host = read_json(self.host_file, {})
        if not host.get("id"):
            host = {"id": "urn:uuid:" + str(uuid.uuid4())}
            atomic_json(self.host_file, host)
        self.host_id = host["id"]

    @property
    def profiles(self):
        with self.lock:
            return [{"id": p["client_id"], "email": p.get("email", "연결된 계정"),
                     "connected": bool(p.get("access_token")),
                     "sharing": "chatgpt.tokens.use.direct" in p.get("scopes", [])}
                    for p in self.data["profiles"]]

    def active(self):
        with self.lock:
            return next((p.copy() for p in self.data["profiles"]
                         if p["client_id"] == self.data.get("active")), None)

    def select(self, client_id):
        with self.lock:
            if client_id not in [p["client_id"] for p in self.data["profiles"]]:
                raise AuthError("저장된 계정을 찾을 수 없습니다.")
            self.data["active"] = client_id
            self._save()

    def _save(self):
        save_secret(self.secret_file, self.data)

    def _put(self, profile, make_active=True):
        with self.lock:
            profiles = self.data["profiles"]
            index = next((i for i, p in enumerate(profiles)
                          if p["client_id"] == profile["client_id"]), None)
            if index is None:
                profiles.append(profile)
            else:
                profiles[index] = profile
            if make_active:
                self.data["active"] = profile["client_id"]
            self._save()

    def sign_in(self, cancel: threading.Event, notify, new=False, opener=webbrowser.open):
        saved = None if new else self.active()
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        received = {}

        class Callback(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass  # Callback URLs contain credentials and must never be logged.

            def do_GET(self):
                parsed = urlparse(self.path)
                args = parse_qs(parsed.query)
                returned_state = args.get("state", [""])[0]
                valid = parsed.path == "/auth/callback" and secrets.compare_digest(returned_state, state)
                self.send_response(200 if valid else 400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
                self.end_headers()
                if valid:
                    received.update({key: values[0] for key, values in args.items()})
                    message = "응답을 받았습니다. 자막 프로그램에서 연결 결과를 확인해 주세요."
                else:
                    message = "유효하지 않은 로그인 응답입니다. 자막 프로그램에서 다시 로그인해 주세요."
                self.wfile.write(("<!doctype html><meta charset=utf-8><title>실시간 자막</title>"
                                  "<body style='font:20px sans-serif;padding:48px'>" + message).encode())

        with HTTPServer(("127.0.0.1", 0), Callback) as server:
            server.timeout = 0.3
            redirect = f"http://127.0.0.1:{server.server_port}/auth/callback"
            params = dict(client_id=saved["client_id"] if saved else "dynamic_agent_client",
                          ext_agent_host_id=self.host_id, response_type="code", redirect_uri=redirect,
                          scope=SCOPE, resource=RESOURCE, state=state, nonce=nonce,
                          code_challenge_method="S256", code_challenge=challenge)
            if saved:
                if saved.get("id_token"):
                    params["id_token_hint"] = saved["id_token"]
                if saved.get("email"):
                    params["login_hint"] = saved["email"]
            else:
                params["agent_name_hint"] = "일본어 실시간 자막"
            notify("브라우저에서 로그인과 구독 사용 권한을 승인해 주세요.")
            if not opener(AUTHORIZE + "?" + urlencode(params)):
                raise AuthError("로그인 브라우저를 열 수 없습니다. 기본 브라우저 설정을 확인해 주세요.")
            deadline = time.monotonic() + 240
            while not received and time.monotonic() < deadline and not cancel.is_set():
                server.handle_request()
        if cancel.is_set():
            raise AuthError("로그인을 취소했습니다.")
        if not received:
            raise AuthError("로그인 시간이 초과되었습니다. 다시 로그인해 주세요.")
        if received.get("error"):
            raise AuthError("로그인 또는 구독 사용 권한 승인이 취소되었습니다.")
        client_id = received.get("client_id") or (saved or {}).get("client_id")
        if not client_id or client_id == "dynamic_agent_client" or not received.get("code"):
            raise AuthError("앱 등록이 완료되지 않았습니다. 다시 로그인해 주세요.")
        if saved and client_id != saved["client_id"]:
            raise AuthError("로그인 계정의 앱 등록 정보가 일치하지 않습니다.")
        # Retain an issued registration even if the one-time exchange fails.
        pending = saved or {"client_id": client_id, "email": "등록된 계정 (로그인 필요)", "scopes": []}
        self._put(pending, make_active=False)
        response = requests.post(TOKEN, data=dict(grant_type="authorization_code", client_id=client_id,
                                 code=received["code"], code_verifier=verifier,
                                 redirect_uri=redirect, resource=RESOURCE), timeout=(10, 30))
        if response.status_code != 200:
            raise AuthError(f"로그인 토큰 교환에 실패했습니다 (HTTP {response.status_code}). 다시 로그인해 주세요.")
        tokens = response.json()
        try:
            jwks = jwt.PyJWKClient(ISSUER + "/.well-known/jwks.json", timeout=15)
            id_token = tokens["id_token"]
            key = jwks.get_signing_key_from_jwt(id_token).key
            identity = jwt.decode(id_token, key, algorithms=["RS256"], audience=client_id,
                                  issuer=ISSUER, options={"require": ["exp", "iat", "sub", "nonce"]})
            if not secrets.compare_digest(identity["nonce"], nonce):
                raise ValueError("nonce mismatch")
            if saved and saved.get("subject") and (identity["sub"] != saved["subject"] or
                                                    identity["iss"] != saved["issuer"]):
                raise ValueError("identity mismatch")
            if tokens.get("token_type", "").lower() != "bearer" or not tokens.get("access_token"):
                raise ValueError("missing bearer token")
        except Exception:
            raise AuthError("로그인 응답의 계정 검증에 실패했습니다. 다시 로그인해 주세요.") from None
        profile = dict(client_id=client_id, subject=identity["sub"], issuer=identity["iss"],
                       email=identity.get("email", "연결된 계정"), ext_agent_host_id=self.host_id,
                       access_token=tokens["access_token"], refresh_token=tokens.get("refresh_token"),
                       id_token=id_token, scopes=tokens.get("scope", "").split(),
                       expires_at=time.time() + float(tokens.get("expires_in", 3600)))
        self._put(profile)
        if "chatgpt.tokens.use.direct" not in profile["scopes"]:
            raise AuthError("로그인되었지만 구독 사용 권한이 없습니다. ChatGPT 설정에서 앱 권한을 확인해 주세요.")
        return profile["email"]

    def access_token(self):
        with self.lock:
            profile = self.active()
            if not profile or not profile.get("access_token"):
                raise AuthError("먼저 ChatGPT로 로그인해 주세요.")
            if "chatgpt.tokens.use.direct" not in profile.get("scopes", []):
                raise AuthError("이 앱의 ChatGPT 구독 사용 권한을 승인해 주세요.")
            if profile.get("expires_at", 0) > time.time() + 90:
                return profile["access_token"]
            if not profile.get("refresh_token"):
                raise AuthError("로그인이 만료되었습니다. 다시 로그인해 주세요.")
            response = requests.post(TOKEN, data=dict(grant_type="refresh_token",
                                     client_id=profile["client_id"], refresh_token=profile["refresh_token"],
                                     resource=RESOURCE), timeout=(10, 30))
            if response.status_code != 200:
                raise AuthError("로그인을 갱신할 수 없습니다. 다시 로그인해 주세요.")
            tokens = response.json()
            profile["access_token"] = tokens["access_token"]
            profile["refresh_token"] = tokens.get("refresh_token", profile["refresh_token"])
            profile["id_token"] = tokens.get("id_token", profile.get("id_token"))
            profile["scopes"] = tokens.get("scope", " ".join(profile["scopes"])).split()
            profile["expires_at"] = time.time() + float(tokens.get("expires_in", 3600))
            self._put(profile)
            if "chatgpt.tokens.use.direct" not in profile["scopes"]:
                raise AuthError("구독 사용 권한이 해제되었습니다.")
            return profile["access_token"]

    def sign_out(self):
        with self.lock:
            profile = self.active()
            if not profile:
                return True
            confirmed = not bool(profile.get("refresh_token"))
            if not confirmed:
                try:
                    response = requests.post(ISSUER + "/api/accounts/oauth/revoke", data=dict(
                        token=profile["refresh_token"], token_type_hint="refresh_token",
                        client_id=profile["client_id"]), timeout=(5, 10))
                    confirmed = response.status_code == 200
                except requests.RequestException:
                    pass
            for key in ("access_token", "refresh_token", "id_token", "expires_at"):
                profile.pop(key, None)
            profile["scopes"] = []
            self._put(profile)
            return confirmed
