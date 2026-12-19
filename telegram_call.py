"""Telegram voice calls for live test calls (optional; needs .venv-telegram).

The assistant calls FROM a separate Telegram account (logged in once with `login`) TO an approved,
consenting test number. It speaks the caterer verification script with macOS text-to-speech; the
organizer types the answers in the UI. No audio is recorded: only the outgoing speech is streamed.

  .venv-telegram/bin/python telegram_call.py login    # you type the phone, login code and 2FA yourself
"""
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import threading
import wave

from ntgcalls import MediaSource
from pytgcalls import PyTgCalls
from pytgcalls.exceptions import CallBusy, CallDeclined, CallDiscarded, TimedOutAnswer
from pytgcalls.types import CallConfig
from pytgcalls.types.raw import AudioParameters, AudioStream, Stream
from telethon import TelegramClient, functions, types

import eventops as eo

SESSION = eo.DATA / "telegram_caller"          # Telethon session file (gitignored, holds login)
AUDIO = eo.DATA / "tts"
VOICE = os.environ.get("TTS_VOICE", "Rishi")   # macOS en_IN voice
RATE = 48000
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


def tts(text):
    """Speak text into raw 48 kHz mono s16le PCM (what ntgcalls reads from a FILE source)."""
    AUDIO.mkdir(parents=True, exist_ok=True)
    raw = AUDIO / (hashlib.sha1(f"{VOICE}:{text}".encode()).hexdigest()[:16] + ".pcm")
    if raw.exists():
        return raw
    wav = raw.with_suffix(".wav")
    subprocess.run(["say", "-v", VOICE, "-o", str(wav), "--file-format=WAVE",
                    f"--data-format=LEI16@{RATE}", text], check=True)
    with wave.open(str(wav)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (RATE, 1, 2)
        pcm = w.readframes(w.getnframes())
    wav.unlink()
    raw.write_bytes(b"\0" * RATE + pcm + b"\0" * RATE)  # 0.5 s of silence each side
    return raw


def stream_for(text):
    return Stream(microphone=AudioStream(MediaSource.FILE, str(tts(text)), AudioParameters(RATE, 1)))


class TelegramCaller:
    """One logged-in caller account, driven from the threaded HTTP server via its own event loop."""

    def __init__(self):
        self.api_id, self.api_hash = api_credentials()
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
                                      "`.venv-telegram/bin/python telegram_call.py login`")
            expected = eo.normalize_number(os.environ.get("TELEGRAM_CALLER_PHONE", "")).lstrip("+")
            me = await self.client.get_me()
            if expected and (me.phone or "") != expected:
                raise PermissionError("logged-in Telegram account is not TELEGRAM_CALLER_PHONE; "
                                      "re-run login with the caller number")
            self.caller_phone = "+" + (me.phone or "")
            self.calls = PyTgCalls(self.client)
            await self.calls.start()
        except BaseException:
            await self.client.disconnect()  # release the sqlite session so a retry can open it
            raise

    async def _resolve(self, number):
        # Adds the test number to the caller account's contacts so Telegram will resolve it.
        res = await self.client(functions.contacts.ImportContactsRequest([types.InputPhoneContact(
            client_id=0, phone=number, first_name="EventOps test", last_name="")]))
        if not res.users:
            raise LookupError("that number has no Telegram account, or its privacy settings hide it")
        return res.users[0].id

    async def _dial(self, number, intro):
        if number == self.caller_phone:
            raise PermissionError("the caller account cannot call itself")
        user_id = await self._resolve(number)
        try:
            await self.calls.play(user_id, stream_for(intro), CallConfig(timeout=RING_TIMEOUT))
        except TimedOutAnswer:
            return user_id, eo.NOT_REACHED, f"no answer within {RING_TIMEOUT}s"
        except CallDeclined:
            return user_id, eo.NOT_REACHED, "call was declined"
        except CallBusy:
            return user_id, eo.NOT_REACHED, "line busy"
        except CallDiscarded:
            return user_id, eo.NOT_REACHED, "call dropped before connecting"
        return user_id, "IN_PROGRESS", None

    def dial(self, number, intro):
        """Ring the number and play the intro once answered. Returns (user_id, status, detail)."""
        return self._run(self._dial(number, intro), RING_TIMEOUT + 30)

    async def _say(self, user_id, text):
        # play() on a chat with no active call would ring the number again; refuse instead.
        if user_id not in await self.calls.calls:
            raise ConnectionError("the call has ended")
        await self.calls.play(user_id, stream_for(text))

    def say(self, user_id, text):
        self._run(self._say(user_id, text), 30)

    def hang_up(self, user_id):
        try:
            self._run(self.calls.leave_call(user_id), 15)
        except Exception:  # already ended by the other side
            pass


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
