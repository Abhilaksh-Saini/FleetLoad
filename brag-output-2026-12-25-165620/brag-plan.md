# FleetLoad launch video plan

## Angle

FleetLoad is a distributed load test that tells the truth when the target or the test is unhealthy.

## Hook

`LOAD TEST. NO BLIND SPOTS.` appears first over a terminal window with worker nodes.

## Visual identity

- Dark navy background: `#07111F`
- Cyan: `#42D3FF`
- Green: `#63E6A6`
- Orange: `#FF9F43`
- Typography: Segoe UI

## Scene storyboard

| Seconds | Scene | On-screen |
|---|---:|---|
| 0-3 | Hook | `LOAD TEST.` / `NO BLIND SPOTS.` |
| 3-7 | Reveal | Python API and `fl.run(...)` |
| 7-11 | Workers | Local, Docker, LAN, SSH workers split the load |
| 11-15 | Result | Histograms merge; PASS/FAIL/INCONCLUSIVE verdict |
| 15-20 | Safety | Production guardrails, mTLS, rebalancing and SQLite reports |

The poster is the settled 17.5-second safety/result frame.
