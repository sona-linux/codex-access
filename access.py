#!/usr/bin/env python3
"""Sona accessibility integration for the native interactive Codex terminal."""

import asyncio
import errno
import fcntl
import json
import os
from pathlib import Path
from contextlib import closing
import pty
import re
import shutil
import signal
import sqlite3
import sys
import tempfile
import termios
import tty

MODES = ("Speak all", "Important prompts only", "Completed replies only")
LEGACY = dict(zip(b"!@#$%^", range(1, 7)))
PASTE_START, PASTE_END = b"\x1b[200~", b"\x1b[201~"
CSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
SHIFT_KEY = re.compile(rb"\x1b\[([0-9]+)(?::[0-9:]*)?;([26])(?::([123]))?u")
XTERM_MODIFIED_KEY = re.compile(rb"\x1b\[27;([0-9]+);([0-9]+)~")
QUOTE_KEY = re.compile(rb"\x1b\[(?:93;5(?::1)?u|27;5;93~)")
DOUBLE_PRESS_SECONDS = .4
OUTPUT_LIMIT = 12000
# Our first question to the server (answers). For so many seconds the terminal
# is held back for its answer, and after so many that is said.
READY = "sona-ready"
SERVER_LIMIT, STILL_STARTING = 120, 5
COMMANDS = set("exec e review login logout mcp plugin app-server remote-control completion update doctor sandbox debug apply queue archive delete migrate-rollouts migrate-nfs-db unarchive cloud exec-server features help".split())
ATTACH_IMAGES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}


class Keys:
    def __init__(self):
        self.pending = b""
        self.pasting = False
        self.literal = False

    def feed(self, data, legacy, flush=False, enabled=True):
        data = self.pending + data
        self.pending = b""
        while data:
            marker = PASTE_END if self.pasting else PASTE_START
            if self.pasting:
                end = data.find(marker)
                if end >= 0:
                    end += len(marker)
                    yield data[:end]
                    self.pasting = False
                    data = data[end:]
                    continue
                tail = next((n for n in range(len(marker) - 1, 0, -1) if data.endswith(marker[:n])), 0)
                if tail:
                    self.pending = data[-tail:]
                    data = data[:-tail]
                if data:
                    yield data
                return

            if data.startswith(marker):
                self.pasting = True
                yield marker
                data = data[len(marker):]
                continue
            if data.startswith(b"\x1b"):
                match = CSI.match(data)
                if match:
                    sequence = match.group()
                    key = SHIFT_KEY.fullmatch(sequence)
                    if QUOTE_KEY.fullmatch(sequence):
                        if self.literal:
                            yield b"\x1d"
                        self.literal = not self.literal
                        data = data[len(sequence):]
                        continue
                    xterm = XTERM_MODIFIED_KEY.fullmatch(sequence)
                    number = int(key[1]) if key else int(xterm[2]) if xterm else 0
                    shortcut = number - 48 if 49 <= number <= 54 else LEGACY.get(number)
                    if xterm or key and key[2] == b"6":
                        modifiers = (xterm or key)[1 if xterm else 2]
                        shortcut = shortcut + 6 if enabled and modifiers == b"6" and shortcut in (1, 2) else None
                    if shortcut and not self.literal:
                        if not key or key[3] not in (b"2", b"3"):
                            yield shortcut
                    elif xterm:
                        modifiers = int(xterm[1])
                        if modifiers == 5 and (64 <= number <= 95 or 97 <= number <= 122):
                            yield bytes((number & 31,))
                        else:
                            yield f"\x1b[{number};{modifiers}u".encode()
                    else:
                        yield sequence
                    self.literal = False
                    data = data[len(sequence):]
                    continue
                if not flush and (len(data) == 1 or data.startswith(b"\x1b[")):
                    self.pending = data
                    return
                if len(data) > 1 and data[1] != 27:
                    yield data[:2]
                    data = data[2:]
                    continue
            key, data = data[0], data[1:]
            if key == 29 and not self.literal:
                self.literal = True
            elif self.literal and enabled and legacy and key in b"12":
                yield key - 42
                self.literal = False
            elif legacy and key in LEGACY and not self.literal:
                yield LEGACY[key]
            else:
                yield bytes((key,))
                self.literal = False


def user_text(items):
    return "\n".join(item.get("text") or item.get("path") or "Image attachment"
                     for item in items)


def item_text(item):
    kind = item.get("type")
    if kind == "userMessage":
        return "You", user_text(item.get("content", []))
    if kind == "agentMessage":
        return "Codex", item.get("text") or ""
    if kind == "plan":
        return "Plan", item.get("text") or ""
    if kind == "commandExecution":
        return "Command", "\n".join(filter(None, (item.get("command"), item.get("aggregatedOutput"))))
    if kind == "fileChange":
        return "File changes", ", ".join(change.get("path", "") for change in item.get("changes", []))
    if kind == "webSearch":
        return "Search", item.get("query") or ""
    if kind in {"mcpToolCall", "dynamicToolCall", "collabAgentToolCall"}:
        return "Tool", str(item.get("tool") or "Tool activity")
    return "", ""


def local_history(thread, all_pages):
    """Read Codex's local history projection when the app-server API lacks pagination."""
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser().resolve()
    for target in sorted(home.glob("thread_history_*.sqlite"), reverse=True):
        try:
            with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, timeout=.3)) as db:
                if all_pages:
                    rows = db.execute(
                        "SELECT item_json FROM thread_items WHERE thread_id=? ORDER BY rollout_ordinal",
                        (thread,))
                    return [json.loads(row[0]) for row in rows]
                rows = db.execute(
                    "SELECT item_json FROM thread_items WHERE thread_id=? "
                    "AND item_type IN ('userMessage', 'agentMessage') ORDER BY rollout_ordinal DESC LIMIT 50",
                    (thread,))
                return list(reversed([json.loads(row[0]) for row in rows]))
        except (sqlite3.Error, ValueError):
            continue
    return []


class Access:
    def __init__(self, binary):
        self.binary = binary
        self.enabled = True
        self.mode = 2
        self.draft = {}
        self.thread = None
        self.active_turn = None
        self.last_prompt = ""
        self.last_reply = ""
        self.final_reply = ""
        self.awaiting = {}
        self.calls = {}
        self.next_id = 0
        self.writer = None
        self.server = None      # started, and not yet joined to the terminal
        self.dialog = None
        self.speaker = None
        self.speech_lock = asyncio.Lock()
        self.approvals = {}
        self.server_requests = {}
        self.overlay_task = None
        self.overlay_reading = False
        self.detached = False
        self.closed_chat = False
        self.thread_info = {}
        self.launch_thread_options = {}
        self.items = {}
        self.turn_output = {}
        self.running_steps = {}
        self.latest_step = ""
        self.turn_error = ""
        self.shortcut_timer = None
        self.pending_shortcut = None

    def reset_progress(self):
        self.turn_error = ""
        self.turn_output.clear()
        self.running_steps.clear()
        self.latest_step = ""

    def track_progress(self, method, params):
        if method in {"item/started", "item/completed"}:
            item = params["item"]
            ident = item.get("id")
            label, text = item_text(item)
            if label == "Codex":
                if text:
                    self.turn_output[ident] = text
                return
            if label not in {"Search", "Command", "Tool", "File changes"}:
                return
            description = "Searching the web" if label == "Search" else label
            step = f"{description}. {text}".strip()
            if method == "item/started":
                self.running_steps[ident] = step
            else:
                self.running_steps.pop(ident, None)
            self.latest_step = step
        elif method == "item/agentMessage/delta":
            ident = params.get("itemId")
            delta = params.get("delta") or ""
            self.turn_output[ident] = (self.turn_output.get(ident, "") + delta)[-OUTPUT_LIMIT:]
        elif method in {"item/commandExecution/outputDelta", "item/fileChange/outputDelta",
                        "item/mcpToolCall/progress"}:
            text = params.get("delta") or params.get("message") or ""
            if text.strip():
                ident = params.get("itemId")
                self.latest_step = text[-OUTPUT_LIMIT:]
                if ident in self.running_steps:
                    self.running_steps[ident] = self.latest_step

    def current_step(self):
        if self.approvals:
            return next(iter(self.approvals.values()))
        if self.active_turn:
            return (next(reversed(self.running_steps.values()), "") or self.latest_step
                    or next(reversed(self.turn_output.values()), "") or "Codex is working, response pending.")
        return next(reversed(self.turn_output.values()), "") or self.last_reply or "No Codex response yet."

    async def say(self, text, interrupt=False):
        if not text:
            return
        folder = os.environ.get("XDG_RUNTIME_DIR")
        if folder:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_unix_connection(Path(folder) / "sona-agent-speech.sock"), .4)
                try:
                    packet = {"kind": "alert" if interrupt else "reply", "text": text[:24000],
                              "source": "Codex", "pids": [os.getpid(), os.getppid()]}
                    writer.write(json.dumps(packet).encode() + b"\n")
                    await writer.drain()
                    if await asyncio.wait_for(reader.readline(), .4) == b"ok\n":
                        return
                finally:
                    writer.close()
            except (OSError, TimeoutError):
                pass
        if not shutil.which("spd-say"):
            return
        if interrupt and self.speaker and self.speaker.returncode is None:
            self.speaker.terminate()
        priority = "message" if interrupt else "text"
        self.speaker = await asyncio.create_subprocess_exec(
            "spd-say", "--application-name", "Sona-Codex", "--priority", priority,
            "--wait", "--", text[:24000], stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL)

    def speak(self, text, interrupt=False):
        if not text:
            return

        async def deliver():
            async with self.speech_lock:
                await self.say(text, interrupt)

        asyncio.create_task(deliver())

    def announce(self, text):
        if self.enabled and not self.overlay_reading and text:
            self.speak(text)

    @property
    def overlay_progress(self):
        return self.mode == 2 and self.overlay_task is not None and not self.overlay_task.done()

    def from_client(self, message):
        method = message.get("method")
        params = message.get("params") or {}
        if method in {"thread/start", "thread/resume", "thread/fork"}:
            # The terminal starts ephemeral threads for tasks such as generating chat titles.
            if params.get("ephemeral"):
                return
            if not self.detached:
                self.launch_thread_options = {
                    field: params[field] for field in (
                        "approvalPolicy", "approvalsReviewer", "sandbox", "permissions",
                        "runtimeWorkspaceRoots", "model", "modelProvider",
                    ) if field in params
                }
            self.calls[message["id"]] = method
        elif method in {"turn/start", "turn/steer"}:
            if params.get("threadId", self.thread) != self.thread:
                return
            self.last_prompt = user_text(params.get("input", []))
            self.calls[message["id"]] = method
            if method == "turn/start" and not self.active_turn:
                self.active_turn = "pending"
                self.reset_progress()
        elif not method and "id" in message:
            self.server_requests.pop(message["id"], None)
            prompt = self.approvals.pop(message["id"], None)
            if prompt and self.enabled and self.mode < 2:
                self.speak("Response sent to the Codex prompt.")

    def from_server(self, message):
        ident = message.get("id")
        if ident == READY:
            return False
        if ident in self.awaiting and "method" not in message:
            future = self.awaiting.pop(ident)
            if not future.done():
                if "error" in message:
                    future.set_exception(RuntimeError(message["error"].get("message", "Codex returned an error.")))
                else:
                    future.set_result(message.get("result", {}))
            return False
        method = message.get("method")
        params = message.get("params") or {}
        if not method and ident in self.calls:
            call = self.calls.pop(ident)
            thread = (message.get("result") or {}).get("thread")
            if thread and call.startswith("thread/") and not self.detached and not thread.get("ephemeral"):
                self.thread = thread["id"]
                self.thread_info = thread
                self.items.clear()
                self.reset_progress()
                self.approvals.clear()
                self.last_prompt = self.last_reply = self.final_reply = ""
                status = thread.get("status") or {}
                self.active_turn = "pending" if status.get("type") == "active" else None
                turns = thread.get("turns", [])
                for turn in turns:
                    for item in turn.get("items", []):
                        self.record(item)
                if turns:
                    for item in turns[-1].get("items", []):
                        event = "item/started" if item.get("status") == "inProgress" else "item/completed"
                        self.track_progress(event, {"item": item})
                if not self.last_prompt or not self.last_reply:
                    asyncio.create_task(self.load_latest(self.thread))
            if call == "turn/start" and "error" in message and self.active_turn == "pending":
                self.active_turn = None
            return True
        if params.get("threadId") not in (None, self.thread):
            return True
        if method == "serverRequest/resolved":
            request_id = params.get("requestId")
            self.approvals.pop(request_id, None)
            self.server_requests.pop(request_id, None)
        elif method == "turn/started":
            self.reset_progress()
            self.active_turn = params.get("turn", {}).get("id", "pending")
            self.final_reply = ""
            self.announce("Thinking.")
        elif method == "turn/completed":
            self.active_turn = None
            turn = params.get("turn", {})
            if turn.get("status") == "failed":
                self.turn_error = (turn.get("error") or {}).get("message") or "Codex could not complete the response."
            self.running_steps.clear()
            self.approvals.clear()
            self.server_requests.clear()
            if self.enabled:
                message_text = self.final_reply
                if not message_text and self.mode == 0:
                    message_text = "Codex finished."
                if params.get("turn", {}).get("status") == "failed":
                    message_text = "Codex could not complete the response."
                self.announce(message_text)
        elif method == "item/completed":
            self.track_progress(method, params)
            item = params["item"]
            self.record(item)
            label, text = item_text(item)
            final_message = label == "Codex" and item.get("phase") != "commentary"
            if self.enabled and text and label != "You" and not final_message:
                if self.mode == 0 or self.mode == 1 and item.get("questions"):
                    self.announce(text if label == "Codex" else f"{label}. {text}")
                elif self.overlay_progress and label == "Codex":
                    self.announce(text)
                elif self.overlay_progress and label == "Command" and item.get("exitCode") not in (None, 0):
                    self.announce(f"Command exited with code {item['exitCode']}.")
        elif method == "item/started":
            self.track_progress(method, params)
            if params["item"].get("type") in {"userMessage", "agentMessage"}:
                self.record(params["item"])
            if self.mode == 0 or self.overlay_progress:
                label, text = item_text(params["item"])
                if label in {"Command", "File changes", "Tool", "Search"}:
                    if self.overlay_progress:
                        self.announce({
                            "Command": "Running command.",
                            "File changes": "Updating files.",
                            "Tool": f"Using tool. {text}",
                            "Search": f"Searching the web. {text}",
                        }[label])
                    else:
                        self.announce(f"Starting {label.lower()}. {text}")
        elif method == "item/agentMessage/delta":
            self.track_progress(method, params)
        elif method in {"item/commandExecution/outputDelta", "item/fileChange/outputDelta", "item/mcpToolCall/progress"}:
            self.track_progress(method, params)
            if self.enabled and self.mode == 0:
                self.announce(params.get("delta") or params.get("message"))
        elif method and (
            method.endswith("/requestApproval") or method.endswith("/requestUserInput")
            or method.endswith("/requestPermissions") or method.endswith("/elicitation/request")
        ):
            questions = " ".join(q.get("question", "") for q in params.get("questions", []))
            details = questions or params.get("reason") or params.get("message")
            command = params.get("command")
            prompt = "Codex needs your input."
            if details:
                prompt += " " + details
            if isinstance(command, str) and command:
                prompt += " Command. " + command
            if ident is not None:
                choices = []
                if method == "item/commandExecution/requestApproval":
                    decisions = params.get("availableDecisions")
                    if decisions is None:
                        decisions = ("accept", "cancel")
                    if "accept" in decisions:
                        choices.append("Press Y for yes.")
                    if "cancel" in decisions:
                        choices.append("Press N for no and give Codex new instructions.")
                    if "decline" in decisions:
                        choices.append("Press D for no and continue without running the command.")
                elif method == "item/fileChange/requestApproval":
                    choices.append("Press Y for yes or N for no and give Codex new instructions.")
                elif method in {"item/permissions/requestApproval", "item/permissions/requestPermissions"}:
                    choices.append("Press Y to grant permissions for this turn or D to deny.")
                self.approvals[ident] = " ".join([prompt, *choices])
                self.server_requests[ident] = (method, params, prompt)
            if self.enabled and (self.mode < 2 or self.overlay_progress):
                if self.overlay_progress and self.approval_options(method, params):
                    prompt += " Open Confirmation next to Add files to answer."
                self.speak(prompt, True)
        return True

    def record(self, item):
        if "id" in item:
            self.items[item["id"]] = item
        label, text = item_text(item)
        if label == "You" and text:
            self.last_prompt = text
        elif label == "Codex" and text:
            self.last_reply = text
            if item.get("phase") != "commentary":
                self.final_reply = text

    async def request(self, method, params):
        if self.writer is None:
            raise RuntimeError("Codex is still opening.")
        self.next_id += 1
        ident = f"sona-access-{self.next_id}"
        future = asyncio.get_running_loop().create_future()
        self.awaiting[ident] = future
        try:
            self.writer.write(json.dumps({"id": ident, "method": method, "params": params}).encode() + b"\n")
            await self.writer.drain()
            return await asyncio.wait_for(future, 12)
        finally:
            self.awaiting.pop(ident, None)

    async def history(self, thread, all_pages=False):
        cursor = None
        history = []
        while True:
            params = {"threadId": thread, "sortDirection": "desc", "limit": 50}
            if cursor:
                params["cursor"] = cursor
            try:
                page = await self.request("thread/items/list", params)
            except RuntimeError as error:
                if cursor or "not supported" not in str(error).lower() and "method not found" not in str(error).lower():
                    raise
                try:
                    loaded = await self.request("thread/read", {"threadId": thread, "includeTurns": True})
                except RuntimeError as legacy_error:
                    reason = str(legacy_error).lower()
                    if any(message in reason for message in (
                        "ephemeral", "not materialized", "before the first user message", "not supported"
                    )):
                        cached = await asyncio.to_thread(local_history, thread, all_pages)
                        return cached or (list(self.items.values()) if thread == self.thread else [])
                    raise
                return [item for turn in loaded.get("thread", {}).get("turns", [])
                        for item in turn.get("items", [])]
            history.extend(entry["item"] for entry in page.get("data", []))
            cursor = page.get("nextCursor")
            if not all_pages or not cursor:
                return list(reversed(history))

    async def load_latest(self, thread):
        try:
            history = await self.history(thread, all_pages=True)
        except (RuntimeError, TimeoutError, OSError):
            return
        if thread == self.thread and not self.closed_chat:
            saved = {item["id"]: item for item in history if "id" in item}
            self.items = {**saved, **self.items}
            for item in reversed(history):
                label, text = item_text(item)
                if label == "You" and not self.last_prompt:
                    self.last_prompt = text
                if label == "Codex" and not self.last_reply:
                    self.last_reply = text

    async def show(self, kind):
        thread = self.thread
        if not thread:
            self.speak("Open a conversation first.", True)
            return
        if self.dialog and not self.dialog.done():
            self.speak("A Codex dialog is already open.", True)
            return
        self.dialog = asyncio.current_task()
        try:
            history = []
            data = {"draft": self.draft.get("conversation" if kind == "compose" else kind, {})}
            if kind == "model":
                models = []
                params = {"includeHidden": False}
                while True:
                    page = await self.request("model/list", params)
                    models.extend(page.get("data", []))
                    if not page.get("nextCursor"):
                        break
                    params["cursor"] = page["nextCursor"]
                if not models:
                    raise RuntimeError("No models are available.")
                data["models"] = models
            elif kind == "conversation":
                history = await self.history(thread, all_pages=True)
                items = {item.get("id"): item for item in history}
                items.update(self.items)
                history = [{"label": label, "text": text} for label, text in map(item_text, items.values()) if text]
            data["history"] = history
            process = await asyncio.create_subprocess_exec(
                sys.executable, str(Path(__file__).with_name("dialogs.py")), kind,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
            try:
                output, _ = await process.communicate(json.dumps(data).encode())
            except asyncio.CancelledError:
                if process.returncode is None:
                    process.terminate()
                    await process.wait()
                raise
            if process.returncode:
                raise RuntimeError("Could not open the accessible dialog. A Sona desktop session is required.")
            if not output.strip():
                return
            result = json.loads(output)
            if self.thread != thread:
                raise RuntimeError("The active conversation changed. Reopen the dialog.")
            if kind == "model":
                await self.request("thread/settings/update", {"threadId": thread, "model": result["model"]})
                self.speak(f'Model selected. {result["model"]}.', True)
                return
            draft_kind = "conversation" if kind == "compose" else kind
            self.draft[draft_kind] = result
            if self.approvals:
                raise RuntimeError("Resolve the pending Codex prompt in the terminal before sending.")
            prompt = result.get("prompt", "").strip()
            files = result.get("files", [])
            inputs = [{"type": "text", "text": prompt, "text_elements": []}]
            paths = []
            for filename in files:
                path = Path(filename)
                if not path.is_file():
                    raise RuntimeError(f"File is unavailable. {path.name}")
                if path.suffix.lower() in ATTACH_IMAGES:
                    inputs.append({"type": "localImage", "path": str(path)})
                else:
                    paths.append(str(path))
            if paths:
                inputs[0]["text"] += "\n\nLocal files for this request:\n" + "\n".join(json.dumps(p) for p in paths)
            self.last_prompt = prompt
            if self.active_turn and self.active_turn != "pending":
                await self.request("turn/steer", {"threadId": thread, "expectedTurnId": self.active_turn, "input": inputs})
            elif self.active_turn == "pending":
                raise RuntimeError("Codex is opening a response. Send the message again once the turn starts.")
            else:
                self.reset_progress()
                await self.request("turn/start", {"threadId": thread, "input": inputs})
            self.draft.pop(draft_kind, None)
        except (ValueError, RuntimeError, TimeoutError, OSError) as error:
            self.speak(str(error) or "Codex timed out.", True)

    def finish_shortcut(self):
        if self.shortcut_timer:
            self.shortcut_timer.cancel()
        number = self.pending_shortcut
        self.pending_shortcut = self.shortcut_timer = None
        if number is not None:
            self.shortcut(number)

    def keypress(self, number):
        if number in (1, 7):
            if number == self.pending_shortcut:
                self.shortcut_timer.cancel()
                self.pending_shortcut = self.shortcut_timer = None
                if number == 1:
                    self.speak(self.current_step(), True)
                else:
                    asyncio.create_task(self.show("compose"))
                return
            self.finish_shortcut()
            self.pending_shortcut = number
            self.shortcut_timer = asyncio.get_running_loop().call_later(
                DOUBLE_PRESS_SECONDS, self.finish_shortcut)
        else:
            self.finish_shortcut()
            self.shortcut(number)

    def shortcut(self, number):
        if number == 4:
            self.enabled = not self.enabled
            self.speak("Codex accessibility on." if self.enabled else "Codex accessibility off.", True)
        elif self.enabled:
            if number == 1:
                if self.approvals:
                    text = next(iter(self.approvals.values()))
                elif self.active_turn:
                    text = "Codex is working, response pending."
                else:
                    text = self.last_reply or "No Codex response yet."
                self.speak(text, True)
            elif number == 2:
                self.speak("Last input. " + self.last_prompt if self.last_prompt else "No prompt submitted yet.", True)
            elif number == 3:
                self.mode = (self.mode + 1) % len(MODES)
                self.speak(MODES[self.mode], True)
            elif number == 5 and self.overlay_task is not None:
                self.open_overlay()
            elif number in (5, 6, 7):
                asyncio.create_task(self.show({5: "conversation", 6: "files", 7: "model"}[number]))
            elif number == 8:
                messages = list(filter(None, self.turn_output.values()))
                output = "\n".join(messages)[-OUTPUT_LIMIT:]
                step = self.current_step()
                self.speak("\n".join(filter(None, (output, step if step not in messages else ""))), True)

    def open_overlay(self):
        if not self.overlay_task or self.overlay_task.done():
            self.overlay_task = asyncio.create_task(self.run_overlay())

    def approval_options(self, method, params):
        if method == "item/commandExecution/requestApproval":
            available = params.get("availableDecisions")
            if available is None:
                available = ["accept", "decline", "cancel"]
            negative = "decline" if "decline" in available else "cancel"
            choices = []
            if negative in available:
                choices.append(("No", {"decision": negative}))
            if "accept" in available:
                choices.append(("Yes, once", {"decision": "accept"}))
            return choices
        if method == "item/fileChange/requestApproval":
            return [("No", {"decision": "decline"}), ("Yes, once", {"decision": "accept"})]
        if method in {"item/permissions/requestApproval", "item/permissions/requestPermissions"}:
            return [
                ("No", {"permissions": {}, "scope": "turn"}),
                ("Yes, for this turn", {"permissions": params.get("permissions", {}), "scope": "turn"}),
            ]
        return []

    def overlay_snapshot(self):
        rows = []
        approvals = {}
        if self.closed_chat:
            return {"kind": "snapshot", "thread": None, "rows": rows, "approvals": approvals,
                    "status": "Chat closed. Control plus N opens the File menu."}
        for ident, item in self.items.items():
            label, content = item_text(item)
            if label == "Codex":
                content = content or self.turn_output.get(ident, "")
            if content:
                label = {"You": "You said", "Codex": "ChatGPT said"}.get(label, label)
                rows.append((f"item:{ident}", label, content, None))
        if self.active_turn:
            steps = list(self.running_steps.values())
            status = "Running commands or tools" if steps else "Thinking"
            rows.append(("activity", status, "\n".join(steps) or "Codex is preparing a response.", None))
        else:
            status = "Codex ready" if self.thread else "Opening Codex"
        if self.turn_error:
            rows.append(("error", "Response failed", self.turn_error, None))
            status = "Response failed"
        for ident, (method, params, description) in self.server_requests.items():
            token = json.dumps(ident)
            choices = self.approval_options(method, params)
            if choices:
                approvals[token] = {"text": description, "choices": choices}
            rows.append((f"approval:{token}", "Confirmation needed", description, token if choices else None))
            status = "Codex needs your input"
        return {"kind": "snapshot", "thread": self.thread, "rows": rows, "approvals": approvals,
                "status": status}

    async def overlay_page(self, method, params):
        entries = []
        while True:
            page = await self.request(method, params)
            entries.extend(page.get("data", []))
            cursor = page.get("nextCursor")
            if not cursor:
                return entries
            params = {**params, "cursor": cursor}

    async def overlay_switch(self, action, value):
        if self.active_turn or self.server_requests:
            raise RuntimeError("Finish the current turn before changing chats.")
        if action == "close_chat":
            self.closed_chat = True
            return
        if action == "new_chat":
            cwd = self.thread_info.get("cwd", os.getcwd())
            result = await self.request("thread/start", {**self.launch_thread_options, "cwd": cwd})
        else:
            result = await self.request("thread/resume", {
                **self.launch_thread_options, "threadId": value, "excludeTurns": True,
            })
        thread = result["thread"]
        self.detached = True
        self.closed_chat = False
        self.thread = thread["id"]
        self.thread_info = thread
        self.last_prompt = self.last_reply = self.final_reply = ""
        self.items.clear()
        self.reset_progress()
        if action == "resume_chat":
            for item in await self.history(self.thread, all_pages=True):
                self.record(item)

    async def overlay_action(self, packet, send):
        action = packet["action"]
        value = packet.get("value")
        if action == "transcript_focus":
            self.overlay_reading = packet["reading"]
        elif action in {"space", "read"}:
            self.speak("Space" if action == "space" else packet["text"], True)
        elif action in {"new_chat", "close_chat", "resume_chat"}:
            await self.overlay_switch(action, value)
        elif action in {"models", "profiles", "chats"}:
            title, select, options = {
                "models": ("Choose ChatGPT model", "model", []),
                "profiles": ("Access layers", "profile", []),
                "chats": ("All chats", "resume_chat", []),
            }[action]
            if action == "models":
                for model in await self.overlay_page("model/list", {"includeHidden": False}):
                    options.append((model.get("displayName") or model["model"], model["model"]))
            elif action == "profiles":
                for profile in await self.overlay_page("permissionProfile/list", {}):
                    if profile["allowed"]:
                        options.append((profile.get("description") or profile["id"], profile["id"]))
            else:
                for archived in (False, True):
                    threads = await self.overlay_page("thread/list", {
                        "archived": archived, "sortKey": "updated_at",
                        "sourceKinds": ["cli", "vscode", "exec", "appServer"],
                    })
                    for thread in threads:
                        name = thread.get("name") or thread.get("preview") or thread["id"]
                        options.append((("Archived: " if archived else "") + name, thread["id"]))
            if not options:
                raise RuntimeError(f"{title}. No options are available.")
            await send({"kind": "choices", "title": title, "action": select, "options": options})
        elif action in {"profile", "model"}:
            if not self.thread or self.closed_chat:
                raise RuntimeError("Open a chat first.")
            field = "permissions" if action == "profile" else "model"
            await self.request("thread/settings/update", {"threadId": self.thread, field: value})
            self.speak(f"Selected {value}.", True)
        elif action == "approval":
            ident = json.loads(packet["token"])
            request = self.server_requests.get(ident)
            if not request or not self.writer:
                raise RuntimeError("This confirmation is no longer pending.")
            choice = packet["choice"]
            if choice not in [response for _, response in self.approval_options(*request[:2])]:
                raise RuntimeError("That approval choice is unavailable.")
            self.writer.write(json.dumps({"id": ident, "result": choice}).encode() + b"\n")
            await self.writer.drain()
            self.server_requests.pop(ident, None)
            self.approvals.pop(ident, None)
        elif action == "send":
            if not self.thread or self.closed_chat:
                raise RuntimeError("Open a chat first.")
            if self.active_turn or self.server_requests:
                raise RuntimeError("Wait for Codex to finish or answer its confirmation before sending.")
            text, files = packet["text"], packet["files"]
            input_text = text
            images = []
            paths = []
            for filename in files:
                path = Path(filename)
                if not path.is_file():
                    raise RuntimeError(f"File is unavailable. {path.name}")
                if path.suffix.lower() in ATTACH_IMAGES:
                    images.append({"type": "localImage", "path": str(path)})
                else:
                    paths.append(str(path))
            if paths:
                input_text += "\n\nLocal files for this request:\n" + "\n".join(json.dumps(p) for p in paths)
            inputs = [{"type": "text", "text": input_text or "Please inspect the attached files.",
                       "text_elements": []}, *images]
            self.reset_progress()
            self.active_turn = "pending"
            try:
                started = await self.request("turn/start", {"threadId": self.thread, "input": inputs})
                if self.active_turn == "pending":
                    self.active_turn = started["turn"]["id"]
            finally:
                if self.active_turn == "pending":
                    self.active_turn = None
            await send({"kind": "sent", "text": text, "files": files})

    async def run_overlay(self):
        process = await asyncio.create_subprocess_exec(
            sys.executable, str(Path(__file__).with_name("overlay.py")),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=1024 * 1024)

        async def send(data):
            process.stdin.write(json.dumps(data, ensure_ascii=False).encode() + b"\n")
            await process.stdin.drain()

        async def snapshots():
            previous = None
            while True:
                data = self.overlay_snapshot()
                if data != previous:
                    await send(data)
                    previous = data
                await asyncio.sleep(.15)

        updates = asyncio.create_task(snapshots())
        try:
            async for line in process.stdout:
                try:
                    await self.overlay_action(json.loads(line), send)
                except (ValueError, RuntimeError, TimeoutError, OSError) as error:
                    description = str(error) or "Codex did not respond in time."
                    self.speak(description, True)
                    await send({"kind": "error", "text": description})
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.overlay_reading = False
            updates.cancel()
            await asyncio.gather(updates, return_exceptions=True)
            if process.returncode is None:
                process.stdin.close()
                try:
                    await asyncio.wait_for(process.wait(), 2)
                except TimeoutError:
                    process.terminate()
                    await process.wait()

    async def proxy(self, websocket, server_options):
        if self.writer is not None:
            await websocket.close(code=1013, reason="Codex terminal already connected")
            return
        process, self.server = self.server or await start_server(self.binary, server_options), None
        self.writer = process.stdin

        async def terminal_to_server():
            async for frame in websocket:
                if isinstance(frame, bytes):
                    frame = frame.decode("utf-8")
                self.from_client(json.loads(frame))
                process.stdin.write(frame.encode() + b"\n")
                await process.stdin.drain()

        async def server_to_terminal():
            async for line in process.stdout:
                if self.from_server(json.loads(line)):
                    await websocket.send(line.decode().rstrip("\n"))

        tasks = [asyncio.create_task(terminal_to_server()), asyncio.create_task(server_to_terminal())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.writer = None
            await stop_server(process)


async def start_server(binary, options):
    return await asyncio.create_subprocess_exec(
        binary, "app-server", *options, "-c", "notify=[]",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        limit=32 * 1024 * 1024)


async def stop_server(process):
    if process.returncode is None:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 3)
        except TimeoutError:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 2)
            except TimeoutError:
                process.kill()
                await process.wait()


async def answers(process):
    """Returns when the server answers, or has ended.

    At its very first start it writes its databases, and waits for the disk
    some forty times. While an update keeps the disk busy, that takes longer
    than the terminal waits for its greeting (ten seconds), and Codex ended
    with "timed out waiting for initialize response". So the terminal comes
    after the server. A question before the greeting is refused ("Not
    initialized"). It changes nothing, and says that the server is there."""
    async def refused():
        async for line in process.stdout:
            if json.loads(line).get("id") == READY:
                return

    question = {"id": READY, "method": "thread/loaded/list", "params": {}}
    process.stdin.write(json.dumps(question).encode() + b"\n")
    waiting = asyncio.create_task(refused())
    try:
        if not (await asyncio.wait([waiting], timeout=STILL_STARTING))[0]:
            print("Codex is still starting. This takes a while when the computer is busy.", flush=True)
            await asyncio.wait([waiting], timeout=SERVER_LIMIT)
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


def write_all(fd, data):
    while data:
        data = data[os.write(fd, data):]


async def terminal(binary, args, access):
    options = server_options(args)
    access.server = await start_server(binary, options)
    try:
        await answers(access.server)
        return await joined_terminal(binary, args, access, options)
    finally:
        if access.server:
            await stop_server(access.server)


async def joined_terminal(binary, args, access, options):
    from websockets.asyncio.server import unix_serve

    loop = asyncio.get_running_loop()
    old_mode = termios.tcgetattr(0)
    with tempfile.TemporaryDirectory(prefix="sona-codex-") as directory:
        socket = str(Path(directory) / "rpc")
        async with unix_serve(lambda ws: access.proxy(ws, options), socket, max_size=32 * 1024 * 1024):
            size = fcntl.ioctl(1, termios.TIOCGWINSZ, bytes(8))
            pid, master = pty.fork()
            if pid == 0:
                fcntl.ioctl(1, termios.TIOCSWINSZ, size)
                os.execv(binary, [binary, "--remote", "unix://" + socket, *args])
            keys = Keys()
            finished = loop.create_future()
            timer = None

            def resize():
                fcntl.ioctl(master, termios.TIOCSWINSZ, fcntl.ioctl(1, termios.TIOCGWINSZ, bytes(8)))

            def process_input(data, flush=False):
                legacy = os.environ.get("SONA_CODEX_LEGACY_KEYS", "1") == "1"
                for item in keys.feed(data, legacy, flush, access.enabled):
                    if isinstance(item, int):
                        if access.enabled or item == 4:
                            access.keypress(item)
                        elif legacy and item <= 6:
                            write_all(master, b"!@#$%^"[item - 1:item])
                    else:
                        access.finish_shortcut()
                        write_all(master, item)

            def read_input():
                nonlocal timer
                data = os.read(0, 65536)
                if not data:
                    loop.remove_reader(0)
                    return
                if timer:
                    timer.cancel()
                process_input(data)
                if keys.pending and not keys.pasting:
                    timer = loop.call_later(.04, process_input, b"", True)

            def read_output():
                try:
                    data = os.read(master, 65536)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    data = b""
                if data:
                    write_all(1, data)
                elif not finished.done():
                    finished.set_result(None)

            xterm = os.environ.get("XTERM_VERSION", "").startswith("XTerm(")
            try:
                tty.setraw(0)
                if xterm:
                    write_all(1, b"\x1b[>4;2m")
                loop.add_reader(0, read_input)
                loop.add_reader(master, read_output)
                loop.add_signal_handler(signal.SIGWINCH, resize)
                if (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and os.environ.get(
                    "SONA_CODEX_OVERLAY", "1"
                ) != "0":
                    access.open_overlay()
                await finished
            finally:
                if timer:
                    timer.cancel()
                if access.shortcut_timer:
                    access.shortcut_timer.cancel()
                loop.remove_reader(0)
                loop.remove_reader(master)
                loop.remove_signal_handler(signal.SIGWINCH)
                if xterm:
                    write_all(1, b"\x1b[>4m")
                termios.tcsetattr(0, termios.TCSAFLUSH, old_mode)
                os.close(master)
                if access.overlay_task and not access.overlay_task.done():
                    access.overlay_task.cancel()
                    await asyncio.gather(access.overlay_task, return_exceptions=True)
                if access.dialog and not access.dialog.done():
                    access.dialog.cancel()
                    await asyncio.gather(access.dialog, return_exceptions=True)
            return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


def server_options(args):
    result = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in {"-c", "--config", "--enable", "--disable"} and index + 1 < len(args):
            result.extend(args[index:index + 2])
            index += 1
        elif arg.startswith(("--config=", "--enable=", "--disable=")) or arg == "--strict-config":
            result.append(arg)
        index += 1
    return result


def stock_mode(args):
    return (not os.isatty(0) or not os.isatty(1)
            or any(arg in {"--help", "-h", "--version", "-V", "--remote", "--cloud", "--oss",
                           "--profile", "-p", "agents", "--yolo", "--dangerously-bypass-approvals-and-sandbox"}
                   or arg.startswith(("--remote=", "--profile=")) for arg in args)
            or any(arg in COMMANDS for arg in args))


def main():
    binary = os.environ["SONA_CODEX_BIN"]
    args = sys.argv[1:]
    if stock_mode(args) or os.environ.get("SONA_CODEX_ACCESS") == "0":
        os.execv(binary, [binary, *args])
    try:
        return asyncio.run(terminal(binary, args, Access(binary)))
    except KeyboardInterrupt:       # while the server was still starting
        return 130
    except PermissionError as error:
        sys.exit(f"Sona Codex could not open its private socket: {error}. "
                 "Run from a regular Sona terminal or set SONA_CODEX_ACCESS=0 for standard Codex.")


if __name__ == "__main__":
    raise SystemExit(main())
