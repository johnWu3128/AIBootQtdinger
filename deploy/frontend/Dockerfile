ARG FRONTEND_BASE=ghcr.io/brokermr810/quantdinger-frontend:latest
FROM ${FRONTEND_BASE}
# Keep the upstream compiled application; only add a reproducible navigation entry.
COPY 40-follow-nav.sh /docker-entrypoint.d/40-follow-nav.sh
COPY brand.js /usr/share/nginx/html/brand.js
RUN sed -i 's/\r$//' /docker-entrypoint.d/40-follow-nav.sh && chmod +x /docker-entrypoint.d/40-follow-nav.sh
