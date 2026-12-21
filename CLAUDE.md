# Notes for Claude

## Automerge label (21 December 2026)

When a pull request's checks are expected to pass and Jayson asked for the change, add the automerge label so it merges on its own once green.

`.github/workflows/automerge.yml` squash-merges an open, non-draft pull request labeled `automerge` once every check and status on its newest commit has finished green, with no merge conflict and no review asking for changes. Add the label with `gh api repos/{owner}/{repo}/issues/{number}/labels -f 'labels[]=automerge'` after opening the pull request (a draft is skipped until it is marked ready). It leaves a comment on the pull request when it merges or when it stops, and it never merges a pull request that changes the automerge workflow itself. Leave the label off anything Jayson has to look at first.
