import "server-only";
import { createHash, createHmac, randomBytes, timingSafeEqual } from "node:crypto";
import { createRemoteJWKSet, jwtVerify } from "jose";
import { NextRequest, NextResponse } from "next/server";

export const oidcEnabled = () => process.env.IAM_IDENTITY_PROVIDER === "ruoyi";
const clientId = "marketscout-web";
const issuer = () => new URL(process.env.MARKETSCOUT_OIDC_ISSUER!).origin;
export const identityOrigin = () => process.env.MARKETSCOUT_OIDC_ORIGIN || issuer();
const callback = () => issuer() + "/api/auth/oidc/callback";
const secret = () => {
  const value = process.env.MARKETSCOUT_OIDC_WEB_SECRET;
  if (!value) throw new Error("MARKETSCOUT_OIDC_WEB_SECRET is required");
  return value;
};
const random = () => randomBytes(32).toString("base64url");
const sha = (value: string) => createHash("sha256").update(value).digest();
const sign = (value: string) => createHmac("sha256", secret()).update(value).digest("base64url");
const cookieName = (state: string) => `ms.oidc.${state}`;
const cookiePath = "/api/auth/oidc";
const equal = (a: string, b: string) => a.length === b.length && timingSafeEqual(Buffer.from(a), Buffer.from(b));
const safeReturn = (path: string | null) => path && /^\/(admin|research|documents|knowledge|intelligence|settings|usage|account)(\/|\?|$)/.test(path)
  && !/[\\\r\n]/.test(path) ? path : "/research/new";

export function beginLogin(request: NextRequest) {
  const state = random(), verifier = random(), nonce = random();
  const transaction = Buffer.from(JSON.stringify({ state, nonce, verifier, until: Date.now() + 300_000,
    returnTo: safeReturn(request.nextUrl.searchParams.get("returnTo")) })).toString("base64url");
  const location = new URL("/oauth2/authorize", issuer());
  location.search = new URLSearchParams({ response_type: "code", client_id: clientId, redirect_uri: callback(),
    resource: issuer() + "/resources/marketscout", scope: "openid offline_access marketscout.access",
    code_challenge_method: "S256", code_challenge: sha(verifier).toString("base64url"), nonce, state }).toString();
  const response = NextResponse.redirect(location);
  response.headers.set("Cache-Control", "no-store");
  response.cookies.set(cookieName(state), transaction + "." + sign(transaction), {
    httpOnly: true, secure: issuer().startsWith("https:"), sameSite: "lax", path: cookiePath, maxAge: 300,
  });
  return response;
}

type Tokens = { access_token: string; refresh_token: string; expires_in: number; refresh_expires_in: number; id_token?: string };
let keys: ReturnType<typeof createRemoteJWKSet> | undefined;

export async function requestTokens(fields: Record<string, string>): Promise<Tokens | null> {
  const response = await fetch(new URL("/oauth2/token", identityOrigin()), { method: "POST", cache: "no-store",
    redirect: "error", headers: { Authorization: "Basic " + Buffer.from(clientId + ":" + secret()).toString("base64"),
      "Content-Type": "application/x-www-form-urlencoded" }, body: new URLSearchParams(fields) });
  if (response.status === 400) return null;
  if (!response.ok) throw new Error("identity_provider_unavailable");
  const pair = await response.json();
  if (pair.token_type?.toLowerCase() !== "bearer" || !pair.access_token || !pair.refresh_token || !(pair.expires_in > 0)) {
    throw new Error("invalid_token_response");
  }
  return { ...pair, refresh_expires_in: pair.refresh_expires_in ?? 30 * 86400 };
}

export async function finishLogin(request: NextRequest, setCookies: (response: NextResponse, pair: Tokens) => void) {
  const params = request.nextUrl.searchParams;
  const state = params.get("state") || "";
  const fail = () => NextResponse.json({ detail: "oidc_login_failed" }, { status: 401, headers: { "Cache-Control": "no-store" } });
  if (!/^[\w-]{43}$/.test(state) || ["state", "iss", "code"].some(key => params.getAll(key).length !== 1)
      || params.has("error") || params.get("iss") !== issuer()) return fail();
  const [payload, mac] = (request.cookies.get(cookieName(state))?.value || "").split(".");
  if (!payload || !mac || !/^[\w-]{43}$/.test(mac) || !equal(sign(payload), mac)) return fail();
  const tx = JSON.parse(Buffer.from(payload, "base64url").toString());
  if (tx.state !== state || tx.until < Date.now()) return fail();
  const pair = await requestTokens({ grant_type: "authorization_code", code: params.get("code")!, redirect_uri: callback(), code_verifier: tx.verifier });
  if (!pair?.id_token) return fail();
  keys ??= createRemoteJWKSet(new URL("/oauth2/jwks", identityOrigin()));
  let subject;
  try {
    const { payload: id } = await jwtVerify(pair.id_token, keys, { algorithms: ["RS256"], issuer: issuer(), audience: clientId,
      typ: "JWT", requiredClaims: ["sub", "iat", "exp", "nonce", "at_hash"] });
    if (id.nonce !== tx.nonce || id.at_hash !== sha(pair.access_token).subarray(0, 16).toString("base64url")) return fail();
    subject = id.sub;
  } catch { return fail(); }
  const me = await fetch(new URL("/auth/me", identityOrigin()), { headers: { Authorization: "Bearer " + pair.access_token }, cache: "no-store" });
  if (!me.ok) return fail();
  const account = await me.json();
  if (account.id !== subject) return fail();
  const res = NextResponse.redirect(new URL(account.status === "pending_approval" ? "/pending" : safeReturn(tx.returnTo), issuer()));
  res.headers.set("Cache-Control", "no-store");
  res.cookies.set(cookieName(state), "", { path: cookiePath, maxAge: 0 });
  setCookies(res, pair);
  return res;
}
