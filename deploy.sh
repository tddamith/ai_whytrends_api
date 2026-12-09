sudo docker build -t ai_whytrends_api .
 docker run --detach -p 5003:8000\
     --env VIRTUAL_HOST=api.api.getbuzzwhy.com \
     ai_whytrends_api

