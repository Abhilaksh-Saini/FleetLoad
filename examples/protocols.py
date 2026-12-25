"""WebSocket and gRPC targets. gRPC needs: pip install fleetload[grpc]"""
import fleetload as fl

# WebSocket: each VU keeps one connection; one request = one message out, one reply in.
fl.run(fl.Test("wss://staging.example.com/ws", vus=100, duration="30s", body='{"op":"ping"}'))

# gRPC unary: body is the serialized protobuf request (bytes), target is host:port/Service/Method.
fl.run(fl.Test("grpcs://staging.example.com:443/pkg.Service/Method", vus=50, duration="30s",
               body=b"\x0a\x03abc", headers={"x-request-source": "fleetload"}))

# Open loop: hold 500 req/s no matter how slow the target gets.
fl.run(fl.Test("https://staging.example.com/api", mode="open", rate=500, duration="60s"))
