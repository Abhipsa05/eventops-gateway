"""Telegram voice calls driven by the Gemini Live caterer-verification agent (needs .venv-telegram).

The caller account (logged in once with send-code/sign-in) rings ONE approved, consenting test number.
Caller audio goes frame by frame to the agent (voice_agent.py); the agent's speech is streamed back into
the call. Audio is processed live in memory and never written to disk.

  .venv-telegram/bin/python telegram_call.py send-code +91...   then   ... sign-in <CODE>
"""
import asyncio
import audioop  # ponytail: removed in Python 3.13; this venv is 3.11. Swap for numpy/soxr resampling later.
import json
import os
import subprocess
import sys
import threading
import time

from ntgcalls import MediaSource
from pytgcalls import PyTgCalls, filters
from pytgcalls.exceptions import CallBusy, CallDeclined, CallDiscarded, TimedOutAnswer
from pytgcalls.types import CallConfig, ChatUpdate, Device, Direction, RecordStream
from pytgcalls.types.raw import AudioParameters, AudioStream, Stream
from telethon import TelegramClient, functions, types

import eventops as eo
import voice_agent

SESSION = eo.DATA / "telegram_caller"          # Telethon session file (gitignored, holds login)
RATE = 48000                                   # call audio, both directions
CHUNK = RATE // 100 * 2                        # 10 ms of 16-bit mono
RING_TIMEOUT = int(os.environ.get("TELEGRAM_RING_TIMEOUT", "45"))


def _keychain(service):
    # macOS keychain fallback so credentials never sit in files or shell history.
    r = subprocess.run(["security", "find-generic-password", "-a", "eventops", "-s", service, "-w"],
                       capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def api_credentials():
    api_id = os.environ.get("TELEGRAM_API_ID") or _keychain("eventops-telegram-api-id")
    api_hash = os.environ.get("TELEGRAM_API_HASH") or _keychain("eventops-telegram-api-hash")
    try:
        return int(api_id), api_hash.strip()
    except (TypeError, ValueError, AttributeError):
        raise PermissionError("set TELEGRAM_API_ID and TELEGRAM_API_HASH (from my.telegram.org, caller account)")


class TelegramCaller:
    """One logged-in caller account, driven from the threaded HTTP server via its own event loop."""

    def __init__(self):
        self.api_id, self.api_hash = api_credentials()
        self.active = {}  # user_id -> per-call state (agent, resampler state, ended flag)
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        try:
            self._run(self._start(), 60)
        except BaseException:
            self.loop.call_soon_threadsafe(self.loop.stop)
            raise

    def _run(self, coro, timeout):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    async def _start(self):
        self.client = TelegramClient(str(SESSION), self.api_id, self.api_hash)
        await self.client.connect()
        try:
            if not await self.client.is_user_authorized():
                raise PermissionError("Telegram caller is not logged in: run "
                                      "`.venv-telegram/bin/python telegram_call.py send-code +91...`")
            expected = eo.normalize_number(os.environ.get("TELEGRAM_CALLER_PHONE", "")).lstrip("+")
            me = await self.client.get_me()
            if expected and (me.phone or "") != expected:
                raise PermissionError("logged-in Telegram account is not TELEGRAM_CALLER_PHONE; "
                                      "re-run login with the caller number")
            self.caller_phone = "+" + (me.phone or "")
            self.calls = PyTgCalls(self.client)
            self.calls.add_handler(self._on_frames, filters.stream_frame(Direction.INCOMING))
            self.calls.add_handler(self._on_discard, filters.chat_update(ChatUpdate.Status.DISCARDED_CALL))
            await self.calls.start()
        except BaseException:
            await self.client.disconnect()  # release the sqlite session so a retry can open it
            raise

    async def _on_frames(self, _, update):
        c = self.active.get(update.chat_id)
        if not c or c["ended"]:
            return
        for f in update.frames:
            pcm, c["rs_in"] = audioop.ratecv(f.frame, 2, 1, RATE, voice_agent.IN_RATE, c["rs_in"])
            await c["agent"].feed(pcm)

    async def _on_discard(self, _, update):
        c = self.active.get(update.chat_id)
        if c and not c["ended"]:
            c["ended"], c["detail"] = True, c["detail"] or "caterer hung up"

    async def _resolve(self, number):
        # Adds the test number to the caller account's contacts so Telegram will resolve it.
        res = await self.client(functions.contacts.ImportContactsRequest([types.InputPhoneContact(
            client_id=0, phone=number, first_name="EventOps test", last_name="")]))
        if not res.users:
            raise LookupError("that number has no Telegram account, or its privacy settings hide it")
        return res.users[0].id

    async def _agent_call(self, number, event, live, vendor=None):
        if number == self.caller_phone:
            raise PermissionError("the caller account cannot call itself")
        user_id = await self._resolve(number)
        out = bytearray()
        c = {"ended": False, "detail": None, "rs_in": None, "rs_out": None, "out": out}

        def on_audio(pcm24k):
            pcm, c["rs_out"] = audioop.ratecv(pcm24k, 2, 1, voice_agent.OUT_RATE, RATE, c["rs_out"])
            out.extend(pcm)

        agent = voice_agent.CallAgent(event, on_audio=on_audio, on_clear=out.clear, vendor=vendor)
        c["agent"] = agent
        live.update(status="RINGING", transcript=agent.transcript, answers=agent.answers)
        mic = Stream(microphone=AudioStream(MediaSource.EXTERNAL, "", AudioParameters(RATE, 1)))
        try:
            await self.calls.play(user_id, mic, CallConfig(timeout=RING_TIMEOUT))
        except (TimedOutAnswer, CallDeclined, CallBusy, CallDiscarded) as e:
            detail = {"TimedOutAnswer": f"no answer within {RING_TIMEOUT}s", "CallDeclined": "call was declined",
                      "CallBusy": "line busy"}.get(type(e).__name__, "call dropped before connecting")
            return {"outcome": eo.NOT_REACHED, "detail": detail, "answers": {},
                    "transcript": [{"speaker": "system", "text": detail}]}

        self.active[user_id] = c
        live["status"] = "IN_CALL"
        agent_task = asyncio.create_task(agent.run())
        try:
            await self.calls.record(user_id, RecordStream(audio=True, audio_parameters=AudioParameters(RATE, 1)))
            await self._pump(user_id, c, agent, agent_task, live)
        finally:
            c["ended"] = True
            self.active.pop(user_id, None)
            agent_task.cancel()
            try:
                await self.calls.leave_call(user_id)
            except Exception:  # already ended by the other side
                pass
        outcome = {"COMPLETED": eo.COMPLETED, "DECLINED": eo.DECLINED}.get(agent.outcome, eo.NOT_REACHED)
        if agent.outcome is None and agent.answers:
            outcome = eo.COMPLETED  # hung up early, but partial answers are still worth keeping
        detail = agent.summary or c["detail"]
        if agent.outcome == "CALLBACK":
            detail = f"callback requested: {agent.summary or ''}".strip()
        return {"outcome": outcome, "detail": detail, "answers": dict(agent.answers),
                "transcript": list(agent.transcript)}

    async def _pump(self, user_id, c, agent, agent_task, live):
        """Feed the agent's speech into the call in 10 ms frames, silence when it is quiet."""
        silence = b"\0" * CHUNK
        started, next_t, ended_at = time.monotonic(), time.monotonic(), None
        while not c["ended"]:
            if agent_task.done():
                exc = agent_task.exception()
                c["detail"] = f"agent stopped: {type(exc).__name__}: {exc}" if exc else c["detail"]
                break
            if live.get("hangup"):
                c["detail"] = c["detail"] or "organizer hung up"
                break
            if time.monotonic() - started > voice_agent.MAX_CALL_SECONDS:
                c["detail"] = "call time limit reached"
                break
            buf = c["out"]
            frame = bytes(buf[:CHUNK]) if len(buf) >= CHUNK else silence
            del buf[:CHUNK]
            try:
                await self.calls.send_frame(user_id, Device.MICROPHONE, frame)
            except Exception as e:  # NotInCallError once the line drops
                c["detail"] = c["detail"] or f"call ended ({type(e).__name__})"
                break
            if agent.end_requested and not buf and agent.turn_complete:
                ended_at = ended_at or time.monotonic()
                if time.monotonic() - ended_at > 0.8:  # let the goodbye finish playing
                    break
            next_t += 0.01
            await asyncio.sleep(max(0.0, next_t - time.monotonic()))

    def agent_call(self, number, event, live, vendor=None):
        """Ring, let the agent hold the conversation, return outcome/answers/transcript when it ends."""
        return self._run(self._agent_call(number, event, live, vendor), RING_TIMEOUT + voice_agent.MAX_CALL_SECONDS + 60)


CODE_HASH = eo.DATA / "telegram_login.json"


def send_code(phone):
    """Step 1 of a non-interactive login: Telegram sends a login code to the caller's Telegram app."""
    import telethon.sync  # noqa: F401  CLI only: makes client calls blocking
    api_id, api_hash = api_credentials()
    eo.DATA.mkdir(parents=True, exist_ok=True)
    phone = eo.normalize_number(phone)
    client = TelegramClient(str(SESSION), api_id, api_hash)
    client.connect()
    sent = client.send_code_request(phone)
    CODE_HASH.write_text(json.dumps({"phone": phone, "hash": sent.phone_code_hash}))
    client.disconnect()
    print(f"Login code sent to the Telegram app for {phone[:5]}…{phone[-3:]}. Now run:  "
          ".venv-telegram/bin/python telegram_call.py sign-in <CODE>")


def sign_in(code):
    """Step 2: you type the code. If 2FA is on, you are prompted for the password (not echoed)."""
    import telethon.sync  # noqa: F401  CLI only: makes client calls blocking
    import getpass
    from telethon.errors import SessionPasswordNeededError
    api_id, api_hash = api_credentials()
    pending = json.loads(CODE_HASH.read_text())
    client = TelegramClient(str(SESSION), api_id, api_hash)
    client.connect()
    try:
        client.sign_in(pending["phone"], code.strip(), phone_code_hash=pending["hash"])
    except SessionPasswordNeededError:
        client.sign_in(password=getpass.getpass("Telegram 2FA password: "))
    me = client.get_me()
    CODE_HASH.unlink()
    print(f"Logged in as +{me.phone[:4]}…{me.phone[-3:]}. Session saved to {SESSION}.session")
    client.disconnect()


def login():
    api_id, api_hash = api_credentials()
    eo.DATA.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(SESSION), api_id, api_hash)
    client.start()  # prompts in this terminal for phone, login code and 2FA password
    me = client.loop.run_until_complete(client.get_me())
    print(f"Logged in as caller account id {me.id}. Session saved to {SESSION}.session")
    client.disconnect()


if __name__ == "__main__":
    if sys.argv[1:] == ["login"]:
        login()
    elif len(sys.argv) == 3 and sys.argv[1] == "send-code":
        send_code(sys.argv[2])
    elif len(sys.argv) == 3 and sys.argv[1] == "sign-in":
        sign_in(sys.argv[2])
    else:
        print(__doc__)
