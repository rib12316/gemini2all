"""Unified unittest suite for gemini2all (ssh-tunnel + zcode-orchestrator + secret scan).

Run from the repository root:
    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import argparse

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "ssh-tunnel"))
sys.path.insert(0, str(REPO_ROOT / "zcode-orchestrator"))

tunnel = importlib.import_module("tunnel")
zcode_runner = importlib.import_module("zcode_runner")
deploy = importlib.import_module("deploy")

# Assembled at runtime so the banned fragments themselves never appear verbatim in this file.
BANNED_FRAGMENTS = ["".join(parts) for parts in (
    ("7f36", "59dae4"),
    ("0369", "cda34d"),
    ("pusn", "LypO"),
    ("U3Wv", "A6Ar"),
    ("jt_A", "59F"),
    ("DDJg", "GIg"),
)]


def run_silently(func, *args, **kwargs):
    """Call a command handler with its stdout/stderr captured."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = func(*args, **kwargs)
    return rc, out.getvalue(), err.getvalue()


class TunnelParseTests(unittest.TestCase):
    def test_jump_token_with_colon_and_custom_port(self):
        spec = tunnel.parse_ssh_command(
            "ssh -J dev:TOKEN123@jump.example.com:12345 -p 36000 dev@host.example.com"
        )
        self.assertEqual(spec.jump, "dev:TOKEN123@jump.example.com:12345")
        self.assertEqual((spec.user, spec.host, spec.port), ("dev", "host.example.com", 36000))

    def test_markdown_escapes_are_unescaped(self):
        spec = tunnel.parse_ssh_command(
            r"ssh -J dev:TOKEN\@jump.example.com:12345 dev\@my\_host.example.com"
        )
        self.assertEqual(spec.jump, "dev:TOKEN@jump.example.com:12345")
        self.assertEqual((spec.user, spec.host, spec.port), ("dev", "my_host.example.com", 22))

    def test_destination_port_wins_when_no_p(self):
        spec = tunnel.parse_ssh_command("ssh -J u@jump.example.com dev@host.example.com:36000")
        self.assertEqual(spec.port, 36000)

    def test_identity_is_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            key = Path(tmp) / "id_test"
            key.write_text("key", encoding="utf-8")
            spec = tunnel.parse_ssh_command(f"ssh -i {key} -J u@jump.example.com dev@host.example.com")
            self.assertEqual(spec.identity, str(key.resolve()))

    def test_rejects_non_ssh_and_extra_commands(self):
        with self.assertRaises(ValueError):
            tunnel.parse_ssh_command("scp file dev@host.example.com:/tmp/")
        with self.assertRaises(ValueError):
            tunnel.parse_ssh_command("ssh dev@host.example.com ls -la")
        with self.assertRaises(ValueError):
            tunnel.parse_ssh_command("ssh -J u@jump.example.com")


class TunnelArgvTests(unittest.TestCase):
    def test_custom_ports(self):
        spec = tunnel.SshSpec(user="dev", host="host.example.com", port=36000,
                              jump="dev:TOKEN@jump.example.com:12345")
        with mock.patch.object(tunnel.Path, "home", return_value=Path("Z:/nonexistent-home")):
            argv = tunnel.build_tunnel_argv(spec, local_port=22001, proxy_port=7890, remote_proxy_port=17890)
        self.assertEqual(argv[0], "ssh")
        self.assertIn("-N", argv)
        self.assertIn("127.0.0.1:22001:127.0.0.1:36000", argv)
        self.assertIn("127.0.0.1:17890:127.0.0.1:7890", argv)
        self.assertIn("ExitOnForwardFailure=yes", argv)
        self.assertEqual(argv[-3:], ["-p", "36000", "dev@host.example.com"])
        jump_idx = argv.index("-J")
        self.assertEqual(argv[jump_idx + 1], spec.jump)

    def test_identity_added_when_present(self):
        spec = tunnel.SshSpec(user="dev", host="h.example.com", port=22, identity=str(Path("k").resolve()))
        argv = tunnel.build_tunnel_argv(spec)
        self.assertEqual(argv[argv.index("-i") + 1], spec.identity)
        self.assertIn("IdentitiesOnly=yes", argv)


class RunnerSecretTests(unittest.TestCase):
    def test_redact_secrets(self):
        providers = [
            {"id": "p1", "apiKey": "sk-PRIMARYKEY1234567890abcd"},
            {"id": "p2", "apiKey": "short"},
        ]
        text = "using sk-PRIMARYKEY1234567890abcd and short"
        out = zcode_runner.redact_secrets(text, providers)
        self.assertNotIn("sk-PRIMARYKEY1234567890abcd", out)
        self.assertIn("sk-PRI...abcd", out)
        self.assertIn("***", out)
        self.assertEqual(zcode_runner.redact_secrets("nothing", providers), "nothing")
        self.assertEqual(zcode_runner.redact_secrets("x", [{"id": "p"}]), "x")


class RunnerFailoverTests(unittest.TestCase):
    KW = ["429", "rate limit"]

    def test_timeout_does_not_failover(self):
        self.assertFalse(zcode_runner.should_failover(124, "", "Execution timed out after 600s", self.KW))

    def test_429_triggers_failover(self):
        self.assertTrue(zcode_runner.should_failover(1, "", "HTTP 429 rate limit exceeded", self.KW))

    def test_success_never_fails_over(self):
        self.assertFalse(zcode_runner.should_failover(0, "", "429 in leftover log", self.KW))

    def test_nonzero_without_response_fails_over(self):
        self.assertTrue(zcode_runner.should_failover(1, "crash", "boom", self.KW))
        self.assertTrue(zcode_runner.should_failover(1, "", "", self.KW))

    def test_nonzero_with_valid_response_does_not_fail_over(self):
        stdout = json.dumps({"response": "done"})
        self.assertFalse(zcode_runner.should_failover(1, stdout, "", self.KW))


class RunnerProviderConfigTests(unittest.TestCase):
    def test_build_personal_provider_config(self):
        providers = [
            {"id": "bigmodel-api-primary", "name": "Primary", "templateId": "bigmodel-api", "apiKey": "KEY_A"},
            {"id": "bigmodel-api-backup", "apiKey": "KEY_B"},
        ]
        cfg = zcode_runner.build_personal_provider_config(providers, "bigmodel-api-primary", "GLM-5.4", "high")
        self.assertEqual(cfg["schemaVersion"], 1)
        inner = cfg["config"]
        self.assertEqual(inner["providerOrder"], ["bigmodel-api-primary", "bigmodel-api-backup"])
        rules = inner["providerConfigRules"]["providerRules"]
        self.assertEqual([r["providerId"] for r in rules], ["bigmodel-api-primary", "bigmodel-api-backup"])
        self.assertEqual(rules[0]["providerName"], "Primary")
        self.assertEqual(rules[0]["config"]["access"]["apiKey"], "KEY_A")
        self.assertEqual(rules[0]["config"]["access"]["type"], "zhipu-coding-plan-api-key")
        self.assertEqual(rules[1]["templateId"], "bigmodel-api")
        self.assertEqual(rules[1]["providerName"], "bigmodel-api-backup")
        self.assertEqual(inner["defaultModelSelection"],
                         {"providerId": "bigmodel-api-primary", "modelId": "GLM-5.4",
                          "options": {"reasoningLevel": "high"}})

    def test_no_reasoning_level_omits_options(self):
        cfg = zcode_runner.build_personal_provider_config(
            [{"id": "only", "apiKey": "K"}], "only", "GLM-5.4", None)
        self.assertNotIn("options", cfg["config"]["defaultModelSelection"])


class RunnerToggleTests(unittest.TestCase):
    def _toggle(self, state, cwd):
        args = argparse.Namespace(state=state, cwd=cwd)
        return run_silently(zcode_runner.cmd_toggle, args)

    def test_on_status_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / ".glm-mode"
            rc, out, _ = self._toggle("status", tmp)
            self.assertEqual(rc, 0)
            self.assertIn("OFF", out)
            self.assertFalse(marker.exists())

            rc, out, _ = self._toggle("on", tmp)
            self.assertEqual(rc, 0)
            self.assertIn("[ON]", out)
            self.assertTrue(json.loads(marker.read_text(encoding="utf-8"))["enabled"])

            rc, out, _ = self._toggle("status", tmp)
            self.assertIn("ON", out)

            rc, out, _ = self._toggle("off", tmp)
            self.assertEqual(rc, 0)
            self.assertIn("[OFF]", out)
            self.assertFalse(marker.exists())

    def test_off_when_absent_is_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, _, _ = self._toggle("off", tmp)
            self.assertEqual(rc, 0)


class DeployConfigTests(unittest.TestCase):
    def test_missing_config_gives_hint_and_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = deploy.check_deploy_config(Path(tmp))
        self.assertNotEqual(rc, 0)
        self.assertIn("config.example.json", err.getvalue())
        self.assertIn("config.json", err.getvalue())

    def test_invalid_json_is_handled(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "config.json").write_text("{not json", encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = deploy.check_deploy_config(Path(tmp))
        self.assertNotEqual(rc, 0)
        self.assertIn("config.example.json", err.getvalue())

    def test_placeholder_key_warns_but_ships(self):
        cfg = json.loads((REPO_ROOT / "zcode-orchestrator" / "config.example.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = deploy.check_deploy_config(Path(tmp))
        self.assertEqual(rc, 0)
        self.assertIn("占位符", err.getvalue())

    def test_main_without_config_does_not_raise(self):
        self.assertFalse((REPO_ROOT / "zcode-orchestrator" / "config.json").exists(),
                         "仓库中不应存在 config.json")
        err = io.StringIO()
        with mock.patch.object(sys, "argv", ["deploy.py", "local"]), \
                mock.patch.object(deploy, "PROJECT_ROOT", REPO_ROOT / "zcode-orchestrator"), \
                contextlib.redirect_stderr(err):
            rc = deploy.main()
        self.assertEqual(rc, deploy.EXIT_CONFIG_NOT_READY)
        self.assertIn("config.example.json", err.getvalue())
        # Nothing may be deployed before the config check rejects the run.
        with mock.patch.object(deploy, "deploy_local") as local, \
                mock.patch.object(sys, "argv", ["deploy.py", "local"]), \
                mock.patch.object(deploy, "PROJECT_ROOT", REPO_ROOT / "zcode-orchestrator"), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(deploy.main(), rc)
        local.assert_not_called()


class RepoSecurityTests(unittest.TestCase):
    SKIPPED_DIRS = {".git", "__pycache__"}

    def _repo_files(self):
        for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
            dirnames[:] = sorted(d for d in dirnames if d not in self.SKIPPED_DIRS)
            for name in sorted(filenames):
                yield Path(dirpath) / name

    def test_config_json_absent_from_repo(self):
        offenders = [str(p.relative_to(REPO_ROOT)) for p in self._repo_files() if p.name == "config.json"]
        self.assertEqual(offenders, [], f"仓库中存在 config.json: {offenders}")

    def test_no_secret_fragments_anywhere(self):
        offenders = []
        for path in self._repo_files():
            blob = path.read_bytes()
            for frag in BANNED_FRAGMENTS:
                if frag.encode() in blob or frag.lower().encode() in blob.lower():
                    offenders.append((str(path.relative_to(REPO_ROOT)), frag[:2] + "***"))
        self.assertEqual(offenders, [], f"检测到疑似真实密钥片段: {offenders}")

    def test_gitignore_protects_secrets(self):
        text = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        for pattern in ("config.json", "**/config.json", ".env", ".glm-mode"):
            self.assertIn(pattern, text.splitlines())


class RunnerLiveProgressTests(unittest.TestCase):
    def test_format_rollout_turn_and_tool_summary(self):
        entry = {
            "durationMs": 6200,
            "response": {
                "toolCalls": [
                    {"toolName": "Read", "input": {"file_path": "/workspace/app/main.py"}},
                    {"toolName": "Bash", "input": {"command": "python -m unittest discover -s tests -v"}},
                ],
                "usage": {"inputTokens": 27800, "cacheReadTokens": 12000, "outputTokens": 322},
                "text": "正在检查现有测试并准备修复问题。",
            },
        }
        line, usage = zcode_runner.format_rollout_turn(entry, turn_idx=2, elapsed_sec=65, label="GLM-5.4")
        self.assertIn("[GLM-5.4 | 01:05] Turn #2 (6.2s)", line)
        self.assertIn("Read(main.py)", line)
        self.assertIn("Bash(python -m unittest", line)
        self.assertIn("in=27.8k(cache=12.0k) out=322", line)
        self.assertIn("正在检查现有测试", line)
        self.assertEqual(usage, {"input": 27800, "output": 322, "cache_read": 12000})

    def test_live_progress_watcher_tails_new_rollout_file(self):
        buf = io.StringIO()
        with tempfile.TemporaryDirectory() as td:
            rollout_dir = Path(td)
            prog_file = Path(td) / "progress.log"
            # Existing old session should be ignored
            (rollout_dir / "model-io-sess_old.jsonl").write_text('{"durationMs":1000}\n', encoding="utf-8")

            watcher = zcode_runner.LiveProgressWatcher(
                model_label="GLM-5.4",
                provider_id="bigmodel-api-primary",
                rollout_dir=rollout_dir,
                progress_file=str(prog_file),
                poll_interval=0.05,
                stream=buf,
            )
            watcher._snapshot()
            watcher._emit("[GLM-5.4 | 00:00] 已派发任务 -> bigmodel-api-primary")

            new_file = rollout_dir / "model-io-sess_new123.jsonl"
            new_file.write_text(
                json.dumps(
                    {
                        "durationMs": 3100,
                        "response": {
                            "toolCalls": [{"toolName": "Edit", "input": {"file_path": "demo.py"}}],
                            "usage": {"inputTokens": 1500, "cacheReadTokens": 500, "outputTokens": 120},
                            "text": "已修改 demo.py",
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            watcher.poll_once()

            out = buf.getvalue()
            self.assertIn("sess_new123", out)
            self.assertIn("Turn #1 (3.1s)", out)
            self.assertIn("Edit(demo.py)", out)
            self.assertEqual(watcher.turns, 1)
            self.assertEqual(watcher.total_in, 1500)
            self.assertEqual(watcher.total_out, 120)
            self.assertIn("Edit(demo.py)", prog_file.read_text(encoding="utf-8"))

    def test_watch_subcommand_json(self):
        with tempfile.TemporaryDirectory() as td:
            zcode_home = Path(td)
            rollout_dir = zcode_home / "cli" / "rollout"
            rollout_dir.mkdir(parents=True)
            (rollout_dir / "model-io-sess_demo.jsonl").write_text(
                json.dumps(
                    {
                        "model": {"providerId": "bigmodel-api-primary", "modelId": "GLM-5.4"},
                        "durationMs": 2500,
                        "response": {
                            "toolCalls": [{"toolName": "Write", "input": {"file_path": "hello.py"}}],
                            "usage": {"inputTokens": 2000, "cacheReadTokens": 800, "outputTokens": 200},
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            ns = zcode_runner.build_parser().parse_args(["watch", "--session", "sess_demo", "--json"])
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"ZCODE_HOME": str(zcode_home)}), contextlib.redirect_stdout(buf):
                rc = zcode_runner.cmd_watch(ns)
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["sessionId"], "sess_demo")
            self.assertEqual(data["turns"], 1)
            self.assertEqual(data["total_usage"]["totalTokens"], 2200)


if __name__ == "__main__":
    unittest.main()
