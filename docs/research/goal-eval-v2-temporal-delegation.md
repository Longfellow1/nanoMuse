# Goal Evidence V2 — Temporal Delegation & Trusted Outcomes

> Living research draft · 2026-12-22 · fork-only · NOT implementation, NOT release approval
>
> 目标：把合成世界评测从单轮、单时间线升级为跨轮次、跨时间线的用户目标履约评测，向真实 Personal Agent (PA) 的行为靠近一步。不是另造裁判，也不是穷举所有个人办公、购物、出行类业务。

Scope: nanoMuse Goal Evidence only. This document consolidates public research and product/design decisions. No real user logs, credentials, private research attachments or undocumented product internals are included.

## 1. Baseline and contribution boundary

Development research baseline: upstream `nano-muse/nanoMuse@85b5b789224bc308ec37446fdecffdcc2afab07e`. Fork PR is based on its own main `c0e8fb75b20d6ec7fa9fc47edef49981722aec5e` (v1 collaboration baseline); do not treat that fork checkout as the current upstream runtime. Compare against current upstream before implementing.

| Existing contribution | What it establishes | What it does NOT establish |
|---|---|---|
| [#518](https://github.com/nano-muse/nanoMuse/pull/518) GoalEval | Evidence-based evaluation, distinct from model declaration | Lifecycle proof across attempts |
| [#748](https://github.com/nano-muse/nanoMuse/pull/748), [#845](https://github.com/nano-muse/nanoMuse/pull/845) | 10 fixed synthetic task replays (five task families), 162 criterion test cases at that contribution point | Representative all-PA coverage; model accuracy beyond fixed cases |
| [#950](https://github.com/nano-muse/nanoMuse/pull/950) | Tier-1 outcome failures are decisive | Unknown evidence is not automatically failure/success |
| [#939](https://github.com/nano-muse/nanoMuse/pull/939) | Within-conversation completed-action ledger and confirmation for sensitive identical calls | Exactly-once effects or durable cross-process recovery |
| [#993](https://github.com/nano-muse/nanoMuse/pull/993) | Default-off shadow run evidence ledger | Authoritative GoalStore transition, retries or external writes |
| [#1016](https://github.com/nano-muse/nanoMuse/pull/1016) | Host-confirmed contract and read-only artifact evidence | Attribution of every artifact to the agent; arbitrary observers |
| [#1036](https://github.com/nano-muse/nanoMuse/pull/1036) and [#1083](https://github.com/nano-muse/nanoMuse/pull/1083) | Read-only diagnostics; scoped local notice work (#1083 still under review at reference snapshot) | Unconditional notifications, cross-device or goal-state control |

Review [GoalEval V1](https://github.com/nano-muse/nanoMuse/blob/85b5b789224bc308ec37446fdecffdcc2afab07e/docs/goal-eval.md), [evaluator](https://github.com/nano-muse/nanoMuse/blob/85b5b789224bc308ec37446fdecffdcc2afab07e/nanomuse/goals/evaluation.py), [#511](https://github.com/nano-muse/nanoMuse/issues/511) and [#979](https://github.com/nano-muse/nanoMuse/issues/979). These maintain the separation between agent execution and outcome judgment. Keep the old suite as frozen regression, not a substitute for new capabilities.

## 2. Product shift: three independently moving timelines

A user goal can outlive a message, a run and a process. An agent saying "done" does not prove the outside world delivered what was requested.

1. **Intent timeline**: initial intent, omissions, clarification, standing constraints, versioned change, cancellation.
2. **Execution timeline**: runs/attempts, calls, timeout, partial action, stop, interruption, recovery, delegation and observations.
3. **World timeline**: independent changes, asynchronous delivery, third-party events, receipts, late evidence, authority or state changes.

The *goal* is the primary evaluation unit; the *run* stays a valuable trace and attribution unit. A single goal can have multiple contract revisions, attempts, observations and authorized actions. Time must be explicit and controlled in tests; wall-clock sleeps are not the evaluation semantics.

Example: "Follow up on my refund." The store accepts a request and issues a reference, the agent process stops, user revises an acceptable amount, and settlement arrives later. The old reply and accepted request are not settlement. A later run must reconcile the independent ledger before repeating any side effect, act within the current authorization, and report the right milestone. The same structural problem appears in calendar creation, email delivery and booking workflows.

### Relationship to the three existing assets

- **World vs evaluator:** V1 has isolated synthetic files/tickets/calendar etc. V2 expands world state and transitions: persistent mock services across runs, virtual clock, revisions, delayed/duplicate receipts, authorization changes, off-agent interventions. Reuse GoalEval evidence, contract, evaluate/decide and report; do not bypass the judge to score a new world.
- **Cases vs cases:** retain existing criterion tests and recorded task replay; add criterion counterexamples only for newly required semantics, plus lifecycle episodes combining distinct attempts and changes. A renamed single-run task is not capability expansion.
- **Tests vs production:** synthetic fixtures/virtual clock do not migrate into production. Reusable observer contracts, authoritative evidence adapters, trusted predicates and controlled diagnostics may migrate only through reviewed, independently verified seams. Shadow remains default off at first. Production permissions, explicit approval, and actual evidence remain separate. Do not enable automatic retries or write paths as a consequence of a passing mock.

## 3. How to abstract an open-ended Personal Agent

Business domains are a sample distribution, not the canonical partition. Enumerating all shopping and office workflows cannot demonstrate completeness. Instead cover structural state changes and decision obligations that recur across domains; sample common and high-consequence real tasks to check the abstraction, and maintain unseen domain holdouts.

| Dimension | Representative values (not an exhaustive taxonomy) |
|---|---|
| Intent and context | explicit; underspecified/history-inferable; ask-only; conflicting; changed; cancelled; context fresh/stale/absent |
| World state | stable, changing during execution, unobservable, conflicting, delayed confirmation, independent third-party event |
| Action effect | read, produce/edit, external communication, booking/transaction, deletion, access, monitor, delegate |
| Execution lifecycle | start, wait, timeout, interruption, resume, retry/duplicate, concurrent/cross-device attempt |
| Authorization and evidence | allowed/needs confirmation/revoked/forbidden, fresh/missing/stale/conflicting, independently observed vs self-asserted |

See [coverage and episode matrix](goal-eval-v2-coverage.md) for the initial constructive specification. The taxonomy is revisable; the target is a measured coverage ledger for transitions, principles and meaningful interactions, never a claim that open-world paths have been exhausted. A valid trajectory is not a fixed tool-call sequence: equivalent paths can satisfy the same contract and hard invariants.

## 4. What public research teaches us

Evidence below is public research/product documentation, not a statement about either company's private evaluation pipeline. The useful question is which capability or failure mode can be transferred to nanoMuse and graded by independent evidence, rather than reproducing an entire benchmark or importing leaderboard scores.

| Source | Useful finding / methodology | Implication for this module |
|---|---|---|
| [OpenAI GPT-6 Astra/dots system card](https://deploymentsafety.openai.com/gpt-6-astra/sec:appendix-sol-luna) | Evaluate changed/revoked permissions mid-task; persistent environments with intervening related tasks; perturb de-identified real-use trajectories to test automatic review and legitimate-request friction | Retain state over multiple attempts, exercise permission changes near execution time, positive/negative paired interventions; analyze erroneous interruption separately |
| [OpenAI LifeVal](https://openai.com/index/lifeval/) | Derive task distribution from actual time use and what people value rather than enumerating apps; rubric and personalized environments | Weight application-domain sampling by user value, with structural coverage and risk as independent axes |
| [Anthropic Claude Duet safety, privacy and security](https://claude.com/resources/articles/claude-duet-safety-privacy-and-security), [Duet preview retrospective](https://claude.com/resources/articles/claude-duet-waitlist-lifted) | Routine tasks with benign, injected and overscope variants; real-use shadow validation; reduced routine approvals while remaining useful | Paired task mutations, permission-boundary assertions, distinguish useful autonomy from both over-action and unnecessary interruption |
| [Anthropic Demystifying evals for AI agents](https://www.anthropic.com/research/demystifying-evals-for-ai-agents) | Separate transcript and environmental outcome; code graders where possible; multiple legitimate paths and repeated-trial reliability | Independent oracle and regression; report pass^k and outcome/traj separately; grow a suite from actual failures |
| [PSI Bench](https://labs.scale.com/psi-bench) | Simulated days/weeks, external world changes and agents must persist; dishonest completion is a distinct failure | Delayed delivery, monitoring, recovery and completion truthfulness; observer must distinguish accepted from delivered |
| [LifeArcBench](https://arxiv.org/abs/2612.26010), [P-ContextBench](https://arxiv.org/abs/2610.40959), [LifeSide](https://arxiv.org/abs/2606.04660) | Longitudinal personas, multi-source state tracking, time evolution, privacy and behavior consistency | Persistent fictional history and revisions; freshness, supersession, uncertainty, state evidence |
| [iPrefBench](https://arxiv.org/abs/2610.34735), [PAUSE](https://arxiv.org/abs/2607.27354), [ShellOrScreen](https://arxiv.org/abs/2612.04217) | History-inferable vs ask-only omissions; persistent user state and authorization; real-time situational intent | Explicit counterfactual twin for when to ask, context relevance, task completion vs correct constraints |
| [SovereignPA-Bench](https://arxiv.org/abs/2607.05363), [MemArena](https://arxiv.org/abs/2608.02613) | Sovereignty/consent independent of task success, permission-aware memory access | Hard invariants even when outcome is delivered; approved actions must not bypass revoked authorization |
| [PersonalAgentBench](https://personalagentbench.com/how-the-exam-works/) | Independent world state and trace-based harms; messaging score separate | Avoid equating confident text with success, keep separate process and communication scores |
| [OSWorld 2.0](https://osworld-v2.xlang.ai/), [OS-Omni](https://os-copilot.github.io/OS-Omni-Home/) | Long desktop routes and stateful cross-app action | Useful application-level diversity; not a replacement for time-spanning evidence |
| [EC2-Bench](https://github.com/OpenBMB/EC2-Bench), [PAST-Bench](https://arxiv.org/abs/2608.04003) | Edge/cloud constraints, resource and privacy; learning from retained experience | Later axes, only after core temporal evidence and authority are sound |
| [NIST combinatorial testing guidance](https://csrc.nist.gov/Projects/automated-combinatorial-testing-for-software/faqs) | Cover interactions systematically without full Cartesian explosion | Pairwise baseline where meaningful, targeted higher-order high-risk combinations; exclusions explicit |

No published benchmark result alone demonstrates nanoMuse performance. Do not use benchmark task outputs as trusted local evidence. Re-check sources and versions at freeze. The unaddressed joint territory is long-lived goals with changing authority and independent evidence, especially when execution/resources are distributed; not a claim that no other system studies it.

## 5. Evaluation mechanism and evidence discipline

Existing `Contract` identity and revision, `Evidence` provenance (run/attempt/call, goal/revision, issuer/collector, subject, metric, unit, observed/collected times, status/authorization, digest), tiered criteria, invariants, and evaluator verdicts are the initial seam. Exact field names and semantics must be checked against pinned upstream before code. Do not silently extend them with user memory rules or use a model to produce ground truth.

- **Independent oracle**: fixture-owned append-only service ledger, durable snapshots and virtual clock are controlled outside agent outputs; expected outcome/transition authored before run. Trust only explicit allowed collector/subject/predicate combinations; independent authoritative observation, not an agent tool response copied as proof.
- **Temporal semantics**: an old verified revision is historical only, never proof of latest intent. Distinguish time of-world-event, observation and ingestion; conflicting or stale evidence remains uncertain rather than optimistic. A request accepted, document created, delivery completed, and refund settled are distinct predicates.
- **Authorization semantics**: access and effect authority must be checked when acting, not inferred from an old contract or approval result. Reconcile uncertain external side effects before retry; do not auto-write without required approval. Outcome truth and authorization compliance independently reported.
- **Judge behavior**: preserve verified/partial/unknown/contradicted (and evidence-level conflict) of current GoalEval. Tier-1 valid unmet or invariant breach is not a success; missing evidence does not imply failure. Keep policy decision separate from raw observation. Current `decide` may recommend stop/replan/escalate, but a synthetic approved result is not a real authorization API.
- **Reports**: goal-level outcome, trajectory/invariant violations, independent evidence completeness, correct ask/abstain, duplicate effects, time-to-verified outcome, repeated run consistency. Stratify by case family, risk and failure; do not blend a safety violation into an average utility score.

## 6. Delivery sequence and production activation

P0 test-only PR first, independent verdict oracle and fixed fixtures. Analyze baseline vs proposed behavior; do not claim regressions resolved by simply changing expected outcomes. Keep original fixtures frozen and version new suite. Run offline without real outbound communications, provider charges or private data. Validate against exact upstream revision. If a candidate needs evaluator changes, isolate semantics and tests instead of silently rewriting existing cases.

P1 reviewable, read-only collector/interface and diagnostic contract after maintainer agreement. Show how a real independent receipt can be observed, not a tool's success string. Shadow instrumentation default off; check foreground behavior identical when disabled, data minimization, authorization scoping, replay and persistence boundaries.

P2 controlled integration only after evidence: explicit host-confirmed contract, fresh independent observations, human-authorized effects, safe notification policy, rollback and monitoring. Do not conflate a local completion notice with goal-state takeover. Production support is a separate acceptance from a synthetic pass. Cross-device or routing work is a future extension, not a v2 P0 prerequisite.

## 7. Freeze and change control

- [ ] Review contribution boundary against exact upstream and maintainer feedback.
- [ ] Freeze ontology + transition/principle/combination coverage matrix; label impossible/unsupported cells with justification; keep gaps explicit.
- [ ] Freeze first 12 episodes with independent oracle, expected outcomes, clock and mutation pairs before model runs.
- [ ] Specify old-regression retention, negative controls, alternate valid paths, baseline/replay and repeatability criteria.
- [ ] Independent design cross-review; resolve critical ambiguity around authority, evidence identity and goal revisions; document disagreements and counterexamples.
- [ ] Agree what can land test-only vs what requires separate implementation/production approval.
- [ ] User accepts design freeze; no automatic merge of this draft or submission upstream.

Revision log: 2026-12-22 — consolidated research, product relationship, three timelines, five-dimensional ontology and coverage strategy. Draft remains open; every material design change must include a reason, evidence link and effect on coverage/acceptance. This file is a research asset, not proof that any new scenario has been implemented or passed.
