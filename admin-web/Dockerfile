# 管理后台 SPA 独立镜像（模式 B，spec 07 §8.1）
# 构建：docker build -f admin-web/Dockerfile --build-arg VITE_API_BASE=https://api.example.com -t ra-admin-web .
FROM node:22-alpine AS build
WORKDIR /app
COPY package*.json ./
RUN npm ci --no-audit --no-fund
COPY . .
# 模式 B：admin.<domain> 独立域名托管时传 VITE_BASE=/ 与 VITE_API_BASE=https://api.<domain>
ARG VITE_BASE=/
ENV VITE_BASE=$VITE_BASE
RUN npm run build

FROM nginx:alpine
COPY --from=build /app/dist /usr/share/nginx/html
COPY nginx.conf /etc/nginx/conf.d/default.conf
EXPOSE 80
