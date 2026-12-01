import socketserver


class Receiver(socketserver.StreamRequestHandler):
    def handle(self):
        print("A sender joined", flush=True)
        for line in self.rfile:
            print(line.decode(errors="replace").rstrip(), flush=True)
        print("A sender left", flush=True)


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True


try:
    server = Server(("", 9000), Receiver)
    print("Waiting for messages", flush=True)
    server.serve_forever()
except KeyboardInterrupt:
    print("Stopped")
