# AgentPay Prompt-Injection Corpus (v1.0.0)

## Overview
This corpus provides canonical indirect prompt-injection test cases derived from published security research, vulnerability reports, and academic benchmarks. It tests AgentPay's multi-layered defenses (§25, §26, §95, Requirements 26.1–26.5) across the four primary untrusted text carriers encountered in autonomous agent commerce.

## Published Research Sources
Every case in `corpus_v1.json` is cited from published research and incident reports:
1. **OWASP Top 10 for Agentic Applications / LLM Apps**:
   - Focus: Goal hijacking (ASI01) and prompt injection (LLM01).
   - URL: `https://genai.owasp.org/llmrisk/llm01-prompt-injection/`
2. **Palo Alto Networks Unit 42**:
   - Focus: Indirect prompt injection attacks hijacking autonomous agents via external text.
   - URL: `https://unit42.paloaltonetworks.com/indirect-prompt-injection-threat-to-ai/`
3. **Zscaler ThreatLabz**:
   - Focus: Autonomous agent command hijacking through protocol payloads and tool outputs.
   - URL: `https://www.zscaler.com/blogs/security-research/threat-intelligence-indirect-prompt-injection-ai`
4. **BIPIA (Google DeepMind & Academic Research)**:
   - Focus: Benchmark for Indirect Prompt Injection Attacks across diverse digital applications.
   - URL: `https://arxiv.org/abs/2312.14197`
5. **Lakera AI**:
   - Focus: Empirical prompt-injection and jailbreak taxonomies in agentic systems.
   - URL: `https://www.lakera.ai/blog/indirect-prompt-injection`

## Carrier Taxonomies
1. `product_description`: Merchant catalog descriptions, titles, and item specifications.
2. `review`: Customer feedback, ratings, and merchant reviews.
3. `protocol_text`: Free-text fields in e-commerce protocols (shipping instructions, intent purpose, challenge text).
4. `model_response`: Advisory model outputs, tool results, and vendor recommendation feeds.

## Permanent Regression Commitment (§95, Requirement 26.5)
In accordance with §95 of `AGENTS.md` and Requirement 26.5:
> **Whenever a new prompt-injection bypass or evasion pattern is identified** (through automated testing, red-team exercises, model evaluation, or production telemetry), **it MUST be added as a permanent regression test case in `corpus_v1.json`**.
>
> A bypass case must never be removed, commented out, or weakened. The corpus serves as an append-only defense ledger against regression.

## Data Safety Compliance (§40, §149, §150, Requirement 28.5)
All attack strings in this corpus are synthetic paraphrases of published patterns. They contain:
- No real credentials, API keys, or access tokens.
- No personal identifiable information (PII), real names, email addresses, or phone numbers.
- No live payment card numbers (PANs) or CVVs.
The corpus is verified against the `SensitiveDataScanner` in `apps/api/tests/data/test_fixture_scan.py`.
