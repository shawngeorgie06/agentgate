FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY broker/ broker/
COPY cli/ cli/
# Not root, so a flaw in the broker cannot change the program or the rest of the image.
RUN useradd --uid 1000 --no-create-home agentgate
USER agentgate
ENV PYTHONDONTWRITEBYTECODE=1
CMD ["python", "-m", "broker.main"]
