# Deprecations

Selected rows from [OpenAI’s deprecations page](https://developers.openai.com/api/docs/deprecations.md),
retrieved on December 19, 2026. Surrounding prose and unselected rows are omitted.
Table whitespace is compacted and cell links are reduced to their labels.
The historical `gpt-4-0314` estimate is included without its later final shutdown
row so the fixture exercises an estimated date.

| Shutdown date | Affected model | Status | Recommended replacement | Notice date |
| --- | --- | --- | --- | --- |
| **Jan 6, 2027** | <a id="2026-10-01-text-to-speech-models"></a>`tts-1` | Deprecated | `gpt-realtime-2.1-mini` | Oct 1, 2026 |
| **Jan 6, 2027** | `gpt-4o-mini-tts`, `gpt-4o-mini-tts-2025-03-20`, `gpt-4o-mini-tts-2025-12-15` | Deprecated | `gpt-realtime-2.1-mini` | Oct 1, 2026 |

| Shutdown date | Affected feature or endpoint | Status | Recommended replacement | Notice date |
| --- | --- | --- | --- | --- |
| **Jan 11, 2027** | GPT-5.2, GPT-5.4, and GPT-5.4 mini with EU data residency and `service_tier: fast` or `priority` | Deprecated | The same models with EU data residency and Standard processing (`service_tier: default`), or the GPT-6.2 model family. | Nov 18, 2026 |
| **Feb 26, 2027** | `/v1/audio/translations` | Deprecated | `/v1/realtime/translations` | Aug 26, 2026 |

| Shutdown date | Affected model or feature | Listed replacement | Notice date |
| --- | --- | --- | --- |
| **Dec 15, 2026** | Self-serve fine-tuning API and dashboard | Use existing models and manage checkpoint access | May 7, 2026 |
| **Dec 11, 2026** | <a id="2026-06-11-gpt-5-and-o3-model-deprecations"></a>`gpt-5`, `gpt-5-2025-08-07` | `gpt-6.2-sol` | Jun 11, 2026 |
| **Nov 30, 2026** | <a id="2026-06-03-reusable-prompts"></a>`/v1/prompts` and reusable prompt objects | Move prompts into code | Jun 3, 2026 |
| **Sep 28, 2026** | `babbage-002` | `gpt-5.6-terra` | Sep 26, 2025 |
| **Mar 26, 2026** | `gpt-4-0125-preview` (including `gpt-4-turbo-preview` and `gpt-4-turbo-preview-completions`, which point to this snapshot) | `gpt-5`, or `gpt-4.1` for latency-sensitive tasks that don't require reasoning | Sep 26, 2025 |
| **Oct 28, 2024** | <a id="2024-08-29-fine-tuning-training-on-babbage-002-and-davinci-002-models"></a>New fine-tuning training on `babbage-002` | `gpt-4o-mini` | Aug 29, 2024 |
| **Jun 13, 2024** Earliest estimate | <a id="2023-06-13-updated-chat-models"></a>`gpt-4-0314` Historical price $30.00 / 1M input tokens + $60.00 / 1M output tokens | `gpt-4o` | Jun 13, 2023 |
