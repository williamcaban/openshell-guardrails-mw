# Latency and load

[Back to the README](../README.md). Measured in sandboxes on a shared cluster; treat the numbers as indicative.

## Added latency
Input check with the real judge, 30 calls over `oc port-forward`: NeMo alone p50 744 ms, p95 760 ms; through the middleware p50 749 ms, p95 757 ms. With regex rails only, sandbox requests took about 60 ms with or without the middleware.

## Regex rails, 2 replicas, sandbox
8, 32 and 64 concurrent denied bodies all answered correctly; p50 0.11 / 0.30 / 0.53 s, max 0.94 s.

## Tool history, real judge, growing clean session, 5 s per-call timeout, sandbox
| Tool exchanges | `together` | `per_exchange` |
|---|---|---|
| 1 to 3 | 2.8, 3.5, 4.4 s | 3.0, 3.6, 3.4 s |
| 4 and more | denied at 5 s (`middleware_failed`) | 2.4 to 3.7 s up to 12 |

`per_exchange` with nothing cached: 8 exchanges 4.1 s, 16 took 6.9 s, 32 was denied at 10 s (the registration `timeout`) and passed on retry in 2.1 s.

0.3.0 runs every check of a request in parallel (conversation and exchanges together). `per_exchange` with nothing cached, two runs each, same judge on a different day: 1 exchange 1.6 / 2.2 s, 2: 2.4 / 1.9 s, 3: 2.0 / 2.0 s, 8: 4.0 / 3.6 s, 16: 5.6 / 5.9 s. The judge is shared, so compare trends, not single values.

## Concurrency with the real judge (one request = input check plus one tool exchange), sandbox
| Concurrent requests | 5 s timeout, two runs (allowed / sent) | 20 s timeout, one run |
|---|---|---|
| 1 | 1/1 (second run) | 1/1 |
| 4 | 4/4, then 2/4 | 4/4 |
| 8 | 0/8, then 8/8 | 8/8, max 6.1 s |
| 16 | 0/16, 0/16 | 16/16, max 7.1 s |

All requests were safe; every one not allowed was a fail-closed denial. Some allowed requests got 429 from the public echo (inferred upstream rate limit). Judge calls logged by NeMo during the later runs: p50 1.5 s, p95 9.6 s, max 19.7 s. The judge is a single shared model, so results vary between runs. Size `GUARDRAILS_TIMEOUT_S` and the registration `timeout` to your judge's tail latency.
