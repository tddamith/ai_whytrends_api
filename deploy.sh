sudo docker build -t ccc_client_api .
 docker run --detach -p 5001:8000\
     --env VIRTUAL_HOST=api.creditcardoffers.lk \
     ccc_client_api

