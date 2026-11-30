FROM node:22-alpine AS build
WORKDIR /workspace/apps/patient
COPY apps/shared/clinical-strings.ts ../shared/clinical-strings.ts
COPY apps/patient/ ./
RUN npm install --no-audit --no-fund && npm run build

FROM nginx:1.28.0-alpine
RUN apk add --no-cache jq
COPY --from=build /workspace/apps/patient/dist/ /usr/share/nginx/html/
COPY apps/patient/nginx.conf /etc/nginx/templates/patient.conf.template
COPY --chmod=755 apps/patient/scripts/nginx-entrypoint.sh /usr/local/bin/patient-entrypoint
EXPOSE 3200
ENTRYPOINT ["/usr/local/bin/patient-entrypoint"]
