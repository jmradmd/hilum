FROM node:22-alpine AS build
WORKDIR /build/apps/clinician
COPY apps/shared/ ../shared/
COPY apps/clinician/ ./
RUN npm install --no-audit --no-fund && npm run build

FROM nginx:1.28.0-alpine
RUN apk add --no-cache jq
COPY --from=build /build/apps/clinician/dist/ /usr/share/nginx/html/
COPY apps/clinician/nginx.conf /etc/nginx/clinician.conf.template
COPY --chmod=755 apps/clinician/scripts/nginx-entrypoint.sh /docker-entrypoint.d/40-clinician.sh
EXPOSE 3100
