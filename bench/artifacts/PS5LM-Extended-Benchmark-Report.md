# PS5LM-Extended: Initial multi-needle retrieval benchmark

*Vibe-coded on Linux. Powered by a PlayStation. Driven by curiosity.*

**Run date:** 2026-12-11. **Status:** exploratory, single-model, single-system benchmark.

## Summary

With a configured native context window of 16,384 tokens, Extended mode recovered all 12 target facts across three oversized synthetic documents that Direct mode rejected with context overflow. Extended used nine inference calls per oversized document and averaged 572.9 seconds per trial.

Across all six tested sizes, each mode retrieved 60 of 72 target facts (83.3%). Extended did not improve overall accuracy in this test: its short/medium-input multi-task route lost facts that Direct recovered. Its long-document route recovered all 48 target facts across 12 trials.

## Setup and methodology

- Model: `Huihui-Qwen3.8-27B-abliterated-GSQ-RCO-IQ3_XXS.gguf` (served filename); the earlier model metadata inspection reported IQ3_S as the actual quantization. Native context: 16,384 tokens, as reported in the earlier setup.
- Inference: PS5LM, host HTTP transport, no bridge request-size cap.
- Custom synthetic four-needle retrieval task, seed `20261211`, six nominal document sizes, three trials per size per mode (36 trials, 18 paired inputs).
- The reported design uses identical seeded inputs and fresh state for each mode. The implementation was not supplied for independent inspection.
- Score: exact-match retrieval as recorded by the benchmark. Overflow failures remain in the denominator and receive zero.
- All trial rows are present, JSON metadata marks the run as non-simulated (`fake: false`), and CSV values match JSON values. This verifies internal consistency of the supplied artifacts, not independent execution or scoring code.
- Recorded prompt tokens for Extended are cumulative across requests, not unique document tokens. Nominal sizes are estimates, not exact tokenizer-measured input lengths.

## Retrieval accuracy and wall-clock performance

| Nominal size | Mean Direct prompt tokens | Direct accuracy | Extended accuracy | Direct mean time (s) | Extended mean time (s) | Extended calls/trial |
|---:|---:|---:|---:|---:|---:|---:|
| 4,096 | 2,791 | 100% | 75% | 28.3 | 90.2 | 4 |
| 8,192 | 5,382 | 100% | 25% | 96.3 | 214.6 | 4 |
| 12,288 | 7,976 | 100% | 100% | 161.1 | 227.0 | 4 |
| 16,384 | 10,587 | 100% | 100% | 213.9 | 276.0 | 5 |
| 24,576 | 15,683 | 100% | 100% | 317.3 | 481.2 | 7 |
| 32,768 | Unavailable (overflow) | 0% | 100% | 0.1 | 572.9 | 9 |

![Retrieval accuracy](ps5lm_extended_accuracy.png)

![Processing time](ps5lm_extended_latency.png)

## Aggregate results

| Metric | Direct | Extended |
|---|---:|---:|
| Correct target facts | 60/72 | 60/72 |
| Overall retrieval accuracy | 83.3% | 83.3% |
| Successful requests/trials (status ok) | 15/18 | 18/18 |
| Context overflow trials | 3 | 0 |
| Perfect retrieval trials | 15/18 | 12/18 |
| Inference calls, including rejected attempts | 18 | 99 |
| Reported prompt tokens (available counts) | 127,259 | 261,914 |
| Reported completion tokens (available counts) | 1,444 | 11,046 |
| Sum of recorded trial wall times | 2,451.0 s | 5,585.6 s |

Total recorded trial wall time: **8,036.6 seconds (2 h 13 min 57 s)**. This excludes any unrecorded time between trials.

## Interpretation

- Direct recovered 60/60 facts in its 15 accepted trials; Extended recovered 48/60 on those same document-size groups (80%).
- Extended's `multi` route recovered 12/24 target facts (50%); its `long` route recovered 48/48 (100%).
- At the largest nominal size, Direct overflowed all three times (0.1 s per attempt); Extended recovered all 12 facts. Extended trial times were 730.6, 473.0 and 515.1 seconds.
- No incorrect target entries were flagged by the benchmark, but this does not establish that every output was hallucination-free.
- The 24K nominal group corresponds to a mean of approximately 15,683 actual prompt tokens in Direct. Actual original input token counts for the rejected 32K nominal requests were not recorded. Do not describe these as verified 32,768-token documents.

## Limitations and next steps

This is a custom synthetic retrieval benchmark, not an official RULER score, a general intelligence benchmark, or proof of an enlarged native context window. Three trials per length are insufficient for broad generalization. The baseline is the existing Direct path; alternative chunking/retrieval baselines and matched-compute tests are not included. Extended uses more computation. Raw answers, tokenization of original oversized documents, sampling settings, and individual inference logs were not supplied in the four result artifacts, so independent verification of exact scoring and experimental controls requires the benchmark source and audit logs.

Preserve this run as the original baseline. Investigate the multi-task routing and synthesis omissions; prefer single-pass retrieval when the entire input safely fits, and retain long-document processing when necessary. Re-run the unchanged suite and use new seeds for confirmation. Record original tokenizer-measured document lengths independently of cumulative inference usage.

## Optional hardware observations

Separate PS5LM console photographs supplied during the run show representative hourly averages around 54–55 W and 47–48°C SoC temperature, a fan setting of 19%, and 11.4/12 GB memory allocation. After the run the reported idle power was around 20 W with the model still loaded. These are console-reported observations, not independently measured or synchronized per-trial energy data. The startup energy counter includes earlier activity and is not a benchmark energy total.

## Reproduction and public data

The reported benchmark entry point is `python3 bench/multi_needle.py` in the project root, using the configured local PS5LM HTTP endpoint. Use the actual benchmark source and configuration to reproduce the run. Preserve raw JSON and CSV results; sanitize machine-specific paths and private network addresses from public copies. Keep simulated data separate.

