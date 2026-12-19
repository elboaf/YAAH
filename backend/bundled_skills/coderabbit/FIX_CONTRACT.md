# Fix contract template

Every Live finding is fixed from a fix contract: a written specification of what will change and how the fix gets verified. CodeRabbit's embedded "Prompt for AI Agents" block (`codegenInstructions`) seeds the contract when present — verified first, like any suggested diff (every symbol must resolve at the anchor site). When absent, synthesize one in the same shape.

Show the full contract in chat before the fix lands. The thread reply carries only the condensed gist (see bottom).

## Template

```
FINDING:   <one line: severity, file:line, the claim as the bot stated it>
ANCHOR:    <file:range verified in the tree; what the code actually says there>
CLAIM:     <the bot's claim, restated precisely — what is wrong, per the bot>
SOURCE:    <"CodeRabbit block" | "synthesized">
CONTRACT:  <what will change — the concrete edit, symbols and scope;
           when seeded from the block, note any deviation after verification
           and why>
VERIFY:    <the targeted test or check that proves the fix — command +
           expected result; "grep the tree for X" when no test exists>
SCOPE:     <what this fix deliberately does NOT touch>
```

## Rules

- The contract is written BEFORE the edit and shown in chat. The close-out check greps the actual fix against the contract, not against the plan in your head.
- A block-sourced contract inherits the block's errors until verification removes them: if a symbol in the block does not resolve at the anchor, the contract says so and the fix deviates — the deviation is recorded in CONTRACT.
- VERIFY must be runnable, not aspirational. "Tests pass" is not a verification target; "pytest backend/tests/test_x.py::test_y passes" is.
- SCOPE exists so a group's fix never silently grows: anything found mid-fix that is not in SCOPE's complement goes on the deferred list, not into this edit.

## Thread-reply gist (condensed)

The verdict reply on the finding's thread carries one paragraph:

```
Verdict: <Live / Already fixed / Wrong / Foreign> — <one line of evidence>.
Contract: <what the fix commits to, one sentence> (source: <block|synthesized>).
Fix: <commit SHA> — <VERIFY result, one line>.
```