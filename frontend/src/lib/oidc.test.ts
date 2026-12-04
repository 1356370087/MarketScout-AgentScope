import { afterEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";
import { beginLogin, finishLogin } from "./oidc";

describe("RuoYi browser authorization", () => {
  afterEach(() => { vi.unstubAllEnvs(); vi.unstubAllGlobals(); });

  function start() {
    vi.stubEnv("MARKETSCOUT_OIDC_ISSUER", "https://research.example");
    vi.stubEnv("MARKETSCOUT_OIDC_WEB_SECRET", "a-test-secret-which-is-only-for-unit-tests");
    const response = beginLogin(new NextRequest("https://research.example/api/auth/oidc/start?returnTo=%2Fadmin%2Faudit"));
    const location = new URL(response.headers.get("location")!);
    const state = location.searchParams.get("state")!;
    return { response, location, state, cookie: response.cookies.get("ms.oidc." + state)! };
  }

  it("binds PKCE, audience and the return route to an HttpOnly browser transaction", () => {
    const { location, state, cookie } = start();
    expect(location.origin + location.pathname).toBe("https://research.example/oauth2/authorize");
    expect(location.searchParams.get("code_challenge_method")).toBe("S256");
    expect(location.searchParams.get("resource")).toBe("https://research.example/resources/marketscout");
    expect(cookie.httpOnly).toBe(true);
    expect(cookie.secure).toBe(true);
    const tx = JSON.parse(Buffer.from(cookie.value.split(".")[0], "base64url").toString());
    expect(tx).toMatchObject({ state, returnTo: "/admin/audit", nonce: location.searchParams.get("nonce") });
    expect(location.search).not.toContain(tx.verifier);
  });

  it("rejects a modified transaction or duplicate response parameters before token exchange", async () => {
    const { state, cookie } = start();
    const fetch = vi.fn();
    vi.stubGlobal("fetch", fetch);
    for (const [suffix, value] of [["", "changed." + cookie.value.split(".")[1]], ["&code=second", cookie.value]]) {
      const url = "https://research.example/api/auth/oidc/callback?code=first&iss=https%3A%2F%2Fresearch.example&state=" + state + suffix;
      const response = await finishLogin(new NextRequest(url, { headers: { cookie: cookie.name + "=" + value } }), vi.fn());
      expect(response.status).toBe(401);
    }
    expect(fetch).not.toHaveBeenCalled();
  });
});
