"""Merge only reviewed bot heads with explicitly required, passing checks.

Run from the default branch; never check out a pull request with this token.
Repositories without a required Build check remain open for manual review.
Vercel projects must also make their deployment check required before enabling
this workflow. Ordinary merge rules remain authoritative at the merge request.
"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

CHECK_FIELDS = 'name,bucket,state,workflow'

BOTS = {
    'dependabot': {'dependabot[bot]'},
    'other': {'snyk-bot', 'sourcery-ai[bot]', 'deepsource-autofix[bot]', 'copilot-swe-agent[bot]'},
}


def decision(pr, required, checks, expected_head, allowed):
    if pr.get('state') != 'open' or pr.get('draft') or pr.get('user', {}).get('login') not in allowed:
        return 'not an eligible open bot PR'
    if pr.get('head', {}).get('repo', {}).get('full_name') != pr.get('base', {}).get('repo', {}).get('full_name'):
        return 'fork PR requires manual review'
    if pr.get('base', {}).get('ref') != pr.get('base', {}).get('repo', {}).get('default_branch'):
        return 'not targeting the default branch'
    if pr.get('head', {}).get('sha') != expected_head:
        return 'PR head changed'
    if pr.get('mergeable') is not True or pr.get('mergeable_state') != 'clean':
        return 'mergeability or repository rules are not satisfied'
    if not required or not any(c.get('name') == 'Build' and c.get('workflow') == 'Build Check' for c in required):
        return 'a required Build Check / Build result is missing'
    if any(c.get('bucket') != 'pass' for c in required):
        return 'required checks have not all passed'
    if not checks or any(c.get('bucket') not in {'pass', 'skipping'} for c in checks):
        return 'other checks are unfinished or unsuccessful'
    if not any(c.get('name') == 'Build' and c.get('workflow') == 'Build Check' and c.get('state') == 'SUCCESS' for c in checks):
        return 'the current head has no successful Build Check / Build'
    return None


_REPO = r'[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*/[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*'
_ALLOWED_COMMANDS = [
    (re.compile(rf'^api repos/{_REPO}/pulls/\d+$'), False),
    (re.compile(rf'^api --paginate --slurp repos/{_REPO}/pulls\?state=open&per_page=100$'), False),
    (re.compile(rf'^pr checks [1-9]\d* --repo {_REPO} --json {re.escape(CHECK_FIELDS)}$'), True),
    (re.compile(rf'^pr checks [1-9]\d* --repo {_REPO} --required --json {re.escape(CHECK_FIELDS)}$'), True),
    (re.compile(rf'^api --method PUT repos/{_REPO}/pulls/\d+/merge -f merge_method=squash -f sha=[0-9a-f]{{40}}$'), False),
]


def allowed_command(args, checks=False):
    joined = ' '.join(args)
    return any(pattern.fullmatch(joined) and checks == is_checks
               for pattern, is_checks in _ALLOWED_COMMANDS)


def gh(*args, checks=False):
    if not allowed_command(args, checks):
        raise ValueError('command form not allowed')
    executable = shutil.which('gh')
    if not executable or not Path(executable).is_absolute():
        raise RuntimeError('gh CLI not found')
    result = subprocess.run([executable, *args], capture_output=True, text=True,
                            timeout=45, check=False, shell=False)
    # gh pr checks uses 8 for pending and 1 for failed checks. Its JSON is still
    # evaluated below. Missing/malformed output or API failures never pass.
    accepted = {0, 1, 8} if checks else {0}
    if result.returncode not in accepted:
        raise RuntimeError('GitHub request failed')
    return json.loads(result.stdout)


def inspect_and_merge(repo, number, allowed, event_head=None, dry_run=False):
    endpoint = f'repos/{repo}/pulls/{number}'
    pr = gh('api', endpoint)
    head = pr['head']['sha']
    preliminary = decision(pr, [], [], event_head or head, allowed)
    if preliminary != 'a required Build Check / Build result is missing':
        return preliminary
    required = gh('pr', 'checks', str(number), '--repo', repo, '--required', '--json', CHECK_FIELDS, checks=True)
    checks = gh('pr', 'checks', str(number), '--repo', repo, '--json', CHECK_FIELDS, checks=True)
    reason = decision(pr, required, checks, head, allowed)
    if reason:
        return reason
    # Fetch metadata again after the potentially multi-request check lookup.
    latest = gh('api', endpoint)
    reason = decision(latest, required, checks, head, allowed)
    if reason:
        return reason
    if dry_run:
        return 'eligible (dry run; no merge requested)'
    # REST enforces the exact head SHA and normal branch rules. No admin bypass
    # or queued auto-merge; a refusal leaves the PR open.
    result = gh('api', '--method', 'PUT', f'{endpoint}/merge', '-f', 'merge_method=squash', '-f', f'sha={head}')
    return 'merged checked head' if result.get('merged') is True else 'merge refused; PR left open'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--group', choices=BOTS, required=True)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    repo = os.environ['GITHUB_REPOSITORY']
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo):
        raise ValueError('Invalid repository')
    event = json.loads(Path(os.environ['GITHUB_EVENT_PATH']).read_text(encoding='utf-8'))
    event_head = event.get('workflow_run', {}).get('head_sha') or event.get('sha')
    pages = gh('api', '--paginate', '--slurp', f'repos/{repo}/pulls?state=open&per_page=100')
    for pr in (pr for page in pages for pr in page):
        if pr['user']['login'] not in BOTS[args.group] or (event_head and pr['head']['sha'] != event_head):
            continue
        try:
            outcome = inspect_and_merge(repo, pr['number'], BOTS[args.group], event_head, args.dry_run)
        except (RuntimeError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            outcome = 'check lookup failed or returned incomplete data; PR left open'
        print(f"PR #{pr['number']}: {outcome}")


if __name__ == '__main__':
    main()
