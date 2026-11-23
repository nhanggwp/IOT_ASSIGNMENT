/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  // The dashboard is a pure client of the gateway's REST + WebSocket API, so it
  // exports as static files and can be served by any web server -- including
  // the Nginx container in infrastructure/docker-compose.yml.
  output: "export",
  images: { unoptimized: true },
};

export default nextConfig;
