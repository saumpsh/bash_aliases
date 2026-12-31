#!/usr/bin/env python3
"""Create or update stacked GitHub PRs for the current Jujutsu (jj) stack.

Walks the linear stack of non-empty commits in `<base>..@`, creates/pushes
bookmarks as needed (reusing existing bookmarks), and opens or retargets one
GitHub PR per commit in bottom-to-top order using the `gh` CLI.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass

RECORD_SEP = "\x1e"
FIELD_SEP = "\x1f"


@dataclass
class Commit:
    change_id: str
    commit_id: str
    empty: bool
    conflict: bool
    parent_count: int
    bookmarks: list[str]
    subject: str


def run(cmd: list[str], *, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(cmd, text=True, capture_output=capture)
    if check and result.returncode != 0:
        stderr = (result.stderr or "").strip()
        stdout = (result.stdout or "").strip()
        details = stderr or stdout or f"exit code {result.returncode}"
        raise RuntimeError(f"Command failed: {' '.join(cmd)}\n{details}")
    return result


def detect_base_branch(remote: str) -> str:
    res = run(
        [
            "jj", "--no-pager", "log",
            "-r", "trunk()",
            "--no-graph",
            "-T", 'local_bookmarks.map(|b| b.name()).join(",")',
        ]
    )
    local = [b.strip() for b in res.stdout.strip().split(",") if b.strip()]
    if len(local) == 1:
        return local[0]

    res = run(
        [
            "jj", "--no-pager", "log",
            "-r", "trunk()",
            "--no-graph",
            "-T", f'remote_bookmarks.filter(|b| b.remote() == "{remote}").map(|b| b.name()).join(",")',
        ]
    )
    remote_bms = [b.strip() for b in res.stdout.strip().split(",") if b.strip()]
    if len(remote_bms) == 1:
        return remote_bms[0]

    raise RuntimeError(
        "Could not auto-detect a single base branch from trunk(). "
        "Please pass --base <branch> explicitly."
    )


def get_stack_commits(base_rev: str, head_rev: str) -> list[Commit]:
    revset = f"{base_rev}..{head_rev}"
    template = (
        f'change_id.short(12) ++ "{FIELD_SEP}" ++ '
        f'commit_id.short(12) ++ "{FIELD_SEP}" ++ '
        f'empty ++ "{FIELD_SEP}" ++ '
        f'conflict ++ "{FIELD_SEP}" ++ '
        f'parents.len() ++ "{FIELD_SEP}" ++ '
        f'local_bookmarks.map(|b| b.name()).join(",") ++ "{FIELD_SEP}" ++ '
        f'description.first_line() ++ "{RECORD_SEP}"'
    )
    res = run(
        [
            "jj", "--no-pager", "log",
            "-r", revset,
            "--reversed",
            "--no-graph",
            "-T", template,
        ]
    )

    commits: list[Commit] = []
    for raw in res.stdout.split(RECORD_SEP):
        raw = raw.strip("\n")
        if not raw:
            continue
        fields = raw.split(FIELD_SEP, 6)
        if len(fields) != 7:
            raise RuntimeError(f"Unexpected jj log output format: {raw!r}")

        change_id, commit_id, empty_s, conflict_s, parents_s, bms_s, subject = fields
        empty = empty_s.strip() == "true"
        conflict = conflict_s.strip() == "true"
        parent_count = int(parents_s.strip())
        bookmarks = [b.strip() for b in bms_s.split(",") if b.strip()]

        commits.append(
            Commit(
                change_id=change_id.strip(),
                commit_id=commit_id.strip(),
                empty=empty,
                conflict=conflict,
                parent_count=parent_count,
                bookmarks=bookmarks,
                subject=subject.strip(),
            )
        )
    return commits


def pick_bookmark(commit: Commit) -> str | None:
    if not commit.bookmarks:
        return None
    # Prefer an existing push-<change_id> bookmark if present, else first bookmark
    for bm in commit.bookmarks:
        if bm.startswith(f"push-{commit.change_id[:8]}"):
            return bm
    return commit.bookmarks[0]


def find_pr_state(head: str) -> tuple[dict | None, dict | None]:
    """Return (open_pr, merged_pr) for the given head branch."""
    res = run(
        [
            "gh", "pr", "list",
            "--head", head,
            "--state", "all",
            "--limit", "5",
            "--json", "number,url,state,baseRefName,title",
        ]
    )
    prs = json.loads(res.stdout)
    open_pr = next((p for p in prs if p.get("state") == "OPEN"), None)
    merged_pr = next((p for p in prs if p.get("state") == "MERGED"), None)
    return open_pr, merged_pr


def sync_stack(base_branch: str, head_rev: str, remote: str, dry_run: bool) -> bool:
    """Fetch remote, drop contiguous bottom commits whose PRs are merged, and rebase the rest.

    Returns True if the caller should continue pushing/updating PRs, or False if done (e.g. dry-run).
    """
    # Capture bookmark names BEFORE `jj git fetch`, because fetch deletes local
    # tracked bookmarks whose remote branch was deleted on merge.
    pre_fetch_bookmarks: dict[str, str] = {}
    for c in get_stack_commits(base_branch, head_rev):
        bm = pick_bookmark(c)
        if bm:
            pre_fetch_bookmarks[c.change_id] = bm

    fetch_cmd = ["jj", "--no-pager", "git", "fetch", "--remote", remote]
    if dry_run:
        print(f"[dry-run] {' '.join(fetch_cmd)}")
    else:
        print(f"Fetching from {remote}...")
        run(fetch_cmd, capture=False)

    all_commits = get_stack_commits(base_branch, head_rev)
    commits = [c for c in all_commits if not c.empty]
    if not commits:
        print(f"No non-empty commits found in {base_branch}..{head_rev}. Nothing to sync.")
        return False

    # Find the contiguous prefix of commits whose PRs are already merged (and not open)
    merged_prefix: list[tuple[Commit, str, int]] = []
    first_unmerged_idx: int | None = None
    for i, c in enumerate(commits):
        bm = pick_bookmark(c) or pre_fetch_bookmarks.get(c.change_id)
        if not bm:
            first_unmerged_idx = i
            break
        open_pr, merged_pr = find_pr_state(bm)
        if merged_pr and not open_pr:
            merged_prefix.append((c, bm, merged_pr["number"]))
        else:
            first_unmerged_idx = i
            break

    if not merged_prefix:
        print(f"No merged PRs found at the bottom of the stack; rebasing onto {base_branch}...")
        rebase_cmd = [
            "jj", "--no-pager", "rebase", "--skip-emptied",
            "-s", commits[0].change_id, "-d", base_branch,
        ]
        if dry_run:
            print(f"[dry-run] {' '.join(rebase_cmd)}")
            return False
        run(rebase_cmd, capture=False)
        return True

    print(f"Detected {len(merged_prefix)} merged commit(s) at the bottom of the stack:")
    for c, bm, pr_num in merged_prefix:
        print(f"  - {c.change_id} [{bm}] (PR #{pr_num} merged): {c.subject}")

    if first_unmerged_idx is not None:
        rebase_target = commits[first_unmerged_idx].change_id
        rebase_cmd = [
            "jj", "--no-pager", "rebase", "--skip-emptied",
            "-s", rebase_target, "-d", base_branch,
        ]
    else:
        # All non-empty commits are merged; move @ onto base_branch if it's a descendant
        rebase_cmd = ["jj", "--no-pager", "rebase", "-s", head_rev, "-d", base_branch]

    abandon_ids = [c.change_id for c, _, _ in merged_prefix]
    abandon_cmd = ["jj", "--no-pager", "abandon", *abandon_ids]

    if dry_run:
        print(f"[dry-run] {' '.join(rebase_cmd)}")
        print(f"[dry-run] {' '.join(abandon_cmd)}")
        return False

    print(f"Rebasing remaining stack onto {base_branch}...")
    run(rebase_cmd, capture=False)
    print(f"Abandoning merged commit(s): {', '.join(abandon_ids)}")
    run(abandon_cmd, capture=False)
    return first_unmerged_idx is not None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Create or update stacked GitHub PRs for the current jj commit stack."
    )
    parser.add_argument(
        "--base",
        help="Base branch name (default: auto-detected from jj trunk()).",
    )
    parser.add_argument(
        "--rev",
        default="@",
        help="Top revision of the stack (default: @).",
    )
    parser.add_argument(
        "--remote",
        default="origin",
        help="Git remote to push to (default: origin).",
    )
    parser.add_argument(
        "--draft",
        action="store_true",
        help="Open newly created PRs as drafts.",
    )
    parser.add_argument(
        "--sync",
        action="store_true",
        help="Fetch remote, abandon bottom commits whose PRs are merged, rebase remaining stack onto base, and push/retarget PRs.",
    )
    parser.add_argument(
        "--config-delete-branch-on-merge",
        action="store_true",
        help="One-time repo config: enable GitHub's 'Automatically delete head branches' setting.",
    )
    parser.add_argument(
        "--config-squash-merge-only",
        action="store_true",
        help="One-time repo config: allow squash and merge only (disables merge commits and rebase merges).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned actions without pushing or calling gh pr create/edit.",
    )
    args = parser.parse_args()

    repo_edit_flags: list[str] = []
    if args.config_delete_branch_on_merge:
        repo_edit_flags.append("--delete-branch-on-merge")
    if args.config_squash_merge_only:
        repo_edit_flags.extend([
            "--enable-squash-merge",
            "--enable-merge-commit=false",
            "--enable-rebase-merge=false",
        ])

    if repo_edit_flags:
        cmd = ["gh", "repo", "edit", *repo_edit_flags]
        if args.dry_run:
            print(f"[dry-run] {' '.join(cmd)}")
        else:
            print(f"Updating repository settings: {' '.join(cmd)}")
            try:
                run(cmd, capture=False)
            except RuntimeError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1

    try:
        base_branch = args.base or detect_base_branch(args.remote)
        if args.sync:
            should_continue = sync_stack(base_branch, args.rev, args.remote, args.dry_run)
            if not should_continue:
                return 0
        all_commits = get_stack_commits(base_branch, args.rev)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    commits = [c for c in all_commits if not c.empty]
    skipped_empty = len(all_commits) - len(commits)

    if not commits:
        print(f"No non-empty commits found in {base_branch}..{args.rev}. Nothing to do.")
        return 0

    # Validate stack before pushing anything
    for c in commits:
        if c.parent_count != 1:
            print(
                f"Error: Commit {c.change_id} has {c.parent_count} parents. "
                "This script only supports a linear stack of single-parent commits.",
                file=sys.stderr,
            )
            return 1
        if c.conflict:
            print(
                f"Error: Commit {c.change_id} has unresolved conflicts. "
                "Resolve them before creating stacked PRs.",
                file=sys.stderr,
            )
            return 1
        if not c.subject:
            print(
                f"Error: Commit {c.change_id} has no description. "
                f"Run `jj describe -r {c.change_id}` first.",
                file=sys.stderr,
            )
            return 1

    print(f"Base branch: {base_branch} (remote: {args.remote})")
    if skipped_empty:
        print(f"Skipping {skipped_empty} empty commit(s).")
    print(f"Found {len(commits)} commit(s) in stack:\n")

    plan: list[tuple[Commit, str, bool]] = []
    for i, c in enumerate(commits, start=1):
        existing_bm = pick_bookmark(c)
        bm = existing_bm or f"push-{c.change_id}"
        is_new = existing_bm is None
        status = "new bookmark" if is_new else "existing bookmark"
        print(f"  {i}. {c.change_id} [{bm}] ({status}): {c.subject}")
        plan.append((c, bm, is_new))
    print()

    if args.dry_run:
        prev = base_branch
        for i, (c, bm, is_new) in enumerate(plan, start=1):
            push_cmd = (
                f"jj git push --remote {args.remote} -c {c.change_id}"
                if is_new
                else f"jj git push --remote {args.remote} -b {bm}"
            )
            draft_flag = " --draft" if args.draft else ""
            print(f"[dry-run] {i}. {push_cmd}")
            print(f"[dry-run]    ensure PR: {bm} -> {prev}{draft_flag} | {c.subject}")
            prev = bm
        return 0

    # Push bookmarks (new via -c, existing via -b)
    push_cmd = ["jj", "--no-pager", "git", "push", "--remote", args.remote]
    for c, bm, is_new in plan:
        if is_new:
            push_cmd.extend(["-c", c.change_id])
        else:
            push_cmd.extend(["-b", bm])

    print(f"Pushing stack: {' '.join(push_cmd)}")
    try:
        run(push_cmd, capture=False)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    # Create or retarget PRs bottom-to-top
    prev_base = base_branch

    print()
    for i, (c, bm, _is_new) in enumerate(plan, start=1):
        try:
            existing_pr, _ = find_pr_state(bm)
        except RuntimeError as exc:
            print(f"Error checking PR for {bm}: {exc}", file=sys.stderr)
            return 1

        if existing_pr:
            pr_num = existing_pr["number"]
            pr_url = existing_pr["url"]
            cur_base = existing_pr["baseRefName"]
            if cur_base != prev_base:
                print(f"{i}. Retargeting PR #{pr_num} ({bm}): {cur_base} -> {prev_base}")
                try:
                    run(["gh", "pr", "edit", str(pr_num), "--base", prev_base], capture=False)
                except RuntimeError as exc:
                    print(f"Error: {exc}", file=sys.stderr)
                    return 1
            else:
                print(f"{i}. PR #{pr_num} already up to date ({bm} -> {prev_base}): {pr_url}")
        else:
            create_cmd = [
                "gh", "pr", "create",
                "--base", prev_base,
                "--head", bm,
                "--fill",
            ]
            if args.draft:
                create_cmd.append("--draft")

            print(f"{i}. Creating PR ({bm} -> {prev_base}): {c.subject}")
            try:
                res = run(create_cmd)
            except RuntimeError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1

            pr_url = res.stdout.strip().splitlines()[-1]
            print(f"   Created: {pr_url}")

        prev_base = bm

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
