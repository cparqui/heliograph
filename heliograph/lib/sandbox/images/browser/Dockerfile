FROM mcr.microsoft.com/playwright/python:v1.49.0-noble
RUN pip install --no-cache-dir --break-system-packages playwright==1.49.0 \
    PyYAML==6.0.2 fastapi==0.115.6 uvicorn==0.34.0 Jinja2==3.1.5 httpx==0.28.1 \
    pytest==8.3.4
COPY hg_browser.py /opt/heliograph/hg_browser.py
ENV PYTHONPATH=/opt/heliograph
