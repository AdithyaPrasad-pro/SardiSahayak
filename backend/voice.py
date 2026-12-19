"""Ears and mouth.

Ears:  Amazon Transcribe Streaming turns the caller's audio into text and
       automatically identifies the language (Hindi, English, Tamil, ...).
Mouth: Amazon Polly (Kajal, neural) speaks Hindi and Indian English.
       For other languages, Polly has no Indian voice yet, so we return the
       text and the browser's built-in voice reads it out.
"""
import asyncio
import base64
import os

import boto3
from amazon_transcribe.client import TranscribeStreamingClient
from amazon_transcribe.handlers import TranscriptResultStreamHandler

from common import REGION

polly = boto3.client("polly", region_name=REGION)

# Languages Transcribe should listen for (all support streaming in us-east-1).
LANG_OPTIONS = [x.strip() for x in os.environ.get(
    "LANG_OPTIONS", "hi-IN,en-IN,ta-IN,bn-IN,mr-IN,ml-IN,te-IN,kn-IN").split(",") if x.strip()]
PREFERRED = os.environ.get("PREFERRED_LANG", "hi-IN")
SAMPLE_RATE = 16000
POLLY_LANGS = {"hi-IN", "en-IN"}


class _Collector(TranscriptResultStreamHandler):
    def __init__(self, stream):
        super().__init__(stream)
        self.parts = []
        self.lang = None

    async def handle_transcript_event(self, event):
        for result in event.transcript.results:
            if result.is_partial:
                continue
            if result.alternatives:
                self.parts.append(result.alternatives[0].transcript)
            if getattr(result, "language_code", None):
                self.lang = result.language_code


async def _transcribe(pcm, lang):
    client = TranscribeStreamingClient(region=REGION)
    kwargs = dict(media_sample_rate_hz=SAMPLE_RATE, media_encoding="pcm")
    if lang and lang != "auto":
        kwargs["language_code"] = lang
    else:
        kwargs.update(language_code=None, identify_language=True,
                      language_options=LANG_OPTIONS, preferred_language=PREFERRED)
    stream = await client.start_stream_transcription(**kwargs)
    collector = _Collector(stream.output_stream)

    async def send():
        chunk = 3200  # 100 ms of 16 kHz 16-bit mono audio
        for i in range(0, len(pcm), chunk):
            await stream.input_stream.send_audio_event(audio_chunk=pcm[i:i + chunk])
            await asyncio.sleep(0.02)  # ~5x faster than real time
        await stream.input_stream.end_stream()

    await asyncio.gather(send(), collector.handle_events())
    text = " ".join(p for p in collector.parts if p).strip()
    return text, (lang if lang and lang != "auto" else collector.lang or PREFERRED)


def transcribe(pcm_bytes, lang="auto"):
    """Raw 16 kHz mono 16-bit PCM -> (text, language_code)."""
    return asyncio.run(_transcribe(pcm_bytes, lang))


def speak(text, lang):
    """Text -> base64 MP3, or None if Polly has no voice for this language."""
    if lang not in POLLY_LANGS or not text:
        return None
    res = polly.synthesize_speech(
        Text=text[:2500], OutputFormat="mp3", VoiceId="Kajal",
        Engine="neural", LanguageCode=lang)
    return base64.b64encode(res["AudioStream"].read()).decode("ascii")
