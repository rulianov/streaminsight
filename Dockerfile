FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/streamscope
COPY . .
RUN pip install --no-cache-dir . && mkdir -p /var/lib/streamscope /etc/streamscope
COPY config.example.json /etc/streamscope/config.json
EXPOSE 8098
VOLUME ["/var/lib/streamscope", "/etc/streamscope"]
CMD ["streamscope", "--config", "/etc/streamscope/config.json"]
