# Stage 1: Build the React application
FROM node:24-alpine@sha256:116b800c3754b440ee0aa3ed2f20f5bf3d99a554bfd9adeea09ea8017f6e85f5 AS builder

# Set working directory
WORKDIR /app

# Copy package.json and lock files
COPY package*.json ./

# Install dependencies reproducibly from the committed package-lock.json
RUN npm ci

# Copy the rest of the application source code
COPY . .

# Build the application for production
RUN npm run build


# Stage 2: Serve the application with Nginx
FROM nginx:1.27-alpine@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10

# Copy the build output from the builder stage
COPY --from=builder /app/dist /usr/share/nginx/html

# Copy nginx config template (envsubst ersetzt CHATTERBOX_TTS_PORT beim Start)
COPY nginx.conf.template /etc/nginx/templates/default.conf.template

# Default Chatterbox TTS Port
ENV CHATTERBOX_TTS_PORT=4123

# envsubst soll nur CHATTERBOX_TTS_PORT ersetzen, nginx-Variablen nicht
ENV NGINX_ENVSUBST_FILTER=CHATTERBOX_TTS_PORT

# Expose port 80
EXPOSE 80

# Start Nginx
CMD ["nginx", "-g", "daemon off;"]
