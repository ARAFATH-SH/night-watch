// The browser talks to /backend/* on this Next.js server, which proxies to the FastAPI service
// (so no CORS is needed). Set BACKEND_URL to point elsewhere.
const BACKEND_URL = process.env.BACKEND_URL || "http://localhost:8000";

/** @type {import('next').NextConfig} */
const nextConfig = {
  async rewrites() {
    return [{ source: "/backend/:path*", destination: `${BACKEND_URL}/:path*` }];
  },
};

export default nextConfig;
