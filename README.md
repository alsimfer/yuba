# Yuba

Offline-first **OpenTofu / Terraform static HCL evaluator and interactive infrastructure diagrammer**.

Yuba parses and evaluates Terraform/OpenTofu repositories statically in pure Python (no `tofu init`, no cloud credentials, no provider plugins, no code execution) and renders a self-contained single-file HTML diagram powered by an **O(N) linear-time constraint-based layout engine** and Canvas 2D renderer.

![Yuba demo: grouped overview, dependencies on hover, blast radius, Network view and light theme](https://raw.githubusercontent.com/alsimfer/yuba/main/docs/demo.gif)

*Shown: [`terraform-aws-modules/terraform-aws-vpc/examples/complete`](https://github.com/terraform-aws-modules/terraform-aws-vpc/tree/master/examples/complete).*

## Install

```bash
uvx yuba diagram . -o diagram.html   # run without installing (needs uv)
pip install yuba                     # Python 3.12 or newer
```

Standalone binaries (no Python needed) are attached to every [release](https://github.com/alsimfer/yuba/releases) for
`linux-amd64`, `linux-arm64` (glibc 2.36 or newer, so not Alpine) and `darwin-arm64`, with `SHA256SUMS.txt`:

```bash
curl -fsSL -o yuba https://github.com/alsimfer/yuba/releases/latest/download/yuba-linux-amd64
chmod +x yuba && ./yuba --version
```

## Quick Start (from a clone)

```bash
make setup
make demo            # Generate realistic AWS demo + build/demo/demo-120.html
make serve           # Serve interactively on http://127.0.0.1:8765 (persists yuba.layout.json & yuba.links.json)
make hub             # Landing page for many infras on http://127.0.0.1:8765
```

## CLI Usage

```bash
uv run yuba diagram ./path/to/tf -o diagram.html
uv run yuba serve                                  # hub: open any directory or repository, list recent ones
uv run yuba serve ./path/to/tf --port 8765         # one infra at / (add --hub to open it in the hub)
uv run yuba diff ./v1 ./v2 -o diff.html
uv run yuba diff ./repo --git-refs main feature-branch -o diff.html
uv run yuba links ./path/to/tf --fix-moved
uv run yuba eval ./path/to/tf --validate
```

`dir` may also be a git or archive URL, which is downloaded into `~/.cache/yuba` (`YUBA_CACHE_DIR`) and never executed:
`uv run yuba diagram 'https://github.com/org/repo//envs/prod?ref=v1.2.0'` (also `git@host:org/repo.git`, `file://…`,
`https://<any host>/<group>/<repo>`, and GitHub or GitLab folder links, self-hosted GitLab included:
`https://gitlab.example.com/group/repo/-/tree/<branch>/<dir>`). Child modules from git, registries (`version = "~> 5.0"` constraints resolved) or archives are
fetched only with `--fetch`; without it they stay empty placeholder boxes, and `.terraform/modules` from `tofu init` is reused.

`yuba serve` binds to `127.0.0.1` and only accepts same-origin JSON writes with a local `Host` header (no cross-site or
DNS-rebinding writes). `--host 0.0.0.0` prints a warning: anyone who can reach the port can then overwrite the layout and links.

## Diagrams in a Terraform repository (CI)

- `--deterministic` (`diagram`, `diff`, `eval`) leaves out the timestamp and absolute paths, so unchanged Terraform gives a
  byte-for-byte identical file and no commit noise. `plantimestamp()` is shown as unknown.
- `--check` (`diagram`, `diff`) writes nothing and exits 1 when the `-o` file (and `--json` file) is missing or out of date,
  0 when it matches and 2 on errors such as a missing directory. It implies `--deterministic`.
- With `CI` set, `--check` or `--no-recent` the run is not added to the hub's recent list.

Pin the version: a new Yuba release may render the same Terraform differently. The other inputs must match too: the diagram
title is the directory name, and remote modules appear only with `--fetch` or an existing `.terraform/modules`. With
`--fetch`, create and check the file in the same environment, as `path.module` of a downloaded module depends on the cache location.

Either let CI commit the diagram on the default branch, or let authors commit it and check it in pull requests.

**GitHub Actions**

```yaml
name: Infrastructure diagram
on:
  push:
    branches: [main]
  pull_request:

jobs:
  update:
    if: github.event_name == 'push'
    runs-on: ubuntu-latest
    permissions:
      contents: write
    steps:
      - uses: actions/checkout@v7
      - uses: astral-sh/setup-uv@v10.4.2
      - run: uvx yuba@0.1.0 diagram infra -o docs/infra.html --deterministic
      - name: Commit if changed
        run: |
          git add docs/infra.html
          git diff --cached --quiet && exit 0
          git config user.name "github-actions[bot]"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
          git commit -m "docs: update infrastructure diagram"
          git push

  check: # instead of `update`: fails the pull request when the diagram is stale
    if: github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: astral-sh/setup-uv@v10.4.2
      - run: uvx yuba@0.1.0 diagram infra -o docs/infra.html --check
```

**GitLab CI** (`update` needs *Settings → CI/CD → Job token permissions → Allow Git push requests to the repository*)

```yaml
diagram:update:
  image: ghcr.io/astral-sh/uv:python3.13-bookworm
  rules:
    - if: $CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH
  script:
    - uvx yuba@0.1.0 diagram infra -o docs/infra.html --deterministic
    - git add docs/infra.html
    - |
      if ! git diff --cached --quiet; then
        git -c user.name=yuba -c user.email=yuba@example.invalid commit -m "docs: update infrastructure diagram [skip ci]"
        git push "https://gitlab-ci-token:${CI_JOB_TOKEN}@${CI_SERVER_FQDN}/${CI_PROJECT_PATH}.git" "HEAD:${CI_COMMIT_BRANCH}"
      fi

diagram:check: # instead of `diagram:update`
  image: ghcr.io/astral-sh/uv:python3.13-bookworm
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
  script:
    - uvx yuba@0.1.0 diagram infra -o docs/infra.html --check
```

## Hub

`yuba serve` without a directory shows a landing page: open a local path or a Git/archive URL, optionally with var files
(those found in a local repo are offered as buttons), and reopen, re-evaluate or remove recent infras.

- Every infra has a readable URL to bookmark: `/d/prod-infra`, with a var file `/d/vpc-example/staging`. A second
  repo with the same name gets `-2`. After a restart the page is evaluated again on the first visit.
- `/open?source=<path or URL>&var_file=<file>&fetch=1` opens a known infra directly. For anything new it only fills in the
  form, because a link on another website must not start a download.
- The list is `~/.cache/yuba/recent.json` (50 newest). `yuba diagram` and `yuba serve <dir>` add to it as well. It holds
  paths, URLs and counts, no values. Credentials are removed from URLs; use SSH or a git credential helper for private repos.
- **Re-evaluate** reads the directory again. A repository opened by URL is evaluated from its cached clone, which is not
  updated; delete `~/.cache/yuba/git` to download it again (this also deletes layouts and links saved for such clones).

Optional files in a Terraform root directory:
- `yuba.values.json` — supply known values for unset variables or computed attributes (`{"variables": {...}, "attributes": {...}}`).
- `yuba.rules.json` — extend built-in AWS semantic rules (`src/yuba/rules/aws.json`).
- `yuba.links.json` — persistent custom architecture links (automatically follow `moved` blocks; conflicts flagged when endpoints vanish).
- `yuba.layout.json` — persistent `Top`/`Center`/`Bottom` slots and drag-and-drop `leftOf` relative placements (automatically follow `moved` blocks).

## Using the diagram

- Click a box for metadata, value flow, semantic links and attributes; click a module or **Variables** for its variables,
  locals and outputs; click a variable to dim everything it does not reach. **Blast radius** highlights what depends on a box.
- **Top / Center / Bottom** puts a box or group in a band; drag a box onto another box of the same group to place it to its
  left (a ghost and a "Place left of this" marker show the drop). Collapsed groups keep their edges, drawn to the group box.
- Edges rest as faint hairlines. Point at a card or a collapsed group to light its edges, with arrowheads and labels
  (`20 refs`, attribute, port); selecting a card or group, or **Blast radius**, keeps them lit, also in exports.
  Dashes march along lit edges in their direction for 3 seconds after the highlight changes (not above 30 lit edges or
  with the system's reduced-motion setting).
- **Edges = None** draws no lines at all, also not for the selection or on hover.
- **Services** pills remove a service's blocks from the diagram; `Shift`+click shows only that service, **+N more** lists
  the smaller ones, **Show all** restores everything.
- The sun/moon button switches between light and dark (default: the system setting; the choice is kept in the browser).
  SVG and PNG exports use the active theme.
- Keys: `/` search (arrows + Enter pick a hit), `Ctrl+Z` / `Ctrl+Y` (or `Ctrl+Shift+Z`) undo/redo, `Esc` closes, a second
  `Esc` clears the selection, `+` / `-` zoom, `F` or `0` fit.
- Saves (`yuba serve`) show a toast at the lower left for 2.5 s; a failed save stays with **Try again**.
- **Export**: SVG (vector, whole diagram), PNG (whole diagram at up to 2x, reduced to stay within browser canvas limits),
  view link (`#group=…&edges=…&theme=…&hide=…&select=…&x=…&y=…&z=…`), `yuba.layout.json`, `yuba.links.json`.

## Verification & Hard Bars

```bash
make check       # Build frontend + ruff + mypy + pytest + vitest
make bar-tofu    # Hard Bar 1: exact byte-for-byte comparison against real `tofu` (18 cases, 3,000+ resources)
make bar-layout  # Hard Bar 2: O(N) layout scaling 100 → 100,000 nodes + 6 adversarial shapes
make prove       # Oracle fault-injection self-test (proves dropped/mutated/leaked bugs are caught)
make remote      # Offline remote git module placeholder + --fetch clone verification
make corpus CORPUS_DIR=path/to/tf  # Evaluate a Terraform repository of yours and expect 0 diagnostics
make scenario N=1 # Run verification scenarios N=1..10
```

## Releasing

One-time setup:

1. On PyPI, *Your projects → Publishing → Add a pending publisher*: project `yuba`, owner `alsimfer`, repository `yuba`,
   workflow `release.yml`, environment `pypi`. No API token is stored anywhere.
2. On GitHub, *Settings → Environments*: create `pypi`, ideally with yourself as required reviewer.

Every release:

1. Set the version in `pyproject.toml` and `src/yuba/__init__.py` (a test compares them), run `uv lock`, commit and merge.
2. `git tag vX.Y.Z && git push origin vX.Y.Z`

`release.yml` refuses a tag that differs from the version, smoke-tests the wheel and the three binaries, then publishes to
PyPI and creates the GitHub release. Running it by hand on a branch builds and tests everything without publishing.
Locally: `make dist` (wheel and sdist) and `make binary` (binary for this machine), then `scripts/smoke-wheel.sh dist`.

## Backups

No backup: Yuba is a stateless CLI. Its only user state, `yuba.links.json` and `yuba.layout.json`, lives next to the
Terraform code and belongs in that repository. The cache `~/.cache/yuba` can be deleted at any time;
that also clears the hub's recent list and anything saved for infras opened by URL.

## Secrets

None. Yuba reads no `.env`, no `TF_TOKEN_*` and no tofu credentials files, so private registries are not supported.

Values marked `sensitive` never reach the JSON or HTML output. Secrets the author did not mark are hidden too, as
`(sensitive)`: by name (`password`, `api_key`, `client_secret`, …), by resource type (`aws_secretsmanager_secret_version`, SSM
`SecureString`, `kubernetes_secret`, …), by pattern (private keys, AWS/GitHub/GitLab/Slack/Stripe/Google tokens, JWTs, credentials
in URLs, `PASSWORD=…` in scripts), and wherever a value derived from such a secret is used. This is a safety net and cannot
recognise every secret (a password called `foo`): mark secrets `sensitive`, and check a diagram before sharing it.

## Logging

CLI output only (stdout/stderr of the invoking terminal); nothing is written to log files.

## License

[MIT](LICENSE)
