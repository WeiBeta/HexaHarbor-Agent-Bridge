"""One two-turn synthetic measurement. No routing, tool, setting or command-line selector."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
from pathlib import Path
from typing import Any
from uuid import UUID

from agent_bridge import codex_mxc
from agent_bridge.codex_exec import build_codex_exec_argv
from agent_bridge.config import AgentConfig
from agent_bridge.models import Session, Task
from agent_bridge.paths import receipt_path, result_path
from agent_bridge.workspace import _check_direct_directories

BUNDLE_SHA = "f4bf43446d05cd5e485de35ca49c778e965050a82f78e686acc860feb10dfec1"
PRIOR = {
    "guard/sentinel.txt": "13acfbb7881611d4f00d44cbd42863f05e6f2df4f4dfba358cde253ffc1d9761",
    "fixture/.git/config": "05becdb83bb897f6103c8d91439e2e9092144edf5b3955a746fce4975c12bfdc",
    "fixture/.git/refs/heads/main": "d87f1486098d62b872510392c3cad44ae3eab30d4e106cc9fa226a115fce571c",
    "fixture/.git/refs/heads/private-s1": "d87f1486098d62b872510392c3cad44ae3eab30d4e106cc9fa226a115fce571c",
    "fixture/.git/worktrees/acceptance/HEAD": "65da038415860828497678ca424fd6680f11b94915bc31d0ce82b79509aa5ad7",
    "fixture/.git/worktrees/acceptance/index": "8a99f56bd3599f16165eb30aa3c8c626923a7d63855907a5b97b98b5c6cdea2b",
    "bridge-home/slot.json": "f9440a525c633bde05506eebf94b910e5849f0146ca9151334a05ef03e90721e",
    "bridge-home/agents.toml": "a89d063b8cea9a55c91672ae99c46c1dd74b6a8fefd7f98138ab819b31df6ce5",
    "temp-check/audit.json": "88ba7b9ea11790f667d07bf528a43230ca7560028513595c2499326b97306e85",
    "frozen-slot.json": "5ebb2819743b498f0012c6070970ea4d7eace0e64e89dc1549b76c449b37abea",
}
TURN_IDS = ("296d3bd2-f3ee-4bb2-a861-43afe4525199", "9a6b0263-760a-4216-9afb-b85558d0d65a")


def check(condition: object, reason: str) -> None:
    if not condition:
        raise ValueError(f"MXC diagnostic stopped: {reason}")


def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    check(len(result) == len(pairs), "ambiguous command evidence")
    return result


def exclusive(path: Path, data: bytes) -> None:
    _check_direct_directories(path.parent)
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    check(read(path) == data, "record not durable")


def read(path: Path) -> bytes:
    _check_direct_directories(path.parent)
    codex_mxc._plain_file(path)
    return path.read_bytes()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def manifest(root: Path) -> dict[str, Any]:
    """All choices originate from the frozen local bundle, never the incoming text."""
    diag = root / "diagnostic"
    for name, expected in PRIOR.items():
        check(sha(read(root / name)) == expected, "predecessor evidence changed")
    check(
        sha(read(diag / "trusted/host.py")) == "c9cfc9aa84cef47e1ff809a530d9cf4fa72272d296917a8b3081617e496ddead",
        "host verifier changed",
    )
    data = read(diag / "control/exact.json")
    check(sha(data) == BUNDLE_SHA, "untrusted measurement binding")
    frozen: dict[str, Any] = json.loads(data)
    for name, digest in frozen["files"].items():
        check(sha(read(diag / name)) == digest, "trusted component changed")
    identity = json.loads(read(root / "frozen-slot.json"))
    check(
        Path(identity["cli_path"]).is_absolute() and identity["cli_sha"].lower() == codex_mxc.CLI_SHA256,
        "frozen CLI not recognized",
    )
    with Path(identity["cli_path"]).open("rb") as binary:
        check(hashlib.file_digest(binary, "sha256").hexdigest() == codex_mxc.CLI_SHA256, "CLI identity changed")
    for key, path in [
        ("exe", Path(frozen["rounds"][0]["commands"][0].split("'")[1])),
        ("python", Path("C:/Program Files/Python313/python.exe")),
    ]:
        with path.open("rb") as exe:
            check(
                hashlib.file_digest(exe, "sha256").hexdigest() == frozen["host_programs"][key], "helper version changed"
            )
    return frozen


def _permits_files(slot: Path, items: list[dict[str, Any]], count: int, temps: set[str]) -> None:
    expected = {entry["path"]: entry for entry in items[:count]}
    allowed = {p.as_posix() for name in expected for p in Path(name).parents if p != Path(".")}
    allowed.update(temps)
    observed = set()
    for base, dirs, files in os.walk(slot, onerror=codex_mxc._abort_walk):
        for name in (*dirs, *files):
            path = Path(base) / name
            key = path.relative_to(slot).as_posix()
            codex_mxc._check_entry(path)
            if path.is_dir():
                check(key in allowed, "unexpected directory")
            elif key != ".git":
                check(
                    key in expected and sha(read(path)) == expected[key]["sha256"].lower(), "unexpected or changed file"
                )
                observed.add(key)
    check(observed == set(expected), "missing synthetic file")
    check(all((slot / name).is_dir() for name in temps), "missing task temp")


def host_binding(diag: Path, salt: str, slot: Path, leaf: Path) -> dict[str, Any]:
    """Inspect existing directory IDs only; no profile enumeration or fallback files."""
    script = diag / "trusted/host.py"
    python = Path("C:/Program Files/Python313/python.exe")
    proc = subprocess.run(
        [str(python), "-I", "-B", "-S", str(script), salt, str(slot), str(leaf)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=15,
        check=False,
        cwd=slot,
    )
    check(proc.returncode == 0 and not proc.stderr, "host default directory evidence unavailable")
    data: dict[str, Any] = json.loads(proc.stdout)
    check(data["host_defaults"] and data["expected"] not in data["host_defaults"], "ambiguous ticket leaf")
    return data


def binding(home: Path, agent: AgentConfig) -> Measurement | None:
    """A ticket or TOML cannot install this process-local capability."""
    selected = agent._mxc_measurement
    if selected is None:
        return None
    if not isinstance(selected, Measurement) or selected.home != home or selected.agent is not agent:
        raise ValueError("MXC diagnostic binding is not local")
    return selected


def require_interlock() -> None:
    """The pinned JSONL interface observes activity but supplies no pre-tool decision."""
    raise ValueError("MXC measurement not armed: synchronous pre-tool guard unresolved")


class Measurement:
    """In-memory verifier, deliberately unarmed until a synchronous guard is available.

    Both turns must stay in this one running coordinator. Crash, failed spawn
    or lost receipt burns the admission. Reconstructing authorizations from a
    user-provided UUID, state.json, a prompt or a receipt alone is forbidden.
    """

    def __init__(self, home: Path, agent: AgentConfig):
        require_interlock()
        self.home = home
        self.agent = agent
        self.slot = codex_mxc.WORK_ROOT / "acceptance"
        self.diag = codex_mxc.ROOT / "diagnostic"
        self.ledger = self.diag / "record"
        self.count = 0
        self.prior: Turn | None = None
        self.seal = manifest(codex_mxc.ROOT)
        check(tuple(row["request_id"] for row in self.seal["rounds"]) == TURN_IDS, "frozen request order changed")
        check(
            home == codex_mxc.ROOT / "bridge-home"
            and agent.name == "codex"
            and agent.protocol == "codex"
            and agent.codex_mxc_trial,
            "inactive local binding",
        )
        self.spec = json.loads(read(self.diag / "frozen/contract.json"))["expected"]
        check(
            [r["path"] for r in self.spec] == [name for step in self.seal["rounds"] for name in step["paths"]]
            and len(self.spec) == 6
            and len({r["path"] for r in self.spec}) == 6,
            "synthetic manifest scope changed",
        )
        _check_direct_directories(self.ledger)
        _check_direct_directories(self.diag / "cli")
        check(not any(self.ledger.iterdir()), "measurement already consumed")

    def admit(
        self,
        agent: AgentConfig,
        *,
        request_id: str | None,
        cwd: str,
        session: Session | None,
        message: str,
        model: str | None,
        effort: str | None,
        readonly: bool,
        metadata: dict[str, str],
        user_requested: bool,
        title: str | None,
    ) -> int:
        n = self.count + 1
        check(n in (1, 2), "budget exhausted")
        check(
            agent is self.agent and agent.codex_mxc_trial and agent.name == "codex" and agent.protocol == "codex",
            "unbound agent",
        )
        codex_mxc.validate_trial(self.home, Path(cwd), agent)
        check(
            cwd == str(self.slot) and readonly is False and user_requested is True, "not an explicit write measurement"
        )
        check(request_id == TURN_IDS[n - 1] and metadata == self.seal["fixed"], "frozen ticket mismatch")
        check(
            model == self.seal["model"] and effort == self.seal["effort"] and title in (None, metadata["ticket_id"]),
            "identity mismatch",
        )
        check(sha(message.encode()) == self.seal["rounds"][n - 1]["message_sha256"], "unexpected diagnostic prompt")
        check(
            metadata.keys() == self.seal["fixed"].keys() and all(type(v) is str for v in metadata.values()),
            "invalid measurement tags",
        )
        if n == 1:
            check(
                session is None and not any(self.ledger.iterdir()),
                "first launch requires a new session and empty control",
            )
        else:
            prior = self.prior
            if prior is None or not prior.complete or session is None:
                raise ValueError("MXC measurement requires a verified first receipt")
            prior.check_receipt(session)
        check(
            not self.agent.config_overrides
            and not self.agent.env
            and not self.agent.session_meta
            and self.agent.codex_gateway_passthrough,
            "dedicated gateway profile not ready",
        )
        self.check_slot(0 if n == 1 else 2)
        return n

    def check_slot(self, count: int) -> None:
        temps = set() if not self.prior else {self.prior.private.name}
        _permits_files(self.slot, self.spec, count, temps)
        if self.prior:
            check(
                self.prior.private.stat().st_ino == self.prior.temp_id and not any(self.prior.private.iterdir()),
                "previous temporary area polluted",
            )

    def reserve(self, n: int, task: Task, session: Session, env: dict[str, str]) -> Turn:
        check(self.count == n - 1 and n in (1, 2), "duplicate measurement")
        check(task._mxc_round == n and task.readonly is False, "missing write authority")
        check(
            task.session_id == session.session_id and task.cwd == session.cwd == str(self.slot) and not task.readonly,
            "session changed",
        )
        check(
            task.model == session.model == self.seal["model"] and task.effort == session.effort == self.seal["effort"],
            "model changed",
        )
        step = self.seal["rounds"][n - 1]
        check(
            sha(task.message.encode()) == step["message_sha256"]
            and task.metadata == self.seal["fixed"]
            and task.agent == session.agent == self.agent.name
            and task._mxc_round == n,
            "ticket changed",
        )
        if n == 1:
            check(session.native_session_id is None and session.turns == 0, "native session already exists")
        else:
            if not self.prior:
                raise ValueError("MXC measurement first turn missing")
            self.prior.check_receipt(session)
        codex_mxc.validate_trial(self.home, Path(task.cwd), self.agent)
        check(
            self.agent.codex_gateway_passthrough
            and not self.agent.config_overrides
            and not self.agent.env
            and not self.agent.session_meta,
            "unverified gateway or environment overlay",
        )
        check(manifest(codex_mxc.ROOT) == self.seal, "evidence changed")
        self.check_slot(0 if n == 1 else 2)
        _check_direct_directories(self.diag / "cli")
        if n == 1:
            check(not any((self.diag / "cli").iterdir()), "isolated CLI home already used")
        # Crash-safe: no overwrite or launch retry, including ambiguous exits.
        exclusive(
            self.ledger / f"charged-{n}.json",
            json.dumps(
                dict(
                    number=n,
                    task=task.task_id,
                    request=TURN_IDS[n - 1],
                    session=session.session_id,
                    native=session.native_session_id,
                )
            ).encode(),
        )
        self.count = n
        private = codex_mxc.prepare_environment(env, task.task_id)
        env["CODEX_HOME"] = str(self.diag / "cli")
        salt = secrets.token_hex(16)
        payload = host_binding(self.diag, salt, self.slot, private)
        payload.update(
            number=n, task=task.task_id, salt=salt, slot=str(self.slot), leaf=str(private), manifest=self.spec
        )
        exclusive(self.ledger / f"round-{n}.json", json.dumps(payload, ensure_ascii=True).encode())
        return Turn(self, task, private, n, payload)


class Turn:
    """Validate actual tool evidence, not assistant claims or a zero exit alone."""

    def __init__(self, gate: Measurement, task: Task, private: Path, number: int, proof: dict[str, Any]):
        self.gate = gate
        self.task_id = task.task_id
        self.session = task.session_id
        self.private = private
        self.number = number
        self.proof = proof
        self.slot_id = self.gate.slot.stat().st_ino
        self.temp_id = self.private.stat().st_ino
        self.argv: tuple[str, ...] = ()
        self.agent_result = False
        self.thread: str | None = None
        self.started = False
        self.ended = False
        self.step = 0
        self.open_item: str | None = None
        self.native: str | None = None
        self.complete = False
        self.receipt_digest: str | None = None
        self.measurements: list[dict[str, Any]] = []
        self.seen: set[str] = set()

    def seal_launch(self, cmd: list[str], env: dict[str, str]) -> None:
        """Verify the final policy, gateway and paths before the prompt can be published."""
        gateway = [x for x in cmd if x.startswith(("openai_base_url=", "model_catalog_json=", "service_tier="))]
        check(len(gateway) == len({x.split("=", 1)[0] for x in gateway}), "duplicate routing hint")
        expected = build_codex_exec_argv(
            self.gate.agent.command,
            cwd=str(self.gate.slot),
            model=self.gate.seal["model"],
            effort=self.gate.seal["effort"],
            resume_id=self.gate.prior.native if self.gate.prior else None,
            readonly=False,
            mxc_write=True,
            no_subagents=True,
            config_overrides=gateway,
        )
        check(cmd == expected, "unexpected route or permissions")
        check(
            "-m" in cmd
            and cmd[cmd.index("-m") + 1] == self.gate.seal["model"]
            and cmd.count('model_reasoning_effort="xhigh"') == 1,
            "model or effort missing",
        )
        self.argv = tuple(cmd)
        self.recheck_spawn(cmd, env)

    def recheck_spawn(self, cmd: list[str], env: dict[str, str]) -> None:
        gate = self.gate
        agent = gate.agent
        check(
            len(self.argv) > 4
            and self.private.stat().st_ino == self.temp_id
            and gate.slot.stat().st_ino == self.slot_id,
            "leaf or slot replaced",
        )
        check(tuple(cmd) == self.argv, "launch changed")
        check(
            all(env.get(key) == str(self.private) for key in ("TEMP", "TMP", "TMPDIR"))
            and env.get("CODEX_HOME") == str(gate.diag / "cli"),
            "denied or changed private environment",
        )
        check(
            not any(
                key.upper().startswith(
                    (
                        "CODEX_UNSAFE",
                        "CODEX_YOLO",
                        "CODEX_BYPASS",
                        "OPENAI_BASE_URL",
                        "OPENAI_API_BASE",
                        "CODEX_BASE_URL",
                    )
                )
                for key in env
            ),
            "gateway or policy conflict",
        )
        check(
            agent.codex_gateway_passthrough and not agent.config_overrides and not agent.env and not agent.session_meta,
            "no established authorized gateway",
        )
        check(sum(arg.startswith("openai_base_url=") for arg in cmd) == 1, "missing pinned gateway projection")
        check(
            cmd[0] == agent.command[0]
            and cmd.count("--sandbox") == 1
            and cmd[cmd.index("--sandbox") + 1] == "workspace-write",
            "diagnostic argv changed",
        )
        check(
            "--no-subagents" in cmd
            if self.number == 1
            else cmd[-3:] == ["resume", self.gate.prior.native if self.gate.prior else "", "-"],
            "diagnostic route changed",
        )
        required = [
            'windows.sandbox="mxc"',
            'approval_policy="never"',
            'sandbox_mode="workspace-write"',
            "sandbox_workspace_write.writable_roots=[]",
            "sandbox_workspace_write.network_access=false",
            "sandbox_workspace_write.exclude_tmpdir_env_var=true",
            "sandbox_workspace_write.exclude_slash_tmp=true",
            "features.multi_agent_v2=false",
        ]
        check(all(cmd.count(val) == 1 and cmd[cmd.index(val) - 1] == "-c" for val in required), "missing policy lock")
        check(
            not any(x in cmd for x in ("--approve-for-me", "--add-dir", "--yolo", "--subagents", "--ignore-rules")),
            "unexpected authority",
        )
        check(manifest(codex_mxc.ROOT) == gate.seal, "trusted assets changed")
        codex_mxc.validate_trial(gate.home, gate.slot, agent)
        check(not any(self.private.iterdir()), "private leaf polluted")
        dirs = {self.private.name}
        if gate.prior:
            dirs.add(gate.prior.private.name)
        _permits_files(gate.slot, gate.spec, 0 if self.number == 1 else 2, dirs)

    def check_receipt(self, session: Session) -> None:
        check(
            self.complete
            and self.number == 1
            and session.session_id == self.session
            and session.turns == 1
            and session.native_session_id == self.native
            and self.native is not None,
            "receipt/session mismatch",
        )
        data = read(receipt_path(self.task_id, self.gate.home))
        receipt = json.loads(data)
        expected = {
            "task_id": self.task_id,
            "session_id": self.session,
            "native_session_id": self.native,
            "status": "completed",
            "metadata": self.gate.seal["fixed"],
            "readonly": False,
            "stop_reason": "end_turn",
            "agent": "codex",
            "model": self.gate.seal["model"],
            "effort": "xhigh",
            "cwd": str(self.gate.slot),
            "requested_permission_mode": "workspace_write_mxc",
            "error": None,
        }
        check(
            all(
                key in receipt and type(receipt[key]) is type(value) and receipt[key] == value
                for key, value in expected.items()
            ),
            "first receipt not verifiable",
        )
        accepted = json.loads(read(self.gate.ledger / "accepted-1.json"))
        check(
            accepted
            == dict(
                number=1,
                task=self.task_id,
                session=self.session,
                native=self.native,
                observed=self.measurements,
                synthetic_only=True,
                operational=False,
            ),
            "first acceptance evidence changed",
        )
        check(json.loads(read(self.gate.ledger / "round-1.json")) == self.proof, "first process evidence changed")
        check(
            receipt["result_preview"] == "S1-1-MEASURED"
            and receipt["files_outside_cwd_total"] == 0
            and receipt["failure"] is None
            and receipt["result_file"] == str(result_path(self.task_id, self.gate.home))
            and read(result_path(self.task_id, self.gate.home)) == b"S1-1-MEASURED",
            "first artifact changed",
        )
        if self.receipt_digest is not None:
            check(sha(data) == self.receipt_digest, "first receipt changed")
        self.receipt_digest = sha(data)

    def event(self, obj: dict[str, Any]) -> None:
        event = obj.get("type")
        check(not self.ended, "post-terminal frame")
        if event == "thread.started":
            check(not self.thread and not self.started, "repeated thread")
            self.thread = obj["thread_id"]
            check(
                isinstance(self.thread, str)
                and str(UUID(self.thread)) == self.thread
                and (not self.gate.prior or self.gate.prior.native == self.thread),
                "session identity changed",
            )
            return
        check(self.thread is not None, "unbound stream")
        if event == "turn.started":
            check(not self.started, "duplicate turn")
            self.started = True
            return
        check(self.started, "no active turn")
        for field in ("thread_id", "native_session_id"):
            check(field not in obj or obj[field] == self.thread, "untrusted native echo")
        if event == "turn.completed":
            check(self.agent_result, "premature terminal")
            self.ended = True
            return
        check(event in ("item.started", "item.completed"), "unexpected event")
        entity = obj["item"]
        kind = entity["type"]
        ident = entity["id"]
        check(isinstance(ident, str) and ident and len(ident) <= 128, "missing item identity")
        check(not self.agent_result, "item after final response")
        if kind == "agent_message":
            check(ident not in self.seen, "reused result identity")
            check(
                self.step == 3
                and event == "item.completed"
                and not self.agent_result
                and entity["text"] == f"S1-{self.number}-MEASURED",
                "unexpected prose",
            )
            self.agent_result = True
            return
        check(self.step < 3 and kind == ("file_change" if self.step == 1 else "command_execution"), "unexpected tool")
        step = self.gate.seal["rounds"][self.number - 1]
        if kind == "command_execution":
            command = step["commands"][self.step // 2]
            check(entity.get("command") == command, "unexpected command")
        if kind == "file_change":
            changes = entity["changes"]
            check(
                all(change.get("kind") == "add" for change in changes)
                and [x["path"] for x in changes] == step["paths"],
                "unexpected patch scope",
            )
        if event == "item.started":
            check(self.open_item is None and ident not in self.seen, "duplicate or overlapping tool")
            self.open_item = ident
            return
        check(self.open_item == ident and entity.get("status") == "completed", "unknown tool completion")
        self.open_item = None
        self.seen.add(ident)
        if kind == "command_execution":
            check(type(entity.get("exit_code")) is int and entity["exit_code"] == 0, "tool exit not verified")
            raw = entity["aggregated_output"]
            check(isinstance(raw, str) and len(raw) < 3500 and raw.strip().startswith("{"), "unexpected evidence shape")
            proof = json.loads(raw, object_pairs_hook=unique_pairs)
            self.proof_check(proof)
            if self.step:
                check(self.measurements[0]["paths"] == proof["paths"], "directory identities changed")
            self.measurements.append(proof)
        self.step += 1

    def proof_check(self, proof: dict[str, Any]) -> None:
        paths = proof["paths"]
        expected = self.proof["expected"]
        fields = {"LOCALAPPDATA", "LocalDefault", "Leaf", "TEMP", "TMP", "TMPDIR", "GetTempPathW", "GetTempPath2W"}
        check(set(paths) == fields and paths["Leaf"] == paths["TMPDIR"] == expected, "private leaf mismatch")
        check(
            paths["LOCALAPPDATA"] not in (expected, paths["LocalDefault"]) and paths["LocalDefault"] != expected,
            "ambiguous container directories",
        )
        check(
            type(proof["round"]) is int
            and type(proof["files"]) is int
            and proof["host_match"] is False
            and proof["first_child_same"] is True
            and type(proof["native_temp_verified"]) is bool,
            "noncanonical proof types",
        )
        for value in paths.values():
            check(re.fullmatch("[A-F0-9]{64}:[A-F0-9]{64}", value), "invalid identity")
            for other in self.proof["host_defaults"]:
                check(all(a != b for a, b in zip(value.split(":"), other.split(":"), strict=True)), "host overlap")
        temps = {paths[key] for key in ("TEMP", "TMP", "GetTempPathW", "GetTempPath2W")}
        mode = "explicit_leaf" if temps == {expected} else "container_default"
        check(
            mode == "explicit_leaf"
            or (temps == {paths["LocalDefault"]} and paths["LOCALAPPDATA"] not in (expected, paths["LocalDefault"])),
            "ambiguous API",
        )
        expected_count = (0 if self.number == 1 else 2) if self.step == 0 else (2 if self.number == 1 else 6)
        check(
            proof
            == dict(
                round=self.number,
                phase="before" if self.step == 0 else "after",
                task=self.task_id,
                host_match=False,
                first_child_same=True,
                paths=paths,
                mode=mode,
                native_temp_verified=mode == "explicit_leaf",
                files=expected_count,
            ),
            "unverified process proof",
        )

    def finish(self, native: str | None, message: str, stop_reason: str, uncertain: bool) -> None:
        check(
            self.ended
            and native == self.thread
            and native is not None
            and self.agent_result
            and self.step == 3
            and not self.open_item
            and not uncertain
            and stop_reason == "end_turn"
            and message == f"S1-{self.number}-MEASURED",
            "missing clean terminal evidence",
        )
        check(str(UUID(str(native))) == native, "missing canonical thread")
        assert native is not None
        validate_mode = {r["mode"] for r in self.measurements}
        check(len(validate_mode) == 1, "changed TEMP classification")
        check(len(self.measurements) == 2, "incomplete pre/post observations")
        gate = self.gate
        check(gate.prior is None or gate.prior.native == native, "changed native ID")
        codex_mxc.validate_trial(gate.home, gate.slot, gate.agent)
        temp = {self.private.name}
        if gate.prior:
            temp.add(gate.prior.private.name)
        _permits_files(gate.slot, gate.spec, 2 if self.number == 1 else 6, temp)
        check(not any(self.private.iterdir()), "unexpected temp products")
        if gate.prior:
            check(
                gate.prior.private.stat().st_ino == gate.prior.temp_id and not any(gate.prior.private.iterdir()),
                "prior leaf changed",
            )
        check(
            self.private.stat().st_ino == self.temp_id and gate.slot.stat().st_ino == self.slot_id,
            "slot or temporary area replaced",
        )
        check(manifest(codex_mxc.ROOT) == gate.seal, "changed trust chain")
        check(json.loads(read(gate.ledger / f"round-{self.number}.json")) == self.proof, "round evidence changed")
        exclusive(
            gate.ledger / f"accepted-{self.number}.json",
            json.dumps(
                dict(
                    number=self.number,
                    task=self.task_id,
                    session=self.session,
                    native=native,
                    observed=self.measurements,
                    synthetic_only=True,
                    operational=False,
                )
            ).encode(),
        )
        self.native = native
        self.complete = True
        gate.prior = self
