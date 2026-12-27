# Local Hardware & AI Model Evaluation Report

> **Audit Date:** 2026-12-27 05:13:32 UTC
> **CRITICAL ENVIRONMENT NOTICE:** The measurements below were collected directly from the **active development VM (`devbox`)** where this agent executes. **If you intend to host RIAAN Wealth on your personal laptop/desktop/home server instead of this VM, re-run the quick audit command in Section 6 on your physical machine** so your final Ollama model tag matches your actual RAM and GPU/Apple Silicon.

---

## 1. Audited Hardware & Software Inventory (Verified Live)

| Component | Measured Value | Notes |
|---|---|---|
| **Operating System** | Ubuntu 24.04.5 LTS (`Noble Numbat`), Linux kernel `6.18.65` x86_64 | Modern LTS container/server base. |
| **CPU Model** | `Intel(R) Xeon(R) Platinum 8581C @ 2.10GHz` | Emerald Rapids server-class CPU (supports AVX-512 / AMX). |
| **Physical / Logical Cores** | **4 physical cores / 4 logical threads** (1 socket, 1 thread/core) | Adequate for API/DB/quant/backtest; modest for CPU-only LLM inference. |
| **RAM** | **15 GiB total** (`~15 GiB` available, `524 MiB` used at audit time) + **8.0 GiB swap** | Enough for stack (~2.5–3.5 GB) + ONE 7B–8B Q4 model (~5–6 GB) or 14B tight/swapping. |
| **GPU / VRAM** | **None detected** (CPU-only environment) | No CUDA / ROCm / Metal GPU acceleration available on this VM. |
| **Available Disk Space** | **98 GB total, 8.1 GB used, 85 GB available (9% used)** on `/` | Sufficient for Docker images, Postgres, Parquet data, and 2–3 quantized models (~10–20 GB). |
| **Python** | **Python 3.12.16** (`/opt/pyenv/shims/python3`) | Meets FastAPI + SQLAlchemy + NumPy/SciPy requirements. |
| **Node.js / Package Managers** | **Node v22.23.5**, npm `12.2.2`, pnpm `12.21.0`, yarn `1.22.22` | Meets React 19 / Vite 8 / Expo requirements. |
| **Docker** | **Docker 29.10.0** (`/usr/bin/docker`) | Available! |
| **PostgreSQL (`psql`/`postgres`)** | **NOT FOUND** on host | Run via Docker Compose (`postgres:16-alpine`). |
| **Redis (`redis-server`/`redis-cli`)** | **NOT FOUND** on host | Run via Docker Compose (`redis:7-alpine`). |
| **Ollama (`ollama`)** | **NOT FOUND** on host | Install on actual target host or enable optional Docker Compose profile. |
| **Git / GitHub CLI** | `git 2.56.1`, `gh 2.103.3` | Available. |

---

## 2. Memory Budget on a 15 GiB CPU-Only Host

Before picking an LLM, account for the rest of the RIAAN stack:
- OS + kernel + buffers: ~1.0–1.5 GiB
- PostgreSQL 16 + Redis 7 + FastAPI + Background Worker: ~1.5–2.0 GiB
- Backtest / CAS PDF parsing headroom: ~1.5 GiB
- **Safe RAM available for Ollama (model weights + KV cache):** **~8–10 GiB max** (leaving buffer to avoid OOM/swap thrashing).

---

## 3. Local Model Size Comparison (CPU-Only, Q4_K_M Quantization)

> *Note on numbers:* Memory/bandwidth figures are standard `llama.cpp`/Ollama engineering estimates for Q4_K_M (`~0.6–0.7 GB` per billion params + KV cache), **not** live benchmarked runs (since Ollama is not yet installed on this VM). Exact tokens/sec **must** be benchmarked during Task 5.

| Size Tier | Example Models (Ollama) | Weights RAM (Q4_K_M) | + 8K Context KV Cache | Total Runtime RAM | CPU-Only Est. Latency (4 Xeon cores) | GPU Acceleration Fit (If User Host Has GPU) | Agent Concurrency | Load Time (Cold) | Long-Running Background Fit | Feasibility on Audited VM |
|---|---|---|---|---|---|---|---|---|---|---|
| **1B–3B** | `qwen2.5:3b`, `llama3.2:3b`, `gemma2:2b` | ~1.9–2.2 GB | ~0.3–0.6 GB | **~2.5–3.0 GB** | Fast (~15–30 tok/s est.; ~3–8s per 120 tok reply) | Trivial (any 4 GB GPU) | 1 recommended (2 feasible) | ~2–4s | **Excellent** (low thermal/RAM footprint) | **Very comfortable** (ideal fallback / routing model) |
| **7B–8B** | `qwen2.5:7b-instruct-q4_K_M`, `llama3.1:8b-instruct-q4_K_M` | ~4.7–5.2 GB | ~0.8–1.5 GB | **~5.8–7.0 GB** | Moderate (~5–12 tok/s est.; ~15–45s per structured 300–450 tok output) | Great on **8 GB VRAM** or 16 GB Apple Silicon (M1–M4) | **Strictly 1** | ~5–12s | **Good** (for async EOD briefs; slow for interactive chat) | **Practical Sweet Spot** |
| **14B** | `qwen2.5:14b-instruct-q4_K_M` | ~9.0 GB | ~1.5–2.5 GB | **~10.5–12.0 GB** | Slow (~2–5 tok/s est.; ~60–180s per reply; **risk of swap** if worker runs concurrently) | Great on **12–16 GB VRAM** or 24–32 GB Apple Silicon | **Strictly 1** (pause backtests) | ~12–25s | Marginal on 15 GiB CPU; good overnight | **Borderline / Not recommended on 15 GiB VM** |
| **32B+** *(e.g. Vibe-Trading's default `qwen2.5:32b`)* | `qwen2.5:32b` | ~19–20 GB | ~3–5 GB | **~22–26 GB** | Infeasible (heavy swap thrashing / OOM) | Requires **24+ GB VRAM** or **32–64 GB Unified Memory** | N/A | N/A | **Infeasible** | **DO NOT USE on audited VM** |

---

## 4. Recommended Initial & Fallback Models

### Primary Recommended Model (Audited VM / Typical 16 GB Host)
- **Model:** **`qwen2.5:7b` (Q4_K_M quantization, ~4.7 GB)** *(or successor `qwen3:8b` Q4_K_M — verify availability & tool-calling/JSON-schema quality in Task 5 benchmark)*
- **Why:** Strong instruction following, structured JSON-schema compliance, multilingual/financial reasoning, and fits cleanly inside the ~8–10 GiB Ollama RAM envelope on a 15–16 GB host alongside PostgreSQL + Redis + FastAPI.
- **Recommended Context Window:** `num_ctx = 8192` (drop to `4096` if RAM tightens during large PDF/backtest runs).
- **Concurrency:** `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_MAX_LOADED_MODELS=1` (prevents model juggling & OOMs).
- **Keep-Alive:** `OLLAMA_KEEP_ALIVE=5m` during interactive sessions, `0` after scheduled nightly jobs so RAM is freed immediately.

### Fallback / Fast Model
- **Model:** **`qwen2.5:3b` (Q4_K_M, ~1.9 GB)** *(or `llama3.2:3b`)*
- **Why:** Ultra-low RAM (~2.5 GB), fast CPU response times, ideal for:
  - Hosts with only 8 GB RAM.
  - Lightweight deterministic-assist tasks (intent routing, query rewriting, concise notification summaries).
  - Fallback when the 7B–8B model times out or RAM pressure spikes.

### Upgrade Path (If Your Personal Host Has More Hardware)
- **16–24 GB VRAM GPU or 32 GB+ Apple Silicon:** Upgrade primary to **`qwen2.5:14b` / `qwen3:14b` (Q4_K_M)** for noticeably stronger Independent Reviewer critique and qualitative synthesis — zero code change needed because model name is config-driven!

---

## 5. Key Inference Trade-Offs for RIAAN Architecture

1. **Deterministic-First Matters Most on CPU:** Offloading technical indicators, risk math, XIRR, and screening to pure Python saves **minutes** of CPU LLM waiting per research query.
2. **Async Streaming UX:** Because a 7B–8B CPU model takes ~20–60s per specialist synthesis, the Web/Mobile UI **must** stream step progress over SSE (`[1/4] Fetching AMFI NAV... [2/4] Computing risk... [3/4] Running Reviewer...`) rather than blocking an HTTP request.
3. **Zero Recurring AI API Cost:** Running Ollama locally achieves ₹0/month AI inference expense and guarantees financial data never leaves the machine.

---

## 6. Command to Re-Audit Your Personal Host Machine (Optional)

If you plan to run RIAAN Wealth on your own desktop/laptop/home server rather than this VM, run:
```bash
uname -a && nproc && free -h && df -h / && (nvidia-smi || system_profiler SPHardwareDataType 2>/dev/null) && (ollama --version 2>/dev/null || echo "ollama not installed")
```
Share the output before Task 5 so the default Ollama model & `num_ctx` settings are tuned specifically to your machine.
