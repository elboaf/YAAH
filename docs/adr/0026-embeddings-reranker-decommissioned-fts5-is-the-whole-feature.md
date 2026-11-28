# ADR 0026: The embeddings and reranker layer is decommissioned; FTS5 keyword search is the whole of conversation search

Date: 2026-11-28
Status: Accepted
Driven by: owner decision (2026-11-28) — the embedding/reranker learning
process was a success, but the runtime cost is too heavy for anything
YAAH will ever need; owner does not run the models in daily use and
keyword search finds what is needed.

## Context

ADR-0021/0022/0023 built a three-phase retrieval stack on top of the
FTS5 keyword floor: a model-agnostic embeddings client, a bundled
local model server (llama-server with the embedding model, plus a
reranker tenant), a vector index over chunked transcript messages,
RRF fusion of keyword and semantic legs, and optional cross-encoder
reranking. Search failed open to keyword-only at every layer, so the
keyword leg was always the working floor.

In practice the owner never started the embedding or reranker servers,
so every search ran keyword-only anyway. The feature's runtime cost
(model downloads, vector index storage, query-time embedding, GPU
settings surface, three Settings cards) was being paid for a
capability that never engaged.

## Decision

Decommission the entire embeddings/reranker layer. Conversation
search is FTS5 keyword retrieval only, from now on.

What goes:

- `backend/agent/{modelserver,embeddings,vectorestore,indexbuilder,
  reranker,index_repair,embedding_blob_repair,search_semantic}.py`
- The `/api/server/*` and `/api/embeddings/*` routes and the lifespan
  wiring that started/stopped tenants and ran the two one-time
  repairs.
- The `server` and `embeddings` config blocks; the `vector_index`
  table (dropped at boot for upgraded databases).
- The three Settings cards (local model server, reranker server,
  embeddings endpoint) and their API clients.
- `scripts/search_eval.py` and the feature's test files.

What stays:

- The FTS5 `conversation_search_index`, its triggers, and the
  backfill — the keyword floor ADR-0023 established.
- The agent `search_conversation_history` tool and the `/api/search`
  route, now plain keyword pass-throughs. The `kw:` query prefix is
  kept and stripped (harmless; existing prompts that use it keep
  working).
- The llama.cpp chat-provider heuristic in `vision.py` — it concerns
  user-configured chat providers, not this feature.

Data cleanup is manual: the staged llama.cpp binaries and downloaded
model weights live under the user's YAAH data directory and are left
for the owner to delete; no auto-removal code ships. The config file
can also keep the old `embeddings` block, including its `api_key`:
config loading preserves unknown keys and the Settings controls that
could clear it are gone. Manual step: delete the `embeddings` (and
`server`) keys from `config.json` in the YAAH data directory.
Whether code should strip the block on upgrade is a separate policy
choice and is not decided here.

## Consequences

- Search results no longer carry `semantic_state` / `reranker_state`
  / `sources` fields; the agent and UI never read them beyond
  display, so nothing breaks.
- ADR-0021/0022/0023 are marked superseded. Their historical content
  (the learning record) remains; the "Local model server" glossary
  entry and its siblings are removed.
- The multi-tenant server design (ADR-0022) is gone with the feature;
  if a future feature needs a managed local model process, it gets a
  fresh decision rather than reviving this stack.
