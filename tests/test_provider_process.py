"""Exercise the real subprocess adapter without credentials or provider usage."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from frontier.config import Blocked, DEFAULTS, Settings
from frontier.providers import Provider, REQUIRED_FLAGS, REVIEW, WORK
from frontier.tools import run_command


FAKE = r'''
import json
from pathlib import Path
import sys

provider, mode, *args = sys.argv[1:]
if "--version" in args:
    print("fake-provider 1.0")
    raise SystemExit(0)
if "--help" in args:
    flags = FLAGS[provider]
    if mode in ("hidden_turns", "unsupported_turns", "ambiguous_turns", "success_turns"):
        flags = flags.replace("--max-turns", "")
    print(flags)
    raise SystemExit(0)
if args == ["--print", "--max-turns"]:
    assert not sys.stdin.buffer.read()
    if mode == "hidden_turns":
        print("error: option '--max-turns <turns>' argument missing", file=sys.stderr)
    elif mode == "unsupported_turns":
        print("error: unknown option '--max-turns'", file=sys.stderr)
    elif mode == "ambiguous_turns":
        print("error: unexpected provider error", file=sys.stderr)
    elif mode == "success_turns":
        raise SystemExit(0)
    else:
        raise AssertionError("Unexpected probe")
    raise SystemExit(1)
def arg(name):
    return args[args.index(name) + 1]
prompt = sys.stdin.buffer.read().decode("utf-8")
assert prompt == "literal prompt: café & | %"
model = arg("--model")
if mode == "mismatch":
    model = "other-model"
if mode == "failure":
    print("provider failure", file=sys.stderr)
    raise SystemExit(3)
if provider == "codex":
    assert args[:3] == ["-a", "never", "exec"]
    assert "--ephemeral" in args and "--json" in args and args[-1] == "-"
    assert arg("-c") in ('model_reasoning_effort="max"', 'model_reasoning_effort="low"')
    schema = json.loads(Path(arg("--output-schema")).read_text(encoding="utf-8"))
else:
    assert "--restricted" in args and "--strict-mcp-config" in args
    assert "--disable-slash-commands" in args and "--no-session-persistence" in args
    assert arg("--disallowedTools") == "mcp__*"
    assert arg("--effort") in ("max", "low")
    assert arg("--max-turns") == "16"
    schema = json.loads(arg("--json-schema"))
review = "verdict" in schema["properties"]
if provider == "codex":
    assert arg("--sandbox") == ("read-only" if review else "workspace-write")
else:
    assert arg("--permission-mode") == ("plan" if review else "acceptEdits")
    assert arg("--tools") == ("Read,Glob,Grep" if review else "Read,Glob,Grep,Edit,Write")
data = {"verdict": "APPROVED", "findings": []} if review else {"summary": "Done", "blockers": []}
usage = {"input_tokens": 12, "output_tokens": 3}
if mode == "unknown":
    usage = {}
if mode == "malformed":
    print("not json")
    raise SystemExit(0)
if provider == "codex":
    Path(arg("--output-last-message")).write_text(json.dumps(data), encoding="utf-8")
    print(json.dumps({"type": "turn.completed", "model": model, "usage": usage}))
else:
    print(json.dumps({"subtype": "success", "is_error": False,
        "structured_output": data, "modelUsage": {model: {}}, "usage": usage}))
'''


class ProviderProcessTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="frontier cli ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.script = self.root / "fake cli.py"
        self.script.write_text("FLAGS = " + repr({k: " ".join(v) for k, v in REQUIRED_FLAGS.items()})
                               + "\n" + FAKE, encoding="utf-8")

    def provider(self, name, mode="normal"):
        return Provider(Settings(name, DEFAULTS[name], ((sys.executable, "-V"),),
                         provider_command=(sys.executable, str(self.script), name, mode)))

    def invoke(self, provider, readonly=True):
        return provider.invoke("frontier" if readonly else "worker",
                               "literal prompt: café & | %", REVIEW if readonly else WORK,
                               self.root, self.root, "call", readonly)

    def test_both_adapters_execute_with_real_argv_and_stdin(self):
        for name in ("codex", "claude"):
            with self.subTest(provider=name):
                provider = self.provider(name)
                self.assertEqual(provider.preflight(self.root)["version"], "fake-provider 1.0")
                self.assertEqual(self.invoke(provider).data["verdict"], "APPROVED")
                self.assertEqual(self.invoke(provider, False).usage["total"], 15)

    def test_hidden_claude_turn_limit_requires_exact_parser_evidence(self):
        provider = self.provider("claude", "hidden_turns")
        self.assertEqual(provider.preflight(self.root)["required_flags"], "present")
        self.assertEqual(self.invoke(provider).data["verdict"], "APPROVED")
        for mode in ("unsupported_turns", "ambiguous_turns", "success_turns"):
            with self.subTest(mode=mode), self.assertRaisesRegex(Blocked, "--max-turns"):
                self.provider("claude", mode).preflight(self.root)

    def test_invalid_provider_responses_fail_closed(self):
        for name in ("codex", "claude"):
            for mode in ("failure", "mismatch", "malformed"):
                with self.subTest(provider=name, mode=mode):
                    with self.assertRaises(Blocked):
                        self.invoke(self.provider(name, mode))
            self.assertIsNone(self.invoke(self.provider(name, "unknown")).usage)

    def test_timeout_retains_logs(self):
        with self.assertRaisesRegex(Blocked, "timed out"):
            run_command([sys.executable, "-c", "import time; time.sleep(20)"],
                        self.root, self.root, "slow", 1)
        self.assertTrue((self.root / "slow.out").is_file())

    def test_shell_shims_rejected(self):
        settings = Settings("codex", DEFAULTS["codex"], (("test",),),
                            provider_command=(str(self.root / "cli.cmd"),))
        with self.assertRaisesRegex(Blocked, "shell shims"):
            Provider(settings)

    def test_native_skill_installation(self):
        subprocess.run(["git", "init", str(self.root)], check=True, capture_output=True)
        for name, directory in (("codex", ".agents"), ("claude", ".claude")):
            argv = [sys.executable, "-m", "frontier", "install-skill",
                    "--provider", name, "--project", str(self.root)]
            first = subprocess.run(argv, capture_output=True, text=True)
            self.assertEqual(first.returncode, 0, first.stderr)
            path = self.root / directory / "skills" / "frontier-orchestrator" / "SKILL.md"
            original = path.read_bytes()
            self.assertIn(b"disable-model-invocation: true", original)
            second = subprocess.run(argv, capture_output=True)
            self.assertNotEqual(second.returncode, 0)
            self.assertEqual(path.read_bytes(), original)
