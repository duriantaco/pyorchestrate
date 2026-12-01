# stagehands user guide

Run Codex, Claude Code, and Gemini CLI roles from one terminal board. Give each role a Git checkout and an assignment, then start it when you are ready. Use a handoff when one role needs to pass work to another.

## Quickstart

### Install and sign in

Use macOS or Linux with Python 3.11 or newer, Git, and at least one provider CLI. Install `tmux` to use the board (`stagehands doctor --fix` can detect your package manager and install it for you). The other stagehands commands work in a regular terminal.

Install into an isolated environment with one command (avoids PEP 668 system-Python errors and links `~/.local/bin/stagehands`):

```sh
curl -fsSL https://raw.githubusercontent.com/duriantaco/stagehands/main/install.sh | sh
```

Or from a local clone:

```sh
./install.sh
```

Open `codex` or `claude` and sign in before starting agents. Use the same provider in both roles if you sign in to just one. Back in the shell, run the checks and start the daemon.

```sh
stagehands doctor --fix
stagehands daemon start
```

### Open your first board

For a quick single-agent task inside any local Git repository, run `quick` (auto-registering the repo if needed), or use `spawn` to pick a collaboration mode (`team`, `review`, `pipeline`, or `parallel`), number of tmux panes, providers (`codex`, `claude`, `gemini`), models, and prompt:

```sh
stagehands spawn                                                                  # interactive wizard
stagehands spawn --mode team --agents lead:claude:sonnet,rev:codex --start --board
stagehands spawn --mode parallel --agents claude:sonnet,codex,gemini --prompt "Fix bug X" --start --board
stagehands quick 'Fix checkout validation and run the tests.' --branch fix/checkout --board
```

Use `stagehands board TASK --panes N` (or `STAGEHANDS_MAX_PANES=N`) to control how many role panes are tiled simultaneously (0–16, default 6). Managed agents can also spawn collaborating subagents dynamically (`stagehands_spawn_subagent` / `stagehands subagent`), route results to other agents (`handoff_to`), and relay multi-hop handoffs automatically (`STAGEHANDS_MAX_AUTO_HOPS`, default 8).

For multi-repo or multi-agent workflows, the example below uses two existing Git clones, `./api` and `./web`. Run these commands from their parent directory, or replace the paths with the locations of your clones.

```sh
stagehands repo add api ./api
stagehands repo add web ./web
stagehands workflow init --repo api
```

Open the generated `stagehands.yaml` in your editor. Replace its contents with the [workflow example](#workflow-yaml), and adapt the prompts and providers to your project. Then apply it and open the board.

```sh
stagehands workflow apply
stagehands board checkout-v2
```

Applying the file leaves new roles unstarted. In the **Orchestrator** pane, select `api-dev` with the arrow keys and press **U** to start it. Press **A** to see its activity. Press the letter keys without Shift.

## Tasks and repositories

| Term | What it means | Example |
| --- | --- | --- |
| Task | A named piece of work that groups roles on one board | `checkout-v2` |
| Repository alias | A short name for a registered local Git clone | `api` points to `./api` |
| Role | A named agent with a provider, assignment, and one or more checkouts | `checkout-v2/api-dev` |
| Worktree | The actual directory where the role works | A separate Git worktree created for `api-dev` |
| Native session | The provider's exact conversation, saved for that role | The Codex thread tied to `checkout-v2/api-dev` |

`stagehands board checkout-v2` opens the task. Each role uses the default repository or its own override as its primary repo. Registering a repository records its path. Starting a role provisions its worktrees when needed. Use `stagehands repo list` to see your registered aliases.

**One repository.** From its Git checkout, run `stagehands repo add api .` and `stagehands workflow init --repo api`. In the workflow, keep `repo: api` at the top and omit `repo: web` under the reviewer. Both roles will start in separate worktrees of the same repository by default.

**Two or more repositories.** Register each checkout once and choose the alias under the role that needs it. One task can include API, frontend, and infrastructure roles together.

**Same checkout.** Use this when two roles need the same files, including uncommitted edits. Once the implementer role exists, press **N**, name the new role, and choose **Share another role's checkout** and **read** when prompted. The CLI equivalent adds a new role to the example task.

```sh
stagehands role add checkout-v2/api-reviewer --provider codex \
  --checkout-of checkout-v2/api-dev --access read
```

A read-only reviewer inspects the implementer's checkout using the provider's read-only controls. Use a handoff with a Git diff when the reviewer should keep its own checkout and receive a snapshot of the changes.

### Several repos for one role

Register each repository once. To let one agent change the frontend and API together, give the role a primary repo and one or more extras.

```sh
stagehands repo add web ./web
stagehands repo add api ./api
stagehands up checkout-v2/full-stack --provider codex --repo web --extra-repo api
```

The conversation starts in a workspace with `web/` and `api/` side by side. Both are new managed worktrees. Each starts from its registered repo's current commit, and saved setup commands run in each checkout before the agent starts. Tell the agent which directories to work in and to read each repo's instructions. Keep a separate role per repo when you want independent conversations and explicit handoffs.

The checkout set is fixed once the role is provisioned. Create a new role to change the checkout set after that point. The workspace root and conversation ID are kept on resume. Shared-checkout roles use a single repo.

## Workflow YAML

`workflow init` creates a starter file. The name defaults to `stagehands.yaml` in the current directory. If the file already exists, open it in your editor.

```yaml
task: checkout-v2
repo: api
agents:
  api-dev:
    provider: codex
    prompt: |
      Inspect checkout validation.
      Fix how we handle invalid input and run the tests.
    expected_outcome: The tests pass and the diff is ready to review.
  web-reviewer:
    provider: codex
    repo: web
    prompt: Inspect the web checkout for compatibility risks.
    expected_outcome: A list of risks with supporting file references.
```

- **`task`** names the board. Each key under **`agents`** names a role on that board.
- **`provider`** selects `codex`, `claude`, or `gemini`.
- **`prompt`** and **`expected_outcome`** become the role's saved assignment. The outcome tells the agent what to produce. Check the actual result in the role output.
- **`extra_repos`** optionally lists additional registered repos for a role. For example, set `repo: web` and `extra_repos: [api, docs]` under one agent to give it three sibling worktrees.
- **`branch`** optionally sets a custom Git branch name for a new managed worktree (for example, `branch: feat/checkout-v2`).
- **`repo`** under a role takes priority over the top-level `repo`. Pass `--repo api` to `workflow apply` to fill in a default when the YAML omits a top-level repo.
- **`handoffs`** is optional. Omit it for independent roles in a new task.

Pass an explicit file path to use a different filename.

```sh
stagehands workflow apply ./checkout.yaml
```

Treat applying a workflow as creating or reusing definitions. A repeat apply reuses matching roles and links. If a saved assignment, repo, or link policy conflicts, the apply fails as a whole. For an existing role, use **E** or `role configure` to change its assignment. Choose a new task name to apply a revised workflow as a separate task.

## Handoffs

A link defines one route between roles in a task. Send a handoff with **H** or the CLI. Managed Codex and Claude Code roles can also send one natively when the `stagehands_handoff` tool is available.

### Keep the review manual

Append this top-level block to the YAML and run `stagehands workflow apply` again to add the route.

```yaml
handoffs:
  - from: api-dev
    to: web-reviewer
    wake: manual
```

1. Start `api-dev` and let it make a change.
2. Select `api-dev`, press **H**, and choose `web-reviewer`. Write the review request and choose **Yes** to attach the source checkout's Git diff.
3. Select `web-reviewer` and press **U** when ready. The reviewer gets the message, the attached diff, and its saved assignment. It runs in its own `web` checkout.
4. Open the reviewer's Activity view with **A** to see the delivery receipt. Read the role output for the findings.

The same handoff works from the CLI.

```sh
stagehands handoff checkout-v2/api-dev checkout-v2/web-reviewer \
  --message 'Review the attached API diff for web compatibility.' --diff
stagehands inbox checkout-v2/web-reviewer
stagehands up checkout-v2/web-reviewer
```

The inbox moves from `pending` to `queued` when stagehands queues the turn. It reaches `delivered` when the provider starts that turn. The review result appears in the provider output.

### Wake the reviewer automatically

For a new workflow, set the link's `wake` to `on-handoff` before applying it. That sets the new recipient's activation to `on_event`. For an existing task, update the route and the recipient's activation together.

```sh
stagehands link checkout-v2/api-dev checkout-v2/web-reviewer --wake on-handoff
stagehands role activation checkout-v2/web-reviewer on_event
```

The board equivalents are **L** on the sender and **W** on the recipient. An incoming handoff can start a recipient when the route is enabled and automatic wake is available. A role stopped with **D** or `down` needs an explicit start. A disabled role or paused task also blocks automatic wake.

## Board controls

| Key | Action |
| --- | --- |
| **↑** / **↓** | Select a role in the Orchestrator pane |
| **?** | Open shortcut help |
| **N** / **E** | Add a role (with optional custom branch) or edit its assignment and model |
| **U** | Start the selected role and pick up pending handoffs |
| **S** / **C** | Send a prompt, or interrupt an active turn |
| **A** | Open the selected role's Activity |
| **R** | Open the selected role's diff and use **C** to load PR checks |
| **B** / **!** | Run the repository's saved test/run command in a scrollable panel |
| **O** / **V** | Open a companion shell in the role's worktree, or release and open its native CLI |
| **T** / **/** | Toggle the Needs you filter, or search roles by name, repo, provider, or state |
| **M** / **Tab** | Switch task view (`All tasks` or a single task) without detaching |
| **F** | Mute or unmute terminal and macOS notifications |
| **P** | Review and decide a pending approval for the selected role |
| **I** | Show provider-reported usage and account allowance |
| **H** / **L** / **W** | Send a handoff, configure a route, or set wake mode |
| **Enter** | Focus the selected role's output pane |
| **D** | Stop a role and keep its worktree and conversation |
| **X** / **Z** | Archive a task (keeping worktrees), or delete a role/task and prune worktrees & branches |
| **Q** | Detach the board and leave the daemon running |

Prompts, assignments, and handoff messages wrap as you type. Paste multiple lines or press **Ctrl+N** to add a newline. Press **Enter** to submit or **Esc** to cancel. In Activity, use the arrows to scroll, **End** to jump to the latest event, and **Esc** to return.

From any tmux pane, press **Ctrl+B** then **D** to detach. Use `stagehands board checkout-v2` again to return.

## Activity and usage

Activity shows the current action and elapsed time, plus a timeline of commands, file edits, approvals, turn results, and handoffs the provider reports. If a role is waiting for approval, select it and press **P**. Scroll through the request, use the left or right arrow to choose **Approve** or **Deny**, and press **Enter**. The dialog starts on **Cancel**. From the CLI, use `stagehands approvals` to list requests and `stagehands approve` or `stagehands deny` with the request ID.

Press **T** to see roles with a pending approval or handoff, a failed turn, or a conversation that needs recovery. Press **T** again to show all roles. The board also emits terminal (OSC 9) and macOS notifications when a role needs attention or finishes a turn—press **F** to mute them or set `STAGEHANDS_NOTIFY=off` (or `bell`). Press **I** on a role to see tokens in its active native conversation and any allowance the provider has reported for that sign-in. Account allowance is shared across roles using the same provider configuration and profile. The view shows the observation time and resets when reported, and shows which data is unavailable.

Use these commands to see role status, stream a role's events, or inspect its checkout and session. Press **Ctrl+C** to exit the watcher.

```sh
stagehands ps
stagehands needs checkout-v2
stagehands usage checkout-v2/api-dev
stagehands watch checkout-v2/api-dev --follow
stagehands inspect checkout-v2/api-dev
```

To refresh usage directly with the provider, open its CLI with the same sign-in. Use `/status` in Codex or `/usage` in Claude Code. [Codex usage limits](https://learn.chatgpt.com/docs/pricing#where-can-i-see-my-current-usage-limits) · [Claude Code commands](https://code.claude.com/docs/en/commands)

## Review a role

Press **R** on a role that has a checkout. The review shows its branch, local commit, and committed, staged, and unstaged changes. Untracked files are listed by name. Stage a new file to include its contents. Press **R** again to refresh or **Esc** to go back.

Press **C** in the review to load the branch's PR and checks through GitHub CLI. Sign in with `gh auth login` using an account that can access the repository. The review shows the commit GitHub checked and flags when it differs from local `HEAD`. Local uncommitted edits are outside those checks.

```sh
stagehands review checkout-v2/api-dev
stagehands review checkout-v2/api-dev --ci
```

For a multi-repo role, **R** asks which repo to review. In the CLI, review, run, and handoff attachments use the primary repo by default. Use `--repo` to select a sibling. The board asks which repo to use when attaching a diff from a multi-repo role. The example below uses the `web-reviewer` role from the workflow and a [saved run command](#workspace-setup-and-archive) for `api`.

```sh
stagehands review checkout-v2/full-stack --repo api --ci
stagehands run checkout-v2/full-stack --repo api
stagehands link checkout-v2/full-stack checkout-v2/web-reviewer --wake manual
stagehands handoff checkout-v2/full-stack checkout-v2/web-reviewer \
  --message 'Review the API changes.' --repo api --diff
```

## Workspace setup and archive

Save setup, run, and teardown commands (and custom timeouts) for a registered repo, or commit shared defaults in `.stagehands.yaml` (or `.stagehands/config.yaml`) at the repository root. You can also add a `.worktreeinclude` file in the repository root to copy gitignored local files (like `.env.local`) into each newly created managed worktree without overwriting tracked files.

Lifecycle commands receive `STAGEHANDS_ROOT_PATH`, `STAGEHANDS_WORKTREE_PATH`, `STAGEHANDS_REPO_ALIAS`, `STAGEHANDS_TASK`, `STAGEHANDS_ROLE`, `STAGEHANDS_SELECTOR`, and `STAGEHANDS_BRANCH` in their environment. Setup runs once per new managed worktree before the agent starts (default timeout 300s). `run` executes the saved command in the role's checkout (default timeout 120s, overridable with `--timeout`). `teardown` runs before removing a managed worktree via `role remove` or `task delete`.

```sh
stagehands repo commands api --setup 'npm ci' --run 'npm test' --teardown 'rm -rf .cache' \
  --setup-timeout 600 --run-timeout 180
stagehands up checkout-v2/api-dev --branch feat/checkout-v2
stagehands run checkout-v2/api-dev --timeout 300
```

Run `stagehands repo commands api` to see the saved settings. Pass an empty string to `--setup`, `--run`, or `--teardown` to clear that command. Local commands saved with `repo commands` override repo-committed `.stagehands.yaml` defaults. Already provisioned worktrees keep their current setup.

Press **X** to archive a task from the board (keeping files, branches, and history), or **Z** to delete a role or task and prune its managed worktrees and branches.

```sh
stagehands task archive checkout-v2
stagehands task list --all
stagehands task restore checkout-v2
stagehands role remove checkout-v2/api-dev
stagehands task delete checkout-v2 --keep-branch
stagehands repo remove api
```

## Native sessions

stagehands saves the provider's conversation ID, checkout, and configuration directory with the role. Stop a role and reopen that same conversation with `resume`.

```sh
stagehands down checkout-v2/api-dev
stagehands resume checkout-v2/api-dev --detach
```

Use `up` to process waiting prompts and handoffs. Use `resume` to reopen the conversation by itself.

To continue directly in the provider CLI, run the following command, then run the command it prints in your terminal. The release step stops stagehands's management of that native session before you open it directly.

```sh
stagehands native checkout-v2/api-dev --release
```

After closing the native CLI, use `resume` to return to the managed session. If Claude Code's ID is still reserved, send its first turn to create native history. If the provider reports missing history for an existing role, run `inspect` and check the saved checkout, ID, and provider configuration before binding a different conversation.

## How it works

The CLI and tmux board talk to a local Python daemon. It runs the native Codex or Claude Code process for each started role. SQLite stores the role's checkout, exact native conversation ID, queued prompts, handoffs, and activity events. The provider keeps the conversation itself.

By default, the first start creates a Git worktree and branch for each assigned repo, starting from the registered checkout's current commit. Git shares object storage with the original clone. Each worktree keeps its own checked-out files and index, so two roles can change the same repository independently. Pressing **D** stops a role and retains its worktrees. [Git worktree documentation](https://git-scm.com/docs/git-worktree)

Workflows use the daemon's saved turns and explicit handoff routes. The native provider CLIs run the models and tools.

PyYAML parses workflow files. The same Python validation runs when the CLI reads a file and when the daemon accepts it.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| The board fails to open | Run `stagehands doctor` and make sure tmux is on your PATH. Open the board from an interactive terminal. |
| The workflow cannot find a repo | Compare the YAML alias with `stagehands repo list`. Register the actual local Git checkout with `repo add`. |
| The workflow conflicts with a saved role | Apply it under a new task name, or use the board or CLI to update the existing role. |
| A handoff stays pending | Check `stagehands inbox checkout-v2/web-reviewer` and `stagehands links checkout-v2`. Start the recipient with **U** for manual delivery. For automatic wake, check the link, activation, and task pause state. |
| The wrong provider account opens | Check where you signed in. Set `CODEX_HOME` or `CLAUDE_CONFIG_DIR` before starting the daemon if you use a separate provider configuration directory. |
