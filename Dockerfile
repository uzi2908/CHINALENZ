FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Optional: a browser for sites built with JavaScript (adds about 1 GB)
ARG INSTALL_BROWSER=false
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/browsers
RUN if [ "$INSTALL_BROWSER" = "true" ]; then pip install --no-cache-dir playwright && playwright install --with-deps chromium; fi
# Offline translation model (about 80 MB) and the font for PDF exports (about 20 MB). Files already in models/ are used; the rest is downloaded.
# This step comes before the code, so changing the code does not download it again.
COPY models models
RUN python models/get.py
COPY app app
COPY seed seed
RUN useradd --system --create-home app
USER app
# Dashboard and collector together; docker-compose.yml runs them as two containers instead
CMD ["python", "-m", "app.start"]
