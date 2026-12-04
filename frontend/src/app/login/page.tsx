import { redirect } from "next/navigation";
import LoginPage from "@/features/iam/login-page";
import { oidcEnabled } from "@/lib/oidc";

export const dynamic = "force-dynamic";
export default async function Login({ searchParams }: { searchParams: Promise<{ returnTo?: string }> }) {
  if (oidcEnabled()) redirect("/api/auth/oidc/start?" + new URLSearchParams({ returnTo: (await searchParams).returnTo || "/research/new" }));
  return <LoginPage />;
}
