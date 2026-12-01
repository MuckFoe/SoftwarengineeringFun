import socket

# On a user-defined network, a container's name is its address.
try:
    with socket.create_connection(("receiver", 9000)) as receiver:
        while True:
            receiver.sendall(input("> ").encode() + b"\n")
except (KeyboardInterrupt, EOFError):
    print("Stopped")
except OSError as error:
    print(f"No connection to the receiver: {error}")
