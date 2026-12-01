# 18. The first assessment, scoped for a consulting engagement

This repository is what a full assessment and proof of concept produce. A company that has
not yet decided to build a platform usually buys something smaller first: an assessment that
ends in a recommendation it can act on, and that its own team can carry on without the
consultant. This page scopes that first piece of work: what it takes in, what it hands over,
how it is accepted, and what it leaves out. The durations are estimates for one architect.

## The question it answers

Should the company move analytics off its product database, onto what, in what order, and at
what monthly cost; and what would a proof of concept have to show before anyone signs a
contract? The answer is a recommendation with the evidence behind it, not a build.

## What the client provides

- An hour each with the CTO, the CFO or finance lead, the data lead, the security and
  compliance lead, and the product engineering lead (the [stakeholders](01-brief.md#stakeholders)).
- Read access to the product database's statistics and slow-query log, the BI tool's query
  log, and the current cloud bill; no access to customer data is needed.
- The constraints that are theirs to set: the budget, the team now and planned, where data
  must stay, the audit and contract commitments.
- One named person on the client's side who owns the outputs after the handover.

## Three weeks

| Week | Work | Output in the client's repository |
|---|---|---|
| 1 | interviews; the current state measured from the logs, not described: what reads the product database, how slow, how often; every reader listed | the brief and the current state ([1](01-brief.md), [2](02-current-state.md)) |
| 2 | requirements with targets and how each is measured; the options against them; a cost model whose inputs the client can change | requirements, options and the cost model ([3](03-requirements.md), [4](04-options.md)) |
| 3 | decision records for what can be decided now; the risk register with owners and triggers; a roadmap with people and costs; the proof-of-concept plan with its criteria and scoring rule fixed before any trial; the readout | decision records, [risks](risks.md), roadmap ([10](10-roadmap.md)), the proof-of-concept plan; a one-page recommendation like [16](16-investment-recommendation.md) |

## Handover

- Everything is written in the client's repository from day one, in Markdown and code, so
  there is nothing to transfer at the end.
- The client's owner re-runs the cost model with a changed input (a different budget, a
  later hire) and gets the answer they expect, without the consultant.
- A teach-back in week 3: the owner presents the recommendation to the CTO, and the
  consultant answers only what the owner cannot.
- Every question the owner asks that the documents should have answered is logged and fixed
  in the documents before the engagement closes.

## Accepted when

- Every figure in the recommendation links to a measurement or to a modelled input the
  client can change, and says which.
- Every requirement has a target and a way to measure it.
- The proof-of-concept criteria and the rule that scores them are written down and agreed
  before any vendor trial starts.
- The client's owner has re-run the cost model and given the teach-back.

## Not in this engagement

- The proof of concept itself: about four weeks with both vendors' trials, priced and
  agreed separately, against the criteria fixed here ([11](11-proof-of-concept.md)).
- Building or migrating anything, hiring, and vendor negotiation.
- Any change to the product database.

## What can go wrong with the assessment itself

| Risk | Effect | Handled by |
|---|---|---|
| Log access arrives late | week 1 runs on interviews only, and the current state is described rather than measured | access requested before the start; the start date moves if it is not granted |
| A constraint is not given (the budget, where data must stay) | options cannot be ranked | the assessment states the assumption it used, and the cost model takes the real figure later |
| No owner on the client's side | the work stops when the engagement ends | a named owner is a condition of starting |

---

[← 17. The first 90 days](17-first-90-days.md) · [README](../README.md)
