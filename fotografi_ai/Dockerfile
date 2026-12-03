# Debian (ikke Home Assistants Alpine-base), fordi onnxruntime kun findes til glibc
FROM docker.io/library/python:3.12-slim-bookworm

ENV PIP_NO_CACHE_DIR=1 PYTHONUNBUFFERED=1 MODELLER=/modeller

RUN pip install "onnxruntime>=1.18,<2" "onnx>=1.15" "opencv-python-headless>=4.9" "numpy>=1.26,<3" \
        "pillow>=10" "pillow-heif>=0.16" "aiohttp>=3.9"

# Modellerne hentes én gang, når tilføjelsen bygges:
#  - InsightFace buffalo_s: det_500m (finder ansigter) og w600k_mbf (genkender ansigter)
#  - YOLOX-S (finder dyr, Apache-2.0)
COPY hent_modeller.py /hent_modeller.py
RUN python /hent_modeller.py && rm /hent_modeller.py

COPY app /app
WORKDIR /app
CMD ["python", "/app/server.py"]
