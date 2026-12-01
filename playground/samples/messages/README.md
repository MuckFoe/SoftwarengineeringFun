# Messages

A sender and a receiver in two terminals. Both containers are on one network of their own,
where the sender finds the receiver by its name.
In each terminal, start in this directory: `cd ~/samples/messages`

## Build and create the network

```sh
docker build -t messages .
docker network create messages
```

## Terminal 1: the receiver

```sh
docker run -it --rm --name receiver --network messages messages python receiver.py
```

## Terminal 2: the sender

```sh
docker run -it --rm --name sender --network messages messages python sender.py
```

Type a message and press Enter: it appears in terminal 1. Ctrl+C stops each of them.

## Clean up

```sh
docker network rm messages
```
