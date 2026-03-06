# PR Contributor Check

Detect crypto mining bot pull requests by analyzing contributor behavior.

## What it does

Cross-references GitHub profiles with the gittensor miner registry and analyzes activity patterns to produce a risk score from 0 to 100. The script checks a range of signals including known miner registration, PR spray behavior across unrelated repositories, suspicious commit metadata, empty or minimal GitHub profiles, high fork ratios, and elevated PR rejection rates.

## Prerequisites

- Python 3.8+
- [gh CLI](https://cli.github.com)

## Setup

```bash
git clone https://github.com/nul800sebastiaan/pr-contributor-check.git
cd pr-contributor-check
gh auth login
```

Note: `gh auth login` opens your browser for OAuth authentication — no personal access token needed.

## Usage

Check a single user:

```bash
python3 check-contributor.py --user <username>
```

Check multiple users:

```bash
python3 check-contributor.py --user user1 user2 user3
```

Check specific PRs on a repository:

```bash
python3 check-contributor.py --repo owner/repo 123 456
```

Check all open PRs on a repository:

```bash
python3 check-contributor.py --repo owner/repo --open
```

Combined — check a user and all open PRs on a repository:

```bash
python3 check-contributor.py --user someuser --repo owner/repo --open
```

## Understanding the output

- Each contributor receives a score from 0 to 100, displayed as a visual bar.
- Risk levels: MINIMAL (0-19), LOW (20-39), MEDIUM (40-69), HIGH (70-100).
- Individual signals are listed with their severity (critical, high, medium, or low) and their contribution to the total score.
- When checking multiple PRs or users, a summary table is shown at the end.
- GitHub API rate limit usage is displayed after each run.

## Signals checked

- **Registered gittensor miner** — cross-references the contributor's GitHub user ID with the gittensor miner registry API
- **Gittensor PR spray** — PRs submitted to many repositories in a pattern consistent with gittensor mining activity
- **Empty or minimal GitHub profile** — no bio, website, or public activity
- **Very new account** — account created recently relative to the PR date
- **High fork ratio** — repositories are almost entirely forks with little original work
- **Fork creation clustering** — many forks created in a very short time window
- **PR spray across unrelated repos** — high volume of PRs across repositories with no thematic connection
- **Suspicious commit metadata** — commit author details that do not match the GitHub account or follow known bot patterns
- **High PR velocity** — unusually high number of PRs submitted in a short period
- **Extreme PR volume** — total PR count far exceeding normal contributor behavior
- **High PR rejection rate** — most submitted PRs are closed without merging
- **No prior repo engagement** — no issues, comments, or other activity on the target repository before submitting a PR

## License

MIT
