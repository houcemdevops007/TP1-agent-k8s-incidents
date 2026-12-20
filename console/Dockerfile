# Image de la console ET de l'opérateur (deux conteneurs du même pod, deux commandes).
# Construite depuis la racine du dépôt : elle réutilise le code de l'agent (dossier agent/app).
#   docker build -f console/Dockerfile -t $IMAGE_CONSOLE .
FROM python:3.12-slim
WORKDIR /srv
ENV PYTHONPATH=/srv
COPY console/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY agent/app ./app
COPY console ./console
USER 65534
EXPOSE 8080
# par défaut : la console web ; l'opérateur utilise une autre commande (voir 05-console.yaml)
CMD ["uvicorn", "console.web:app", "--host", "0.0.0.0", "--port", "8080"]
