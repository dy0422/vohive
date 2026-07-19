#!/usr/bin/env python3
import os
import subprocess
import tempfile


class LocalTranscriber:
    def __init__(self, ffmpeg="", whisper_cli="", model="", language="auto", threads=2):
        self.ffmpeg = ffmpeg
        self.whisper_cli = whisper_cli
        self.model = model
        self.language = language or "auto"
        self.threads = max(1, int(threads or 2))

    @property
    def available(self):
        return all(
            value and os.path.exists(value)
            for value in (self.ffmpeg, self.whisper_cli, self.model)
        )

    def transcribe(self, content, filename="voicemail.bin"):
        if not self.available or not content:
            return ""
        suffix = os.path.splitext(filename)[1] or ".bin"
        with tempfile.TemporaryDirectory(prefix="vohive-vm-") as work:
            source = os.path.join(work, "source" + suffix)
            wav = os.path.join(work, "audio.wav")
            output = os.path.join(work, "result")
            with open(source, "wb") as fh:
                fh.write(content)
            subprocess.check_call(
                [
                    self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-i", source, "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", wav,
                ],
                timeout=60,
            )
            command = [
                self.whisper_cli, "-m", self.model, "-f", wav, "-otxt", "-of", output,
                "-t", str(self.threads), "-nt",
            ]
            command.extend(["-l", self.language])
            subprocess.check_call(
                command,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=180,
            )
            path = output + ".txt"
            if not os.path.exists(path):
                return ""
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                return " ".join(fh.read().strip().split())[:2500]
