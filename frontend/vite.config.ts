import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { VitePWA } from "vite-plugin-pwa";

export default defineConfig({
  plugins: [
    react(),
    VitePWA({
      registerType: "autoUpdate",
      includeAssets: ["icons/icon-192.png", "icons/icon-512.png", "logo.svg"],
      workbox: {
        // Issue #619 — notification click handling lives beside the
        // generated service worker; Workbox imports it at install time.
        importScripts: ["sw-notifications.js"],

        maximumFileSizeToCacheInBytes: 4 * 1024 * 1024, // 4 MB — our main bundle is ~2.2 MB
        runtimeCaching: [
          {
            urlPattern: /\/api\//,
            handler: "NetworkOnly",
            method: "POST",
          },
        ],
        navigateFallbackDenylist: [
          /\/api\//,
          /\.json$/,
          /sw\.js$/,
          /registerSW\.js$/,
        ],
      },
      manifest: {
        name: "PH Agent Hub",
        short_name: "PH Agent",
        description: "AI Agent Hub for ERPNext and Business Operations",
        theme_color: "#1677ff",
        background_color: "#ffffff",
        display: "standalone",
        start_url: "/",
        icons: [
          {
            src: "icons/icon-192.png",
            sizes: "192x192",
            type: "image/png",
            purpose: "any maskable",
          },
          {
            src: "icons/icon-512.png",
            sizes: "512x512",
            type: "image/png",
            purpose: "any maskable",
          },
        ],
      },
      // Dev mode: registration is inlined in index.html to avoid Vite's
      // SPA fallback returning HTML for /registerSW.js (Issue #263).
      devOptions: {
        enabled: false,
      },
    }),
  ],
  build: {
    rollupOptions: {
      output: {
        // Vite 8 ships rolldown, which only accepts the function form of
        // `manualChunks` — the previous object form aborted the build with
        // "manualChunks is not a function". Grouping is unchanged.
        manualChunks(id: string) {
          if (!id.includes("node_modules")) return;
          if (
            id.includes("node_modules/antd/") ||
            id.includes("node_modules/@ant-design/")
          )
            return "vendor-antd";
          // Issue #736 — react-syntax-highlighter is lazy-imported by the
          // chat and the preview through its Prism entry (not the root barrel
          // with the async variants, whose dynamic imports would drag the
          // preload helper into this chunk).  Group the package and refractor
          // into one on-demand chunk; the entry never imports it.
          if (
            id.includes("node_modules/react-syntax-highlighter/") ||
            id.includes("node_modules/refractor/") ||
            id.includes("node_modules/prismjs/")
          )
            return "vendor-syntax";
          if (
            id.includes("node_modules/react-markdown/") ||
            id.includes("node_modules/remark-gfm/")
          )
            return "vendor-markdown";
          if (
            id.includes("node_modules/@uiw/") ||
            id.includes("node_modules/@codemirror/")
          )
            return "vendor-codemirror";
          if (id.includes("node_modules/react-virtuoso/")) return "vendor-virtuoso";
          if (
            id.includes("node_modules/react-router") ||
            id.includes("node_modules/@tanstack/")
          )
            return "vendor-core";
          if (id.includes("node_modules/@microsoft/fetch-event-source/"))
            return "vendor-utils";
        },
      },
    },
  },
  server: {
    port: 3000,
  },
});
