# AWS simulation: CPU cap sweep (measure_throughput.py, 200-token answers, 4 slots)

| llama-server CPU cap | threads | single tok/s | TTFT single | aggregate tok/s (4 at once) | s/request at full load | max rate (req/s) |
|---|---|---|---|---|---|---|
| **1.0** | **1** | **20.1** | 166 ms | **32.7** | **24.5** | **0.16** |
| 1.5 | 2 | 27.5 | 64 ms | 56.5 | 14.2 | 0.28 |
| 2.0 | 2 | 37.3 | 51 ms | 75.8 | 10.6 | 0.38 |
| none (laptop) | 4 | 46.6 | 115 ms | 111 | 7.2 | 0.56 |
| *Fargate 4 vCPU (course notebook)* | 4 | *12.8–22.9* | *188 ms* | *19–33* | *25.8* | *0.10–0.17* |

1 CPU / 1 thread lands inside the Fargate range, so it is the `make up-aws-sim` preset.
