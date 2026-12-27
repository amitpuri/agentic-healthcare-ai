FROM python:3.11-slim

LABEL maintainer="Healthcare AI Team"
LABEL description="Autogen Healthcare FHIR Agent System"

# Set working directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better caching
COPY ./autogen_fhir_agent/requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Copy shared modules first
COPY ./shared /app/shared

# Copy application code
COPY ./autogen_fhir_agent /app

# Create necessary directories and drop root privileges
RUN groupadd -r appuser && useradd -r -g appuser appuser && \
    mkdir -p /app/logs /app/data /app/reports && \
    chown -R appuser:appuser /app
USER appuser

# Set environment variables
ENV PYTHONPATH="${PYTHONPATH}:/app:/app/shared"
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# Expose port
EXPOSE 8001

# Health check
HEALTHCHECK --interval=30s --timeout=30s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8001/health || exit 1

# Run the application
CMD ["python", "main.py"] 