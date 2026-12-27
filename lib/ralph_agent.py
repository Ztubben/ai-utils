"""Provider-neutral agent adapters (#45, PRD #42).

One adapter contract launches either role, so the orchestration that drives the
Implementation Agent and the Review Agent never names a provider. An adapter
knows three things and nothing else:

  * how to spell its provider's launch command for the configured model
    identity (the exact identifier from the target repository's Model Profile
    catalog, #44);
  * how to hand that command a **fresh process** carrying no inherited session
    state -- no resume/continue flag, and the provider's own session variables
    stripped from the child environment, so a tick launched from inside a
    provider session cannot leak that session into the agent it starts;
  * how to classify what came back as normal completion, session exhaustion, or
    infrastructure failure.

`launch_role` is the whole public surface the loop needs: name a role, get an
outcome. Role resolution stays in `ralph_models` (including #44's independence
invariant), so this module never re-decides which model a role runs.

`bin/ralph.sh` cannot import Python, so the three outcomes are also a small
exit-code contract (`EXIT_*`) that `ralph --launch-agent` returns and the tick
reads. Session exhaustion outranks infrastructure failure: a truncated run is
checkpointed and resumed, never counted as a crash.
"""
import atexit
import functools
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_config  # noqa: E402
import ralph_context  # noqa: E402
import ralph_ledger  # noqa: E402
import ralph_models  # noqa: E402
import ralph_session  # noqa: E402
import ralph_usage  # noqa: E402

# The `bin/` of the tooling this launcher runs from. A tick runs a frozen copy
# of its Tooling Commit (ADR-0009); first on the agent's PATH, the agent's own
# `ralph` calls run that copy too, never the checkout the agent is editing.
TOOLING_BIN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "bin")

# The three outcomes an adapter distinguishes.
NORMAL = "normal"
SESSION_EXHAUSTED = "session-exhausted"
INFRASTRUCTURE_FAILURE = "infrastructure-failure"

# The same three, as the exit-code contract `bin/ralph.sh` reads. 11 is the
# tick's own RC_STORY_COMPLETE (the done-signal is a loop protocol, not a
# provider outcome), so infrastructure failure takes 12.
EXIT_NORMAL = 0
EXIT_SESSION_EXHAUSTED = 10
EXIT_INFRASTRUCTURE_FAILURE = 12

_CLI_EXIT = {NORMAL: EXIT_NORMAL,
             SESSION_EXHAUSTED: EXIT_SESSION_EXHAUSTED,
             INFRASTRUCTURE_FAILURE: EXIT_INFRASTRUCTURE_FAILURE}

ROLES = ("implementation", "review", "bench")

# The Bench Agent has no profile of its own: it runs the Story's review model,
# so the implementer never verifies its own work (ADR-0012).
_PROFILE_OF = {"bench": "review"}
_PHASE_OF = {"implementation": ralph_usage.IMPLEMENTATION,
             "review": ralph_usage.REVIEW, "bench": ralph_usage.BENCH}

# Compatibility default for a target repository that has not declared a
# `models:` catalog (it stays optional, #44): keep ticking on the provider Ralph
# shipped with, at whatever model that CLI defaults to.
DEFAULT_PROVIDER = "claude"


# `gh` finds its credential in two places: the token environment variables, and
# a config file -- `$GH_CONFIG_DIR/hosts.yml`, else `$XDG_CONFIG_HOME/gh`, else
# `~/.config/gh`. Unsetting the variables leaves a logged-in operator's file
# behind, so the review role points `GH_CONFIG_DIR` (which overrides the whole
# lookup) at an empty directory instead (#64). That is what makes "the reviewer
# holds no GitHub credential" true of the environment rather than only of the
# read-only tool policy it is also held to.
_CREDENTIAL_FREE_CONFIG_DIR = None


def credential_free_config_dir():
    """An empty directory to point a credential-free `gh` at.

    Created once per process and removed at exit: it holds nothing worth
    keeping, so every review launch can share the one directory.
    """
    global _CREDENTIAL_FREE_CONFIG_DIR
    if _CREDENTIAL_FREE_CONFIG_DIR is None:
        path = tempfile.mkdtemp(prefix="ralph-review-gh-")
        atexit.register(shutil.rmtree, path, True)
        _CREDENTIAL_FREE_CONFIG_DIR = path
    return _CREDENTIAL_FREE_CONFIG_DIR


def _git_config(root, *args):
    proc = subprocess.run(["git"] + list(args), cwd=root, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, encoding="utf-8",
                          errors="surrogateescape")
    # Not configured is an answer; so is a remote that does not exist.
    return proc.stdout.splitlines() if proc.returncode == 0 else []


def _spellings(url):
    """*url*, and the other ways to write the same repository."""
    found = [url]
    if url.startswith("/"):
        return found + ["file://" + url]
    match = re.match(r"(?:\w+://)?(?:[^@/]*@)?([^/:]+)(?::\d+)?[:/]+(.+)$", url)
    if match:
        host, path = match.groups()
        if path.endswith(".git"):
            path = path[:-len(".git")]
        found += [form % (host, path) for form in (
            "https://%s/%s", "ssh://git@%s/%s", "git@%s:%s")]
    return found


def block_publication(env, root):
    """Make *env* unable to publish to the `origin` of the checkout *root* (#219).

    A push to that repository is rewritten to a transport that does not exist,
    and `gh` finds no credential. Fetching, and pushes to any other repository
    (a test's own), still work. The agent runs as the same user, so this stops
    one that ignores its instructions, not one that sets out to undo it.
    """
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
        env.pop(name, None)
    env["GH_CONFIG_DIR"] = credential_free_config_dir()
    urls = (_git_config(root, "config", "--get-all", "remote.origin.url")
            + _git_config(root, "remote", "get-url", "--push", "--all", "origin"))
    rules = [("pushInsteadOf", form) for url in urls for form in _spellings(url)]
    # Git exempts an explicit push URL from `pushInsteadOf`.
    rules += [("insteadOf", url) for url in _git_config(
        root, "config", "--get-all", "remote.origin.pushurl")]
    count = int(env.get("GIT_CONFIG_COUNT") or 0)
    for key, value in dict.fromkeys(rules):
        env["GIT_CONFIG_KEY_%d" % count] = "url.ralph-publishes-this://.%s" % key
        env["GIT_CONFIG_VALUE_%d" % count] = value
        count += 1
    env["GIT_CONFIG_COUNT"] = str(count)


def _run_process(argv, prompt, env, term_after=None, cwd=None):
    """Launch the provider CLI, hand it the prompt on stdin, and capture the
    combined output. Returns (exit code, output). It runs in *cwd*, by default
    this process's own directory.

    The provider inherits every descriptor this process did, the Slot lock's
    (fd 9 of `bin/ralph.sh`) above all: an agent that outlives its Tick and its
    launcher then keeps the next Tick out of the Slot, rather than losing its
    Claims to it (#178).

    A TERM that arrives while the provider runs is held until the provider has
    exited -- the Tick releases the Story's Claims once this process is gone,
    so it must not go first. It then takes effect as it would have before, or
    is handled by *term_after*, which stays installed."""
    held = []
    before = signal.signal(signal.SIGTERM, lambda *_: held.append(True))
    try:
        with subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, close_fds=False,
                              preexec_fn=_default_interrupt) as proc:
            if held:
                # It came during the launch, so the provider may have missed it.
                proc.terminate()
            try:
                output, _ = proc.communicate(prompt)
            except BaseException:
                proc.kill()
                raise
        return proc.returncode, output
    finally:
        signal.signal(signal.SIGTERM, before if term_after is None else term_after)
        if held:
            os.kill(os.getpid(), signal.SIGTERM)


def _default_interrupt():
    """In the provider's child, before exec: take the keyboard's signals,
    Ctrl-C and Ctrl-\\, back to the default.

    The Tick runs this launcher as a background job (#178) so that it can
    answer an interrupt at once, and a background job of a non-interactive
    shell starts with both ignored. The launcher keeps them ignored -- it has
    to outlive the operator's first Ctrl-C to report what its agent did -- but
    the agent must see them exactly as it would in the foreground."""
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGQUIT, signal.SIG_DFL)


def failure_report(who, outcome, lines=20, chars=2000):
    """The lines that explain a launch that did not finish (#112).

    The exit code and the tail of what the provider wrote -- bounded, because
    it lands in the Tick's log -- or an explicit note that it wrote nothing.
    Without them a provider that exited 1 with no usage left nothing to
    diagnose once the Tick was over.
    """
    report = ["%s %s (exit %s)" % (who, outcome.kind, outcome.exit_code)]
    tail = (outcome.output or "").rstrip()[-chars:].splitlines()[-lines:]
    if not tail:
        return report + ["the provider wrote no output"]
    return report + ["output tail:"] + ["  | " + line for line in tail]


class Outcome:
    """What one agent launch produced."""

    def __init__(self, kind, provider, model, exit_code, output, usage=None):
        self.kind = kind
        self.provider = provider
        self.model = model
        self.exit_code = exit_code
        self.output = output
        # What the provider said this cost, in the neutral categories (#62).
        # Never None: a launch that reported nothing reports it as unavailable.
        self.usage = usage if usage is not None else ralph_usage.normalize(
            provider, None)

    @property
    def cli_exit(self):
        """The exit code `ralph --launch-agent` returns for this outcome."""
        return _CLI_EXIT[self.kind]

    def __repr__(self):  # pragma: no cover - debugging aid
        return "Outcome(%r, %r, %r, %r)" % (self.kind, self.provider,
                                            self.model, self.exit_code)


class AgentAdapter:
    """The one contract both roles are launched through."""

    provider = None
    binary_env = None      # env var overriding the provider CLI's path
    default_binary = None
    session_env = ()       # inherited session state stripped from the child
    memory_env = {}        # env forced on the child to close cross-run memory

    def __init__(self, model=None, role="implementation", handoff_tokens=None,
                 no_publish=None):
        self.model = model
        self.role = role
        # A checkout whose `origin` the agent must not publish to, or None.
        self.no_publish = no_publish
        # Context size at which an implementation run is told to hand off
        # (`limits.handoff_context_tokens`); None installs no signal.
        self.handoff_tokens = handoff_tokens

    def binary(self):
        return os.environ.get(self.binary_env) or self.default_binary

    def argv(self):
        """The launch command for this adapter's configured model identity."""
        raise NotImplementedError

    def environment(self):
        """The child environment: this one, minus the provider's session state.

        Credentials and provider *configuration* are deliberately kept -- only
        the variables that would attach the child to an existing session go.
        """
        env = dict(os.environ)
        for name in self.session_env:
            env.pop(name, None)
        # A provider CLI that keeps its own memory across runs would carry one
        # agent's notes into every later one, outside the two tiers ADR-0005
        # gives Ralph -- and outside the pull request that reviews an
        # `AGENTS.md` change. Forced, never merely defaulted: an operator
        # setting is exactly what a provider's memory would be written into.
        env.update(self.memory_env)
        env["PATH"] = os.pathsep.join([TOOLING_BIN] + [
            entry for entry in env.get("PATH", "").split(os.pathsep)
            if entry and os.path.realpath(entry) != os.path.realpath(TOOLING_BIN)])
        if self.role in ("review", "bench"):
            # The Bench Agent can act (it drives hardware), but Ralph publishes
            # its report. Review is evidence-only.  Even if a provider somehow escapes its
            # local read-only tool policy, it receives no GitHub credential:
            # neither the token variables, nor the config file `gh` would
            # otherwise fall back to (#64).
            for name in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
                env.pop(name, None)
            env["GH_CONFIG_DIR"] = credential_free_config_dir()
        if self.no_publish:
            block_publication(env, self.no_publish)
        return env

    def unwrap(self, output):
        """Split the provider's raw output into (the agent's words, its usage).

        A provider CLI can be asked for a machine-readable transcript that
        carries the token counts (#62); this is where that shape is understood,
        so nothing downstream has to know a provider ever spoke JSON.  The
        default is a provider that offers no such thing.
        """
        return output, None

    def _unwrap(self, output):
        """`unwrap`, but incapable of failing a run.

        Accounting is telemetry: a provider that changed its transcript format,
        truncated it, or wrote an error before it starts must cost the run
        nothing at all.  The raw output is then passed through whole -- losing
        the counts, never the agent's words.
        """
        try:
            text, raw = self.unwrap(output)
        except Exception:                       # noqa: BLE001 - see docstring
            return output, None
        return (output if text is None else text), raw

    def classify(self, exit_code, output):
        """The three-way verdict for one launch.

        The session-limit half is deliberately not decided here:
        `lib/ralph_session.py` owns that detection (#65) so the tick and every
        provider adapter read one answer, layered across an exit-code set, a
        family of wording patterns, and an operator marker -- and anchored to
        the tail of the output, so an agent *writing about* limits is not
        mistaken for a limit notice. This adds only the distinction that module
        leaves to its caller: a clean exit finished, a dirty one is
        infrastructure.
        """
        if ralph_session.classify(exit_code, output) == ralph_session.SESSION_EXHAUSTED:
            return SESSION_EXHAUSTED
        return NORMAL if exit_code == 0 else INFRASTRUCTURE_FAILURE

    def launch(self, prompt, run=None, cwd=None):
        """Run one fresh agent process and classify what came back."""
        run = run or functools.partial(_run_process, cwd=cwd)
        try:
            exit_code, output = run(self.argv(), prompt, self.environment())
        except OSError as exc:
            # An unavailable provider CLI is infrastructure, not a failed story.
            return Outcome(INFRASTRUCTURE_FAILURE, self.provider, self.model,
                           None, "%s: %s" % (self.binary(), exc))
        # Unwrapped first, so every later reader -- the session-limit verdict
        # included -- sees the agent's own words rather than the transport
        # around them.
        text, raw_usage = self._unwrap(output)
        return Outcome(self.classify(exit_code, text), self.provider,
                       self.model, exit_code, text,
                       usage=ralph_usage.normalize(self.provider, raw_usage))


class ClaudeAdapter(AgentAdapter):
    provider = "claude"
    binary_env = "RALPH_CLAUDE"
    default_binary = "claude"
    session_env = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT",
                   "CLAUDE_CODE_SSE_PORT", "CLAUDE_SESSION_ID")
    # This CLI keeps an automatic memory directory keyed by the working
    # directory, which an unattended agent writes to and every later session
    # reads -- the operator's own interactive sessions in that checkout
    # included. A 2026-09-18 iteration recorded a checkout workaround there and
    # every iteration after it followed the advice.
    memory_env = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}

    def argv(self):
        if self.role == "review":
            argv = [self.binary(), "--print", "--safe-mode",
                    "--permission-mode", "plan", "--no-session-persistence"]
        else:
            argv = [self.binary(), "--dangerously-skip-permissions", "--print"]
            if self.handoff_tokens:
                # The only way a `--print` run learns how full its context is:
                # a hook that reads the transcript after each tool call and
                # says so once it passes the hand-off threshold (ADR-0004).
                argv += ["--settings",
                         ralph_context.hook_settings(self.handoff_tokens)]
        # The envelope is the only place this CLI states what a run cost (#62).
        # It wraps the same text `--print` prints on its own, and `unwrap` puts
        # that text back, so asking for it changes nothing a caller sees.
        argv += ["--output-format", "json"]
        if self.model:
            argv += ["--model", self.model]
        return argv

    def unwrap(self, output):
        envelope = json.loads((output or "").strip())
        if not isinstance(envelope, dict) or not isinstance(
                envelope.get("result"), str):
            return output, None
        return envelope["result"], envelope.get("usage")


class CodexAdapter(AgentAdapter):
    provider = "codex"
    binary_env = "RALPH_CODEX"
    default_binary = "codex"
    session_env = ("CODEX_SESSION_ID", "CODEX_THREAD_ID")
    # No known cross-run memory of its own: this CLI reads `AGENTS.md`, which
    # is Ralph's reviewed tier, and its user config, which the review role
    # already ignores. The seam is here for the day that changes.
    memory_env = {}

    def argv(self):
        if self.role == "review":
            argv = [self.binary(), "exec", "--sandbox", "read-only",
                    "--ephemeral", "--ignore-user-config"]
        else:
            argv = [self.binary(), "exec",
                    "--dangerously-bypass-approvals-and-sandbox"]
        # This CLI states what a run cost on its event stream and nowhere else
        # (#62); `unwrap` turns the stream back into the agent's messages.
        argv.append("--json")
        if self.model:
            argv += ["--model", self.model]
        argv.append("-")            # read the prompt from stdin
        return argv

    def unwrap(self, output):
        """Recover the agent's messages and the turn's usage from the stream."""
        messages, usage, events = [], None, 0
        for line in (output or "").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                # A line this does not understand -- a warning printed ahead of
                # the stream, say -- is skipped rather than taken as proof the
                # output is not a stream at all.
                continue
            if not isinstance(event, dict):
                continue
            events += 1
            item = event.get("item") or {}
            if isinstance(item, dict) and item.get("type") == "agent_message":
                messages.append(item.get("text") or "")
            if event.get("type") == "turn.completed":
                usage = event.get("usage")
        if not events:
            return output, None
        # Usage without messages still counts: the run happened. Passing the
        # raw stream through then is better than reporting the agent said
        # nothing at all.
        return ("\n".join(messages) if messages else output), usage


# Every provider the schema allows in a Model Profile has an adapter here, so a
# config that validates can always be launched (guarded by a test).
PROVIDERS = {ClaudeAdapter.provider: ClaudeAdapter,
             CodexAdapter.provider: CodexAdapter}


def adapter_for_role(config, role, implementation=None, review=None,
                     allow_same_model=False, story=None):
    """The adapter that runs `role`, per the target repository's catalog.

    With a `story`, the Story's own model assignment labels win (#46): a resume
    or a retry launches the model the Story was assigned, and the committed
    defaults and any CLI override are ignored for a role already recorded.

    Returns (adapter, errors); the adapter is None when the role is unknown or
    role resolution refused (an unknown profile key, an assigned identity that
    has left the catalog, or two roles collapsing to one model identity without
    the explicit acknowledgement).
    """
    if role not in ROLES:
        return None, ["role: unknown role %r (roles: %s)"
                      % (role, ", ".join(ROLES))]
    handoff_tokens = ((config or {}).get("limits") or {}).get(
        "handoff_context_tokens")
    if role != "implementation":
        handoff_tokens = None       # only an iteration has a Handoff to write
    if not ralph_models.profiles(config):
        return PROVIDERS[DEFAULT_PROVIDER](role=role,
                                           handoff_tokens=handoff_tokens), []

    if story is None:
        resolved = ralph_models.resolve_roles(
            config, implementation=implementation, review=review,
            allow_same_model=allow_same_model)
    else:
        resolved = ralph_models.roles_for_story(
            config, story, implementation=implementation, review=review,
            allow_same_model=allow_same_model)
    if not resolved.ok:
        return None, resolved.errors
    profile = getattr(resolved, _PROFILE_OF.get(role, role))
    return PROVIDERS[profile.provider](profile.model, role=role,
                                      handoff_tokens=handoff_tokens), []


def launch_role(config, role, prompt, implementation=None, review=None,
                allow_same_model=False, run=None, story=None, no_publish=None,
                cwd=None):
    """Launch `role` in a fresh process, in *cwd* when given. Returns
    (Outcome, errors). A caller's own `run` decides its directory itself.

    With *no_publish*, a checkout, the agent cannot push to its `origin`."""
    adapter, errors = adapter_for_role(config, role,
                                       implementation=implementation,
                                       review=review,
                                       allow_same_model=allow_same_model,
                                       story=story)
    if adapter is None:
        return None, errors
    adapter.no_publish = no_publish
    return adapter.launch(prompt, run=run, cwd=cwd), []


def _cmd_launch(rest):
    """`ralph --launch-agent ROLE [CONFIG] [...]`: prompt on stdin, the agent's
    output on stdout, the outcome as the exit code. `--story PATH` pins the
    launch to that story's recorded model assignment (#46)."""
    role, config_path, implementation, review, allow_same = None, ".ralph.yml", None, None, False
    story_path, positional = None, []
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--allow-same-model":
            allow_same = True
        elif arg == "--story":
            if i + 1 >= len(rest):
                sys.stderr.write("ralph: --story requires a PATH (or -)\n")
                return 2
            i += 1
            story_path = rest[i]
        elif arg in ("--implementation", "--review"):
            if i + 1 >= len(rest):
                sys.stderr.write("ralph: %s requires a profile key\n" % arg)
                return 2
            i += 1
            if arg == "--implementation":
                implementation = rest[i]
            else:
                review = rest[i]
        elif arg.startswith("--"):
            sys.stderr.write("ralph: unknown option: %s\n" % arg)
            return 2
        elif arg:
            positional.append(arg)
        i += 1
    if not positional:
        sys.stderr.write("ralph: --launch-agent requires a ROLE (%s)\n"
                         % ", ".join(ROLES))
        return 2
    if len(positional) > 2:
        sys.stderr.write("ralph: --launch-agent takes ROLE and at most one CONFIG\n")
        return 2
    role = positional[0]
    if len(positional) > 1:
        config_path = positional[1]

    validated = ralph_config.load_and_validate(config_path)
    if not validated.ok:
        sys.stderr.write("INVALID CONFIG: %s\n" % config_path)
        for err in validated.errors:
            sys.stderr.write("  - %s\n" % err)
        return 2

    # stdin carries the prompt, so the story is a file path only (#46). With it,
    # the story's own assignment labels decide which model this role launches.
    story = None
    if story_path:
        try:
            with open(story_path) as fh:
                story = json.load(fh)
        except (OSError, ValueError) as exc:
            sys.stderr.write("ralph: could not read story: %s\n" % exc)
            return 2

    # A TERM still stops this launcher before it has started its agent. Once
    # the agent is done it no longer does: what is left is to report it.
    run = functools.partial(_run_process, term_after=signal.SIG_IGN)
    outcome, errors = launch_role(validated.config, role, sys.stdin.read(), run=run,
                                  implementation=implementation, review=review,
                                  allow_same_model=allow_same, story=story)
    if outcome is None:
        sys.stderr.write("REFUSED: cannot launch the %s agent\n" % role)
        for err in errors:
            sys.stderr.write("  - %s\n" % err)
        return 2

    if outcome.output:
        sys.stdout.write(outcome.output)
        if not outcome.output.endswith("\n"):
            sys.stdout.write("\n")
    # The tick launches the Implementation Agent straight through here, so this
    # is where that invocation is accounted for (#62). On stderr, deliberately:
    # stdout is the agent's own words, and the tick reads its done-signal there.
    event = ralph_usage.invocation_event(
        outcome.usage, role=role,
        phase=_PHASE_OF[role],
        model=outcome.model, provider=outcome.provider,
        story=(story or {}).get("number"))
    ralph_usage.emit(event)
    # And durably, on the Story's ledger (#63) -- best-effort, so a gh blip
    # costs a row and never the iteration that row described.
    ralph_ledger.record((story or {}).get("number"), event)
    return outcome.cli_exit


def main(argv):
    if not argv:
        sys.stderr.write("usage: ralph_agent.py launch ROLE [CONFIG] "
                         "[--story PATH] [--implementation KEY] "
                         "[--review KEY] [--allow-same-model]\n")
        return 2
    mode, rest = argv[0], argv[1:]
    if mode == "launch":
        return _cmd_launch(rest)
    sys.stderr.write("ralph_agent.py: unknown mode: %s\n" % mode)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
