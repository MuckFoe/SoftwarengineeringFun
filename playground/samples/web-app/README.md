# Web app

A small Python server with two pages, a counter and a WebSocket.
Start in this directory: `cd ~/samples/web-app`

## Build and start

```sh
docker build -t web-app .
docker run -d --rm --name web-app -p 8081:8000 web-app
```

Open port 8081 in the browser view. Its log: `docker logs -f web-app`

## Stop

```sh
docker stop web-app
```
