# Working rules (agents/demand-planning)
Shell is PowerShell. Give commands in PowerShell syntax. Activate the venv with `.\.venv\Scripts\Activate.ps1`.

## Every session
- One step per session. Begin by reading docs/benjamin-cr/brief.md, decisions.md, requirements.md and ONLY the named step's section in docs/benjamin-cr/steps.md.
- Decided items in decisions.md are fixed. If you think one is wrong, say so in one line and wait. Never silently contradict one. Items marked ASSUMED or PROVISIONAL are fixed for building (Benjamin has not confirmed them): build them so they can change in one place (config or a mapping), and list in the report which assumptions the step relied on. Items marked OPEN are mine to decide: state a proposed default and wait.
- Build steps have two phases. Phase 1, PLAN (max 15 lines): files to touch, approach, the acceptance tests you will write first, any decision you think is wrong. Then STOP until I say "approved". Phase 2, BUILD: tests first, then code, then the full suite.
- Report (max 10 lines): what changed (files, line counts), test results, unverified items, proposed decisions.md lines, parked items. Then stop. Don't suggest next phases.

## Scope
- Only the requirement IDs named in the step. Anything else: list it under "parked" in the report and I add it to parked.md. No new abstractions, config flags or files beyond those named in the plan.
- Size: under ~300 changed non-test lines per step. If the plan exceeds it, propose a split instead of building.
- If you need to change files outside the planned ones, stop and report.
- Work only inside agents/demand-planning. Never modify, stage or delete files in other agents' folders (../amazon-demand-planning has untracked files that are not ours).

## Working files
- docs/benjamin-cr/ is untracked. Never git add it. Never edit decisions.md or parked.md: propose lines for me to paste. Only Step S0 writes requirements.md.

## Safety (dbo.forecast_output is production)
- DB reads (SELECT) are fine. No DB writes, no --write-db, no schema changes unless the step says so. DDL goes in .sql files, never run by app code.
- Never run run_forecast_cycle.sh or database/build_training_data.py: they drop and rebuild dbo.forecast_training_data. For a run with no DB write use `python main.py --production` (without --write-db).
- Never print or log values from .env. Never commit .env or output/.

## Tests
- With .venv active, run `python -m pytest tests`. They cover window derivation, the calendar gate, the duplicate-batch check and delivered scoring only. They do NOT cover the modelling, so modelling changes need their own acceptance tests plus a comparison against docs/benjamin-cr/baseline/.
- Write the acceptance tests first. They are the contract. Code only what makes them pass.

## Communication and git
- Explain results in plain English first, detail second. Say what you did NOT verify.
- Feature branch per step. Use git add with explicit paths, never git add . No Claude attribution or Co-Authored-By in commits. Check git log -1 before finishing.
