FROM python:3.11-slim

WORKDIR /app

# Install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Optional: install watchdog for folder monitoring
RUN pip install --no-cache-dir watchdog

# Copy application code
COPY app.py immich_client.py utils.py upload_handler.py state_store.py watch_service.py ./

# Create data directory for cache
RUN mkdir -p /app/data/cache

# Expose Flask port
EXPOSE 5000

# Run the application
CMD ["python", "app.py"]
