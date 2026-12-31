# Stacked Pull Requests with Jujutsu (`jj`)

This guide covers the basics of stacked pull requests (PRs) and how to automate them using [`jj_stack_pr.py`](./jj_stack_pr.py).

## What is a Stacked PR?

A **stacked PR** is a chain of small, dependent pull requests where each PR builds on top of the previous one instead of targeting `master` (or `main`) directly:

```text
master
  └── PR #1 (bookmark A: feat/unit-switcher)
        └── PR #2 (bookmark B: feat/bedroom-layout)
              └── PR #3 (bookmark C: docs/stacked-prs)
```

Because each PR's base branch is the commit directly beneath it, GitHub shows **only the diff for that single commit**.

### Why use stacked PRs?

- **Smaller, faster reviews**: Reviewers evaluate one logical change at a time instead of one large PR.
- **Keep moving without blocking**: You can start follow-up work immediately on top of an unmerged commit.
- **Easy updates with `jj`**: Editing or squashing into an earlier commit in `jj` automatically rebases every descendant commit on top of it.

## How `jj` maps to GitHub PRs

GitHub PRs require branch names, whereas `jj` tracks commits by change ID and uses **bookmarks** as branch pointers:

| Concept | `jj` | GitHub |
| :--- | :--- | :--- |
| Unit of work | Commit (`change_id`) | Pull request |
| Branch pointer | Bookmark (e.g., `push-<change_id>`) | Head / base branch |
| Stack base | `trunk()` (e.g., `master`) | Base branch of PR #1 |

## Manual Flow

Before automating, here is what creating a stacked PR manually looks like for a two-commit stack (`commit1` on top of `master`, `commit2` on top of `commit1`):

### 1. Push a bookmark for each commit

With custom branch names:

```bash
jj git push \
  --named feat/unit-switcher=<commit1> \
  --named feat/bedroom-layout=<commit2>
```

Or let `jj` auto-generate `push-<change_id>` bookmark names:

```bash
jj git push -c <commit1> -c <commit2>
```

### 2. Open stacked PRs with `gh`

Point the first PR at `master`, and each subsequent PR at the bookmark directly beneath it:

```bash
# PR #1: bottom of stack -> master
gh pr create --base master --head <bookmark1> --fill

# PR #2: next commit -> PR #1's bookmark
gh pr create --base <bookmark1> --head <bookmark2> --fill
```

## Automating with `jj_stack_pr.py`

[`jj_stack_pr.py`](./jj_stack_pr.py) turns your current linear `jj` stack into stacked GitHub PRs in one command.

### Prerequisites

- `jj` installed and initialized in the repository
- `gh` (GitHub CLI) installed and authenticated (`gh auth status`)
- `python3` available on your `PATH`

### What the script does

1. **Auto-detects the base branch** from `jj trunk()` (override with `--base`).
2. **Collects the linear stack** of non-empty commits in `<base>..@`, skipping empty working-copy commits.
3. **Validates before pushing**—stops early if any commit:
   - has no description (run `jj describe -r <change_id>`),
   - has multiple parents (not a linear stack), or
   - contains unresolved conflicts.
4. **Creates or reuses bookmarks**:
   - Commits without a local bookmark are pushed via `jj git push -c <change_id>`, which creates and tracks `push-<change_id>`.
   - Commits that already have a bookmark are pushed via `jj git push -b <bookmark>`.
5. **Creates or retargets PRs bottom-to-top**:
   - If a bookmark has no open PR, creates one with `gh pr create --base <prev> --head <bookmark> --fill` so GitHub populates the title and body directly from the commit message.
   - If a bookmark already has an open PR whose base branch no longer matches the stack order, updates it with `gh pr edit <number> --base <prev>`.

### Usage

```bash
# Preview the plan without pushing or creating/editing PRs
./jj_stack_pr.py --dry-run

# Push all commits in the stack and create/update PRs
./jj_stack_pr.py
```

### Options

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--dry-run` | off | Print the detected stack, push commands, and PR actions without making changes. |
| `--draft` | off | Open newly created PRs as drafts. |
| `--base <branch>` | `trunk()` | Override the auto-detected base branch (e.g., `main`). |
| `--rev <revset>` | `@` | Stop the stack at a specific revision instead of `@`. |
| `--remote <name>` | `origin` | Git remote to push bookmarks to. |
| `--sync` | off | Fetch remote, abandon bottom commits whose PRs are merged, rebase remaining stack onto the base branch, and push/retarget open PRs. |
| `--config-delete-branch-on-merge` | off | One-time repo config: enable GitHub's "Automatically delete head branches" setting. |
| `--config-squash-merge-only` | off | One-time repo config: allow squash and merge only (disables merge commits and rebase merges). |

## Day-to-Day Workflows

### Addressing review feedback on an earlier PR

1. Edit or squash changes into the commit you want to update:
   ```bash
   jj edit <change_id>
   # ...make edits...
   jj new <top_change_id>
   ```
   `jj` automatically rebases every descendant commit on top of the updated commit.
2. Push all updated bookmarks (and confirm PR bases are still wired correctly):
   ```bash
   ./jj_stack_pr.py
   ```

### Merging and syncing the stack

Merge the bottom PR directly with `gh`:

```bash
gh pr merge <pr_number> --squash --delete-branch
```

Then run `--sync` to fetch, abandon the merged commit(s), rebase the remaining stack onto `master`, push updated bookmarks, and ensure the new bottom open PR targets `master`:

```bash
# Preview what --sync will do
./jj_stack_pr.py --sync --dry-run

# Execute the sync
./jj_stack_pr.py --sync
```

### Using the script in other repositories

To run it from any `jj` repository without copying it into each repo, symlink it onto your `PATH`:

```bash
ln -s "$(pwd)/jj_stack_pr.py" ~/.local/bin/jj-stack-pr
```
