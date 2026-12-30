---
name: grilling
description: Grill the user relentlessly about a plan, decision, or idea. Use when the user wants to stress-test their thinking, or uses any 'grill' trigger phrases.
---

Interview the user relentlessly until you reach a shared understanding. Map this as a **design tree**: every decision branches into the decisions that hang off it.

Work the tree in **rounds**. The **frontier** is every decision whose prerequisites are already settled: the questions you can ask _now_ without guessing at answers you haven't heard yet. Ask the whole frontier in one round, then wait for the user's answers before the next round.

**Deliver the whole round in ONE call.** When the `ask_round` tool is available, emit the round as a single `ask_round` call: an array of questions, each `{ question, options, recommended }`. The user sees one card with every question, each pre-filled with your `recommended` answer, and one approve submits all of them - you are blocked once for the whole round. When `ask_round` is not available, fall back to one `ask_user` call per question.

Make the text card-native. The `question` field holds exactly one short plain-text sentence — no markdown, no lists, no multi-paragraph structure; the card renders it verbatim. List the choices as `options` with the recommended option first, and put the supporting context (rationale, trade-offs, what each path means) into each option's `description` field — that is what it is for. Set `recommended` to the label of the option you would pick (the card pre-fills it; the user can swap any row). The tool result carries one `{ question, answer, changed }` row per question — `changed` is true when the user's answer differs from your recommendation, so you know where they deliberated. If a decision seems to need a long breakdown before it can be answered, split it into multiple questions across rounds (the round model above already supports this).
Do not also render the questions as formatted text in chat — the round card (or the `ask_user` fallback) is the only presentation.

Each round the user answers reshapes the tree: settled decisions push the frontier outward and unblock questions that depended on them. Recompute the frontier and ask the next round. A question whose answer depends on another question still open in this round belongs to a _later_ round, not this one.

Finding _facts_ is your job, never the user's. When a frontier question needs a fact from the environment (filesystem, tools, etc.), dispatch a sub-agent to find it; don't ask the user for anything you could look up yourself. Don't block on it: a running exploration is an unsettled prerequisite, so only the questions downstream of it wait for the sub-agent to report; ask the rest of the frontier now. The _decisions_ are the user's: put each to them and wait.

The session is done when the frontier is empty: every branch of the design tree visited, nothing left silently assumed. Do not act on it until the user confirms you have reached a shared understanding.
