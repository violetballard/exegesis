# Contributors

Exegesis is founded, directed, and owned by Dr. Violet Ballard, EdD. The
Developer preview is built with a deliberately AI-native engineering workflow:
Dr. Ballard sets the product direction, research method, security expectations,
and release judgment, while coordinated model workers help implement, review,
integrate, and operate the codebase.

Model output is not treated as independent product ownership. Models are part of
the development apparatus, and all public release decisions remain human-owned.

## Model-Assisted Development Stack

The project has used the following models across planning, feature work,
review, integration, pre-release code and security review, and local/offline
execution.

OpenAI:

- GPT 5.3 Codex
- GPT 5.3 Codex Spark
- GPT 5.4
- GPT 5.5
- GPT 5.6 Terra
- GPT 5.6 Sol
- GPT 6 Astra
- GPT 6.1 Sol
- GPT 6.2 Sol
- GPT 6.2 Astra

Anthropic:

- Claude Sonnet 4.6
- Claude Opus 4.6
- Claude Opus 4.7
- Claude Opus 4.8
- Claude Sonnet 5
- Claude Sonnet 5.5
- Claude Opus 5
- Claude Opus 5.5
- Claude Fable 5.1
- Claude Fable 5.2

Google:

- Gemini 3.5 Flash
- Gemini 3.6 Flash
- Gemini 3.7 Flash
- Gemini 3.8 Flash
- Gemini 3.9 Flash
- Gemini Argon

Open-weight models run locally:

- gpt-oss-35b
- gpt-oss-120b
- qwen3.6-27b
- Gemma 31B

## Workflow Roles

Exegesis is not built by one long-running chatbot session. It uses a structured
multi-model workflow with explicit roles and handoffs.

- Workers implement bounded feature slices from written specs and ownership
  rules.
- Reviewers inspect the slice for correctness, regressions, scope drift, missing
  tests, and security or provenance gaps.
- Fixers repair review findings or failed gates without expanding the feature
  scope.
- Integrators merge accepted work into the main product line, resolve conflicts,
  and preserve the release and demo gates.
- Operators monitor the pipeline, detect stuck lanes, recover failed workers,
  and keep the garden moving without turning normal status checks into hidden
  product edits.

Before each release, a frontier model reviews the whole shipped codebase for
code quality and security in an isolated, network-disabled copy of the source,
and every finding is fixed or explicitly dispositioned before release.

This makes the development process closer to a small, auditable engineering
organization than a single-agent "vibe coding" loop. The detailed internal
automation, packet routing, and lane-control system are not part of the public
Developer preview source, but the public app reflects the same principle:
visible actions, explicit context, review before mutation, and provenance-first
workflow design.

## Testing Discipline

Because the code is model-written, testing is how it earns trust. Nothing is
built or fixed without a regression test. Each release passes unit,
integration, and smoke tests, automated gates, UI tests against approved
screenshots, physical testing on real machines, packaging tests, and live
testing against the supported models.

## Why This Matters

Exegesis is high-trust research software. It is meant for work where sources,
interpretation, confidentiality, and revision history matter, and it is being
built toward mixed methods modeling, where a researcher's qualitative analysis
helps shape a model in a way anyone can trace. The development workflow mirrors
that philosophy: human judgment stays central, model work is bounded and
reviewed, and the system is designed to make decisions and context visible
rather than mysterious.
