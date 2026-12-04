"""Interactive authorization-code client for the research API and acceptance scripts."""

import argparse
import base64
import getpass
import hashlib
import json
import os
import secrets
import time
import webbrowser
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import jwt


def digest(value):
    return hashlib.sha256(value.encode()).digest()


def b64(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def login(issuer: str, output: Path):
    issuer = issuer.rstrip("/")
    parsed = urlsplit(issuer)
    if (
        parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username
        or not (
            parsed.scheme == "https"
            or parsed.scheme == "http"
            and parsed.hostname in {"localhost", "127.0.0.1"}
        )
    ):
        raise ValueError("需要 HTTPS 认证中心根地址，本机开发可使用 localhost")
    verifier, nonce, state = (secrets.token_urlsafe(32) for _ in range(3))
    callback = issuer + "/auth-center/cli"
    client_id = "marketscout-cli"
    location = (
        issuer
        + "/oauth2/authorize?"
        + urlencode(
            dict(
                client_id=client_id,
                response_type="code",
                redirect_uri=callback,
                resource=issuer + "/resources/marketscout",
                scope="openid offline_access marketscout.access",
                code_challenge=b64(digest(verifier)),
                code_challenge_method="S256",
                state=state,
                nonce=nonce,
            )
        )
    )
    if not webbrowser.open(location):
        print(location)
    redirected = urlsplit(
        getpass.getpass("登录并同意后，粘贴浏览器显示的回调地址（输入隐藏）：").strip()
    )
    values = parse_qs(redirected.query)
    if (
        redirected._replace(query="", fragment="").geturl() != callback
        or values.get("state") != [state]
        or values.get("iss") != [issuer]
        or len(values.get("code", [])) != 1
    ):
        raise ValueError("回调未匹配本次登录")
    response = httpx.post(
        issuer + "/oauth2/token",
        data=dict(
            client_id=client_id,
            grant_type="authorization_code",
            code=values["code"][0],
            code_verifier=verifier,
            redirect_uri=callback,
        ),
        timeout=15,
    )
    response.raise_for_status()
    tokens = response.json()
    signing_key = (
        jwt.PyJWKClient(issuer + "/oauth2/jwks").get_signing_key_from_jwt(tokens["id_token"]).key
    )
    claims = jwt.decode(
        tokens["id_token"],
        signing_key,
        algorithms=["RS256"],
        issuer=issuer,
        audience=client_id,
        options={"require": ["sub", "iat", "exp", "nonce", "at_hash"]},
    )
    if claims["nonce"] != nonce or claims["at_hash"] != b64(digest(tokens["access_token"])[:16]):
        raise ValueError("令牌未匹配本次授权")
    data = {k: tokens[k] for k in ("access_token", "refresh_token", "expires_in")}
    data.update(issuer=issuer, client_id=client_id, expires_at=int(time.time()) + tokens["expires_in"])
    with os.fdopen(
        os.open(output, os.O_WRONLY | os.O_EXCL | os.O_CREAT, 0o600), "w", encoding="utf-8"
    ) as handle:
        json.dump(data, handle)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issuer", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    login(args.issuer, args.output)
