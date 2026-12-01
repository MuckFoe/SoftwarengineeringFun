# Static page

One HTML file, served by nginx. Start in this directory: `cd ~/samples/static-page`

## Build and start

```sh
docker build -t static-page .
docker run -d --rm --name static-page -p 8080:80 static-page
```

Open port 8080 in the browser view.

## Stop

```sh
docker stop static-page
```
