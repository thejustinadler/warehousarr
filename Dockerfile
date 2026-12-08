FROM python:3.12-slim
WORKDIR /opt/warehousarr
COPY warehouse.py recovery.py index.html style.css app.js logo.svg demo.json ./
RUN mkdir /state && chown 65532:65532 /state
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 65532:65532
EXPOSE 8766
ENTRYPOINT ["python","warehouse.py"]
