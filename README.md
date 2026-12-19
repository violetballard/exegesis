# Exegesis

Exegesis is a local-first research workspace for qualitative and mixed methods researchers. Its long-term goal is mixed methods modeling: models of how institutions and programs change over time, where the researcher's qualitative analysis helps shape what the model finds instead of being added afterward to illustrate it.

This repository is the source-available Developer preview of the workspace, the foundation that modeling will be built on. It is an early release for people who want to try it, read the source, and follow its development.

<!-- SCREENSHOT PLACEHOLDER: add the release screenshot here, e.g.
![The Exegesis workspace: project browser, basket, document editor, notebook and inspector](docs/images/exegesis-workspace.png)
and add the image path to packaging/release/public_source_manifest.json before export. -->

Exegesis is founded and directed by Dr. Violet Ballard, EdD. For how it is built, see `CONTRIBUTORS.md`.

## The Goal: Mixed Methods Modeling

In most research, qualitative and quantitative analysis happen in different software, and often in different people's heads. When the two meet, the qualitative work usually comes second: a model finds a relationship, and interview excerpts are chosen afterward to explain it. Chosen that way, the qualitative evidence can never disagree with the model.

Exegesis is being built to reverse that order. The planned workflow is a loop:

1. A model proposes relationships from longitudinal data, such as administrative records and surveys.
2. Each proposed relationship points the researcher to the qualitative material that bears on it.
3. The researcher codes and memos that material the way they normally would.
4. The model proposes adjustments to how strongly each relationship is favored, each one linked to the codes and memos behind it.
5. The researcher accepts, changes, or rejects each adjustment, and the model runs again.

The qualitative evidence nudges the model rather than overriding it, so the data can still push back. Every result can be reported two ways: what the data alone support, and what changes once the qualitative evidence is weighed. Models describe institutions, schools, and programs, never individual students or participants, and confidential data stays on the researcher's own machine.

This loop is in design and research, and it is not part of this preview. Which modeling method fits best is still an open research question.

## Why the Workspace Comes First

A model can only take qualitative analysis seriously if that analysis is trustworthy and traceable. Every excerpt, memo, code, and decision has to be connected to its exact source, the version of that source, and the person who made the call. The workspace is where that record is built, and each part of this preview is groundwork for the modeling:

- **An encrypted project record with full history.** Every document keeps its versions, provenance, and audit trail, so any claim can be traced to the exact source text it came from.
- **Explicit context.** The researcher chooses what a model sees by placing documents and excerpts in a basket. Nothing is pulled in silently.
- **Review before change.** Drafts and rewrites are proposals the researcher accepts or rejects, the same pattern the modeling loop uses for adjustments.
- **Local retrieval.** Search and embeddings run on the researcher's machine, so confidential material is never sent to an online service to be indexed.

## What This Preview Includes

- A Mac Apple Silicon Developer preview build of `Exegesis.app`.
- Encrypted SQLite project storage. Each project has its own key, protected by a project passphrase and a separate recovery key. Documents are stored with version history, provenance, and audit records. Projects are kept by default in `~/Documents/Exegesis`; project content is encrypted, while project folder names are not.
- Hybrid search: SQLite full-text search plus local semantic search with Nomic Embed Text v1.5, running on your machine. The embedding model downloads once, the first time a project is indexed, and is checked against a pinned hash before use. If it is unavailable, search falls back to full-text search. Embeddings never use an online provider.
- A writing workflow with a project browser, Markdown import into drafts, memos, summaries, transcripts, and literature, trash/restore/delete, document history, the basket, inspector summaries, and notebook chat, search, draft, rewrite, and compaction.
- Multi-provider model settings and live model calls for Mistral, Claude, Google, OpenAI, and local OpenAI-compatible endpoints, with API keys stored through Python `keyring`.
- Project-level local confidential mode for loopback OpenAI-compatible endpoints, with confidential projects locked to the local provider profile.
- App action registry support so visible buttons, shortcuts, command palette actions, A2UI cards, and notebook conversations share one action surface.
- Local, redacted support bundles for reporting problems without sharing project content.
- A bundled system prompt with hash validation before model calls.

## Current Limitations

- Mac Apple Silicon only. Windows support is planned later.
- This Developer preview is ad-hoc/unsigned, so macOS may ask you to approve it before it opens.
- Qualitative coding, quantitative analysis, and the modeling loop are planned, not included.
- There is no bundled local chat model yet. Local confidential mode needs your own loopback OpenAI-compatible server, such as LM Studio, Ollama, or another localhost server.
- Import accepts Markdown files. PDF and other formats are planned.
- Release channels, signing/notarization, and update checks are not included yet.
- This is a preview. Keep your own copies of important work, and follow your IRB protocol and data agreements before putting research data into it.

## Recommended Install

1. Open the latest release on GitHub.
2. Download `Exegesis-0.1.0.dev3-macos-arm64-developer-preview.app.zip`.
3. Unzip it and move `Exegesis.app` to `Applications` or another local folder.
4. On first launch, macOS may require approval because this preview is not signed or notarized yet.
5. When you create a project, choose a long, unique passphrase and save the recovery key somewhere outside the project. If you lose both, the project cannot be opened or restored.
6. Open `Model Settings`, choose a provider, enter that provider's API key, and test the connection.

GitHub also provides automatic source archives for each release as `.zip` and `.tar.gz` files. Exegesis does not publish a separate source archive asset for this preview.

## Model Setup

1. Create or use an existing API key for Mistral, Claude, Google, or OpenAI, or configure a local OpenAI-compatible endpoint.
2. Launch Exegesis.
3. Open `Model Settings` from the command palette if it does not open automatically.
4. Paste the key when needed, choose a provider, model, reasoning level, and context budget, and use `Test connection`.
5. Save the settings.

API keys are not stored in project files or settings JSON. They are stored in the operating system's secure credential store through Python `keyring`, using the service `exegesis.developer.providers` and provider accounts such as `mistral`, `claude`, `google`, `openai`, and `local_openai`. The local OpenAI-compatible profile uses the placeholder key `local` by default, because most local servers ignore API keys.

Cloud providers are for non-confidential work. Confidential projects use only the local provider profile.

## Building the Mac Developer Preview

Manual builds are mainly for developers who want to inspect or modify the source before running the app. From a clean checkout on Apple Silicon macOS with the Xcode Command Line Tools, CMake, and Rust 1.79.0 (`cargo` and `rustc`) on PATH:

```bash
scripts/release/build_macos_developer_preview.sh
```

The build script regenerates the app icon, verifies the pinned WezTerm archive, and compiles its GUI from the matching source revision with the Exegesis menu patch. It bundles that GUI without changing standalone WezTerm, runs Briefcase, exports the public source tree, and writes release hashes for the app artifact. The first source build can take several minutes.

Build output is written under `packaging/release/artifacts/macos-developer-preview/`.

## License

This Developer preview source is available under MIT plus Commons Clause. You may inspect, run, modify, and redistribute the source, but you may not sell Exegesis or a product/service whose value derives substantially from this software without a separate commercial license from Violet Ballard.

## Coming Next

- A bundled, all-local runtime: local chat models and embeddings that work out of the box, with no separate server to set up.
- Signed, notarized Mac releases with a release channel and update checks.
- PDF import, qualitative coding, and annotations on the encrypted project record.
- Later, quantitative analysis and the mixed methods modeling loop, planned for the commercial editions.
- Windows packaging after the Apple Silicon path is stable.

## Contributing

Exegesis is not accepting pull requests during this Developer preview stage. The public source is available for inspection, learning, and local experimentation, but product development is still moving through an internal roadmap and review process.

You are welcome to report issues through GitHub Issues. Bug reports, installation problems, confusing workflows, and thoughtful feedback are all useful. Please do not include API keys, private research data, transcripts, participant information, or other sensitive material in public issue reports.
