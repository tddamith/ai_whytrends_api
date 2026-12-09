sudo docker build -t ai_whytrends_api .
 docker run --detach -p 5003:8000 --env-file .env \
     --env VIRTUAL_HOST=api.getbuzzwhy.com \
     --restart unless-stopped \
     ai_whytrends_api

