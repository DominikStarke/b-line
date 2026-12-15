# How we quantized Qwen4-35B-A3B for the B70 (and what we tried)

## What the live build uses

| Part | Format | Why |
|---|---|---|
| Routed experts (40 layers x 256) | int4, group 128, round-to-nearest (`bake.sh rtn`, ~1 min on CPU) | the bulk of the bytes; this engine's fastest expert path |
| Dense trunk (attention / QSA, Gated DeltaNet in/out projections, shared expert, hyper-connection mixers) | BF16 on disk, converted to int8 per row when the server loads it | half the bytes of BF16 for a small quality cost (below) |
| Engram / per-layer embedding table (20.5B params) | int8 per row with an fp32 scale (rel. error 0.65 %), kept in host RAM | 16 rows read per token, so RAM is fine |
| lm_head | int8 per row | runs at ~92 % of the card's bandwidth |
| Router, shared-expert gate, indexer, conv, norms | BF16 | tiny and sensitive |

## Quality on real Qwen4 chat text

Measured against the BF16 model on 8 held-out chat windows (5,464 Qwen4 tokens, BF16 perplexity 4.30), full model,
CPU harness. Lower KL is closer to BF16; "same top token" is how often the quantized model picks the BF16 model's
next token.

| Version | Experts | KL mean | Same top token |
|---|---|---:|---:|
| **Live (this cookbook)** | int4 g128 round-to-nearest | 0.061 | 91.6 % |
| Ours, Hadamard-rotated group-16 GPTQ, generic calibration | int4 g16 | 0.040 | 92.7 % |
| Ours, rotated group-16, best | int4 g16 | 0.043 | 92.5 % |
| Sergio's XeBit4, complete model ([SergiioB](https://huggingface.co/SergiioB/Qwen4-35B-A3B-XeBit4)), HC + lm_head int8 | int4 g16 + 4-bit trunk | 0.056 | 91.4 % |
| Sergio's XeBit4, experts only (rest as live) | int4 g16 | 0.039 | 93.1 % |

![Same top token as BF16 for five 4-bit versions of Qwen4-35B-A3B: SergiioB XeBit4 experts only 93.1 % (KL 0.039), ours rotated group-16 generic calibration 92.7 % (KL 0.040), ours rotated group-16 best 92.5 % (KL 0.043), live build int4 group 128 91.6 % (KL 0.061), SergiioB XeBit4 complete model 91.4 % (KL 0.056)](images/quant-quality.png)

What we learned:

- **The experts decide most of the error.** Keeping the hyper-connection mixers or the whole trunk in BF16 instead
  of int8 moved KL by about 5 %, inside the noise, and would cost about 10 % speed. Once the experts are 4-bit, the
  int8 trunk adds only ~11 % on top.
- **Group-16 rotated experts are closer to BF16** (KL 0.040 vs 0.061), but they did not answer better on real work:
  on our question bank (315) and coding set (108) the group-16 version scored 255 / 86 against live's 261 / 89,
  inside run-to-run noise, and it ran **14 % slower** (382 vs 443 tok/s on 2 cards) because the group-16 kernels read
  more scale bytes. So the live build keeps round-to-nearest group 128.
- **Sergio's XeBit4** has the best experts we measured, but its 4-bit trunk takes back most of the gain, and our
  engine cannot load his format at full speed yet. Credit and thanks to SergiioB for publishing it.
- **Chat-calibrated, rotated group-128 experts (redone with Qwen4's own tokenizer):** on held-out chat text its
  error is 37 % lower than live (KL 0.033 vs 0.052 on assistant tokens, same top token 92.3 % vs 89.9 %), but on the
  two cards it answered no better (question bank 253 vs 254 of 315, code 91 vs 88 of 108) and ran 4-15 % slower
  (426 vs 443 tok/s for one user, 966 vs 1,133 total at 16). So the live build keeps round-to-nearest group 128.
  Details in [UPDATES.md](../UPDATES.md).

## The official FP8 checkpoint, for comparison

Qwen's own FP8 release keeps 809 modules in BF16 (430 of them DeltaNet / hyper-connection parts) and puts only the
routed experts (128x128 blocks) and the engram table (one per-tensor scale) in FP8. On our harness its engram
format has about 4x the weight error of our int8 rows, but with 4-bit experts in place the difference disappears.

## Q8 experts option

**Status: measured on two cards (5 Dec 2026)**: see "Measured on two cards" at the end of this section. The CPU
quality table, the estimates and the bake check below are from before that window and stay as they were. The pre-baked
files: [nxtlvltech/Qwen4-35B-A3B-B-Line-int8](https://huggingface.co/nxtlvltech/Qwen4-35B-A3B-B-Line-int8);
`scripts/install.sh --bits 8` downloads them ([install.md](install.md)).

An optional second expert format for people who want answers closer to the BF16 model, at some speed and KV room:

| Part | Live build | Q8 experts option |
|---|---|---|
| Routed experts | int4, group 128, round-to-nearest | **int8, one scale per output row, round-to-nearest** (W8A16: bf16 activations) |
| Everything else (trunk, engram table, lm_head, KV) | as above | the same |

The int8 rule is the one the server already uses for the trunk at load (`quantize_i8_rows`): per output row, scale =
largest |weight| / 127 (fp32), codes rounded to nearest, clamped to +-127. The kernels widen each code to bf16 exactly and
sum in one fp32 chain per k part, then apply the row scale once: the trunk's own int8 GEMM arithmetic.

### Quality (CPU, BF16 reference, experts only)

Same harness and windows as the table above (8 held-out chat windows, 5,464 positions; 4 windows of public plain text,
2,732 positions); only the routed experts differ from BF16. The int4 row reproduces the live number above.

| Experts | KL, chats | Same top token, chats | KL, plain text | Same top token, plain text |
|---|---:|---:|---:|---:|
| int4 g128 (live) | 0.0615 | 91.56 % | 0.0334 | 95.28 % |
| **int8 per row (this option)** | **0.0158** | **95.97 %** | **0.0061** | **97.99 %** |
| int8 per group of 128 | 0.0145 | 95.83 % | 0.0057 | 98.06 % |
| int16 per row (a control, not an option) | 0.0029 | 98.70 % | 0.0017 | 99.09 % |

- int8 cuts the experts' KL by about 4x (chats) to 5.5x (plain text). Per-group int8 has better weights but is no
  better at the model level (inside the spread of 8 windows), so the option uses the simpler per-row format.
- The int16 control shows the model's own floor: even tiny expert changes grow through the layers (most likely near-tied
  expert picks flipping), so no expert format gets much below KL 0.003 here.
- The served model adds the int8 trunk, int8 lm_head and int8-v4 KV on top. Expected on the cards: KL about 0.012-0.022
  against the live build's 0.0445 (the cookbook's 2,048-token check), same top token about 95 % against 92.0 %.
  Measured: 0.0272 and 94.5-94.8 % (below).

### Memory

| | int4 (live) | int8 experts |
|---|---:|---:|
| One expert, one card's half (two cards) | 811,008 bytes | 1,583,104 bytes |
| All 10,240 experts, per card on two cards | 7.73 GiB | 15.10 GiB |
| KV pool with `serve-2card.sh` (auto) | 3.41M tokens (measured) | 1,853,568 tokens (measured; estimate ~1.72M): 7 chats of 262K, or one 1M chat |
| KV pool, prompt-read switches off | 3.96M tokens (measured) | ~2.27M tokens (estimate) |
| Baked folder on disk | ~57 GiB | ~86 GiB |

**One card works, slower**: the int8 experts alone take 30.1 GiB of the B70's 31.3 GiB, so on one card 4,638 of the
10,240 stay on it (2,780 more are lent into free KV pages) and the rest are read from host RAM over PCIe. The engine
needs `XEN_W8_ONE_CARD=1` for that (`serve-1card.sh` sets it for an 8-bit model): measured 10 Dec 2026 (rc7.1) 152 tok/s for 1 user,
186 tok/s together for 4 users and 171 for 16 users on one B70 (5 Dec: 142 and 183), against 364 on two cards and 334 for the int4 bake
on one card. Host RAM: about 30 GB of experts + the 21 GB table. Two 24 GB cards (B60) are not measured.

### Expected speed, two cards (estimate)

Decode reads every expert a step touches once, so int8 reads about twice the expert bytes. From bytes per step and the
measured routing (32.5 different experts per layer in a one-user verify step, 114.6 at 16 users):

| Case | int4 (measured) | int8 (estimate) |
|---|---:|---:|
| 1 user, DFlash 2 drafter | 443 tok/s | 363-391 tok/s (-12 to -18 %) |
| 16 users, total | 1,122 tok/s | 860-950 tok/s (-15 to -23 %) |
| 1 user, no drafter | 186 tok/s | 170-176 tok/s |
| Prompt read | 10,850-11,270 tok/s | about the same (+-10 %) |

Measured (below): 1 user 364 tok/s, inside the estimate; at 16 users 801 against the int4 build's 839 in the same
session, on a box busy with other servers, so not comparable with the 1,122 above.

### Bake and serve

```bash
BITS=8 SRC=~/models-src/Qwen4-35B-A3B OUT=~/models/qwen4-35b-a3b-w8 scripts/b70/bake.sh   # CPU only
CARDS=0,1 MODEL=~/models/qwen4-35b-a3b-w8 DRAFTER=~/models-src/Qwen4-35B-A3B-Dflash2 scripts/b70/serve-2card.sh
```

`PLE=<an earlier bake's work folder>/ple` reuses its engram table instead of making it again. The bake writes per layer
`experts-LNN.safetensors` (per expert `weight` I8 [n][k] and `weight_scale` F32 [n], metadata `xenithium_expert_format
w8r1`), a `quantization_config` with `bits 8`, `group_size -1`, `packing_format xenithium:w8-row`,
`xenithium_expert_format w8r1`, and two-card packs `native/experts-LNN.w8r1.tp2`. The server reads the format from the
config; `--decode-moe` / `--prefill-moe` `auto`, `w8a16` and `w4a16` (bf16 activations) all run it.

**Four cards (TP4)**: int8 experts run on four cards too (`--tp 4`, presets `swift-qwen4-w8.env` /
`swift-qwen4-w8.tp4.env` for `~/models/swift-qwen4-w8`): each card holds a quarter of every expert's columns
(795,648 bytes a blob; 2,560 blobs per card = 7.53 GiB, every expert fits), the decode runs the W8 wide 64- / 128-row
shapes on four cards too (TP4 default 64 rows like int4; one and two cards keep the 4-32-row shapes and refuse wider
steps) and the prompt reads the 128-column W8 blocks (`gate_up_w8_blk<8, …>`, `down_w8_blk<2>` at one 128-k group).
There are no TP4 native packs yet: the load packs from the checkpoint (measured 23.7 s with `swift-qwen4-w8`). The KV
cache is the int4 bake's (`--kv-split heads` by default, 4 slots x 524,288 on the preset). Measured on 4 x Arc Pro B60
(14 Dec 2026): load 23.7 s; decode median 5.85 ms a step for one user without the drafter, prompt read ~3,700 tok/s at a
1.1 K prompt; answers as the int4 bake. The TP4 preset runs the DFlash 2 drafter by default: 296.8 t/s single stream,
846 t/s total at 16 streams.

Refused with int8 experts (clear messages at start): one card (above), `--decode-moe w4a8`,
`--prefill-moe w4a8 | w4a16-fast`, the CPU path for cold experts (`--moe-cpu`), the MTP drafter (DFlash 2 is unaffected),
steps above 32 rows on one or two cards. Older builds refuse the int8 bake (they stop at its `group_size -1`); this build refuses a config that does not match its expert
files, a format version it does not know, expert files of mixed bakes, and `native/` packs of the other format.

### The bake, checked on the CPU

Our bake (64-core EPYC host, `THREADS=16`, the BF16 source in the page cache): 2 minutes, 92.6 GB written (86.2 GiB:
experts 32.3 GB, two-card packs 32.4 GB, engram table 21.1 GB, trunk 6.7 GB). `xenithium-inspect` validates it and
budgets 15.06 GiB of experts per card on two cards (every expert fits) and 6,930 of 10,240 on one card at 1M context
(its budget leaves out vision, the drafter and the graphs, so fewer fit when served).
`xenithium-bake check-layout --bits 8` (layers 0 and 39, 8 experts each): the files' codes and scales equal the bake's
math, 1.3-1.7 % weight error against BF16. The quality harness run on the baked files: every layer's weights equal the
in-memory int8 rule bit for bit, and every number of the run equals the in-memory int8 run's: KL 0.0158 / same top
token 95.97 % on our chats, 0.0061 / 97.99 % on plain text (the int8 row of the table above).

### Measured on two cards (5 Dec 2026)

Two Arc Pro B70 of our box, compute-runtime 26.44, int4 and int8 in one session. Other
servers ran on the box's other cards (about 1.3 kW in all), so the speeds of both builds are below the quiet-box ones
above; compare the two columns with each other.

1. Exactness: the `moe` gate's W8 sections pass 628 / 628 (bit-exact against `dense_gemm`'s int8 path and against
   exact sums; prefill against decode; row shapes, two cards, run to run) after the fixes in CHANGES.md. The card KL
   check gives bit-identical per-chunk results at 1 and at 4 rows per step.
2. Against BF16 on the cards (2,048 tokens): KL 0.0272 (int4 0.0445), same top token 94.5-94.8 % (int4 92.0 %),
   perplexity 3.81 (int4 3.84; BF16 3.80). The plan's marks were KL <= 0.022 and same top token >= 94.5 %: the top
   token meets its mark, the KL does not (39 % below int4's, where we estimated 50-73 %).
3. Memory: the auto KV pool holds 1,853,568 tokens on two cards (int4 3,406,656).
4. Speed, tokens per second:

   | Users | int4 | int8 |
   |---|---:|---:|
   | 1 | 424 | 364 (0.86x) |
   | 4 at once, total | 675 | 595 |
   | 16 at once, total | 839 | 801 |

   Long prompts: not measured.
5. Answers (temperature 0.6, effort `xhigh`, thinking budget 6,144, 0 errors): question bank 253 / 315 (int4 253),
   coding set 86 / 108 (int4 87). The same within run-to-run noise: closer to BF16 on the numbers, not measurably better
   on these tests.
6. One card, tried with `XEN_W8_ONE_CARD=1`: 4,638 of the 10,240 experts fit on the card, 1 user 152 tok/s, 4 users together 186 tok/s, 16 users together 171 tok/s (measured 10 Dec 2026 on rc7.1; 5 Dec: 142 / 183; `XEN_Q38_TP=1 XEN_W8_ONE_CARD=1 XEN_RESERVE=1.6 XEN_PREFILL_CHUNK=4096`, which `serve-1card.sh` sets). Supported; two cards are faster (364).

Raw logs: not published.
