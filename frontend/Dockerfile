# =============================================================================
# PH Agent Hub — Frontend Dockerfile (Development)
# =============================================================================
FROM node:24-alpine

WORKDIR /app

# Install dependencies from the lockfile and stamp the tree so the dev
# entrypoint can tell when the bind-mounted lockfile changes.
COPY package.json package-lock.json* ./
RUN npm ci --no-audit --no-fund \
 && cat package.json package-lock.json | sha256sum | cut -d' ' -f1 > node_modules/.dep-stamp

# Copy application code
COPY . .

# Keep the dependency tree in sync with the bind-mounted package files.
COPY entrypoint.dev.sh /usr/local/bin/entrypoint.dev.sh
RUN chmod +x /usr/local/bin/entrypoint.dev.sh

EXPOSE 3000

# Development mode: start Vite dev server with HMR
ENTRYPOINT ["/usr/local/bin/entrypoint.dev.sh"]
CMD ["npm", "run", "dev"]
