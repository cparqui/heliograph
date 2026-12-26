FROM mcr.microsoft.com/playwright/python:v1.49.0-noble
RUN pip install --no-cache-dir --break-system-packages playwright==1.49.0
COPY hg_browser.py /opt/heliograph/hg_browser.py
ENV PYTHONPATH=/opt/heliograph
