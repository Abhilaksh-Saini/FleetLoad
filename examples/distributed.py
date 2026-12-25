"""Mix every kind of worker in one run. Remove the lines you don't have.

Tokens: pass token="..." or set FLEETLOAD_TOKEN. Never commit them.
"""
import fleetload as fl

test = fl.Test("https://staging.example.com/api/items", kind="load", vus=400, duration="5m",
               thresholds={"p95_ms": 400, "error_rate": 0.01})

result = fl.run(test, workers=[
    fl.local(4),                                                  # this machine
    fl.host("https://192.168.1.20:8800", ca_file="worker-ca.pem"),  # laptop / Raspberry Pi (TLS)
    fl.docker(2),                                                 # isolated containers
    fl.ssh("deploy@vps.example.com"),                             # VPS through an SSH tunnel
])
print(result.verdict, result.summary["p95_ms"])
