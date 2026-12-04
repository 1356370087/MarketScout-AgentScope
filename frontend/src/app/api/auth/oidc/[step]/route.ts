import { NextRequest, NextResponse } from "next/server";
import { beginLogin, finishLogin, oidcEnabled } from "@/lib/oidc";
import { setSession } from "@/lib/server-auth";

export const dynamic = "force-dynamic";
export async function GET(request: NextRequest, context: { params: Promise<{ step: string }> }) {
  const { step } = await context.params;
  if (oidcEnabled() && step === "start") return beginLogin(request);
  if (oidcEnabled() && step === "callback") return finishLogin(request, setSession);
  return NextResponse.json({ detail: "not_found" }, { status: 404 });
}
