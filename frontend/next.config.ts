import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  output: "standalone",
  allowedDevOrigins: ["127.0.0.1", "localhost"],
  devIndicators: false,
  async rewrites() {
    const identity = process.env.MARKETSCOUT_OIDC_ORIGIN, admin = process.env.MARKETSCOUT_ADMIN_WEB_ORIGIN;
    if (process.env.NODE_ENV !== "development" || process.env.IAM_IDENTITY_PROVIDER !== "ruoyi" || !identity || !admin) return [];
    const beforeFiles = [
      ...["/.well-known", "/oauth2", "/auth/interaction"].map(prefix => ({ source: prefix + "/:path*", destination: identity + prefix + "/:path*" })),
      { source: "/auth-center/:path*", destination: admin + "/admin/index.html" },
      { source: "/admin/assets/:path*", destination: admin + "/admin/assets/:path*" },
    ];
    if (process.env.MARKETSCOUT_ADMIN_UI === "ruoyi") beforeFiles.push({ source: "/admin/:path*", destination: admin + "/admin/index.html" });
    return { beforeFiles, afterFiles: [], fallback: [] };
  },
};

export default nextConfig;
