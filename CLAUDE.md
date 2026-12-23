# Notes for Claude

## Context docs and the verify skill (23 December 2026)

1. Before building, read `docs/PRODUCT.md` (what this fork is for and its correctness rules), `frontend/DESIGN.md` (the existing UI design guide, kept as is) and `docs/QUEUE_RULES.md` for any queue or send path change.
2. This repo is public, so it has no security doc or threat model on purpose. Never write a host name, IP, inbox address, secret or security weakness into any file here.
3. There is no `docs/VOCAB.md` yet. Use the terms in `docs/API.md` and `docs/PRODUCT.md`.
4. Before calling anything done, run the verify skill in `.claude/skills/verify/SKILL.md`: the `tests.yml` pytest command, the journeys your change touches, and screenshots for anything visual.
5. When a change makes one of these docs wrong, update the doc in the same pull request.

## Automerge label (21 December 2026)

When a pull request's checks are expected to pass and Jayson asked for the change, add the automerge label so it merges on its own once green.

`.github/workflows/automerge.yml` squash-merges an open, non-draft pull request labeled `automerge` once every check and status on its newest commit has finished green, with no merge conflict and no review asking for changes. Add the label with `gh api repos/{owner}/{repo}/issues/{number}/labels -f 'labels[]=automerge'` after opening the pull request (a draft is skipped until it is marked ready). It leaves a comment on the pull request when it merges or when it stops, and it never merges a pull request that changes the automerge workflow itself. Leave the label off anything Jayson has to look at first.
