FROM node:22-bookworm
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --omit=dev
COPY server.js auth.js ./
ENV NODE_ENV=production
USER node
CMD ["node", "server.js"]
