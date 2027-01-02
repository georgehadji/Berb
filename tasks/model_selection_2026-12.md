# Model selection, December 2026

Which model runs which job, and why. The table itself lives in
`berb/llm/registry.py` (`TASK_PROFILES`, `STAGE_TASKS`, `RERANK_MODEL`).
Switch: `models.by_stage: true` (OpenRouter only). Off, every stage runs on
`llm.primary_model`.

## Choices

| Job | Stages | Model | Effort | $ in / out per 1M |
|---|---|---|---|---|
| reasoning | 1, 2, 7, 8, 9, 15 | anthropic/claude-opus-5.6 | high | 4 / 20 |
| fast | 3, 4, 6, 11, 21 | deepseek/deepseek-v4.1-flash-1214 | none | 0.02 / 0.10 and up, by provider |
| literature | 5, 23 | deepseek/deepseek-v4.1-flash-1214 | low | same |
| code | 10, 12, 13, 14 | openai/gpt-6.2-sol | high | 2 / 10 |
| writing | 16, 17, 19, 22 | anthropic/claude-sonnet-5.6 | medium | 2 / 10 |
| review | 18, 20 | google/gemini-4-neon | medium | 3 / 15 |
| code_review | 10, review of generated Julia | anthropic/claude-opus-5.6 | high | 4 / 20 |
| vision | any call with an image | moonshotai/kimi-k3.2-flash | low | 0.30 / 1.20 |
| image_gen | figures | google/gemini-nano-banana-3 | - | 1.50 / 7.50 |
| rerank | 5, before screening; 8, novelty check | cohere/rerank-5-fast | - | 0.02 / - |
| drafts | topic search, only with `--drafts` | river/river-1-base | - | 0.50 / 2.50 |
| decision | 8, novelty check, and topic finder | typesafe/jev-1.16 | - | 0.042 / 0 |

## Published scores (Artificial Analysis, read 2026-12-28)

Index = Intelligence Index 5.1.1. Cost = USD per index task. Known = facts
answered correctly; Not invented = share of misses that were not made up.

| Model (effort) | Index | Cost | Known | Not invented | Science coding | FrontierCode |
|---|---|---|---|---|---|---|
| Claude Opus 5.6 (high) | 61 | 2.19 | 74 | 65 | 71 | 53 |
| Claude Opus 5.6 (low) | 58 | 1.44 | 74 | 63 | 65 | 54 |
| Gemini 4 Neon (medium) | 50 | 3.58 | 57 | 83 | 54 | 36 |
| GPT-6.2 Sol (high) | 51 | 0.64 | 61 | 40 | 67 | 40 |
| Claude Sonnet 5.6 (medium) | 49 | 0.74 | 69 | 57 | 43 | 48 |
| Kimi K3.2 Flash (max) | 43 | 1.63 | 35 | 69 | 37 | 30 |
| DeepSeek V4.1 Flash 1214 (high) | 37 | 1.13 | 37 | 40 | 34 | 26 |

- **Code:** GPT-6.2 Sol nearly matches Opus on science coding at under half the cost.
- **Writing:** Opus (low) scores higher than Sonnet (medium) at twice the cost. Set
  `models.writing` to Opus if money is no concern.
- **Review:** not the writer's vendor, and it rarely invents facts.
- **Code review** (added 2027-01-02): no model of `code`, fallbacks included, so none
  checks its own program. Opus has the highest science coding score.

## Live tests on Berb's data (small samples)

- **Rerank**, 639 candidates from the label-smoothing pilot, top 25 graded by two
  models: keyword order had 14 on topic; all five rerankers had 24. The cheapest
  won ($0.003).
- **Overlapping papers** (2027-01-02), 3,188 papers of the cantorus run, one claim with
  three criteria. 20 rankings; 110 papers judged by Claude Sonnet 5.6 with checked quotes,
  41 overlap. Found in the top 25: Jev 1.16 and Gemini Decision 2 24, SubQ Snap 1.3 23, the
  other decision models 10 to 20, the reranker 12, and 16 with the criteria in its query.
  Jev read all papers for $0.087 and left 10 of the 41 outside its top 40, so the
  reranker keeps a say. One topic; the models other than Jev and the reranker read only
  378 papers that those two had ranked high.
- **Extraction**, 10 abstracts, twice per model: DeepSeek V4.1 Flash without
  reasoning copied 30 of 31 decimals and invented none, in 21-25 s.
  deepseek-v3.2 copied 28 of 31 in 57-71 s.
- **Charts**, 3 charts: five cheap models read every value within 0.2% of the axis.
- **Experiment code**, 1-2 samples per model: all newer models ran correctly with
  plausible accuracy. Both deepseek-v3.2 samples ran but reported implausible
  accuracy (0.98-1.00, and 0.03-0.27 on 5 classes).

Writing, review and reasoning were chosen from published scores only.

## Things to know

- Reasoning tokens count against `max_tokens`, so `LLMClient` adds room on top.
  OpenRouter holds credit for the full limit: about $0.70 per Opus call. With less
  credit the call gets HTTP 402 and falls back to the next model.
- PDFs stay on local PyMuPDF: free, and it needs no upload. Scanned PDFs give no
  text; OpenRouter's `mistral-ocr` ($2 per 1,000 pages) would be the way to add them.
- Model ids retire. `python scripts/refresh_openrouter_models.py --diff` lists
  registry models that are gone.
