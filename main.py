import time
import html

import threading
import re
import difflib

import pyaudio
import numpy as np
import requests

from faster_whisper import WhisperModel
from deep_translator import GoogleTranslator


# ============================================================
# SETTINGS
# ============================================================

RATE = 16000
CHANNELS = 1
CHUNK_SIZE = 1024

MODEL_SIZE = "small"
BEAM_SIZE = 5

# Set to False if you do not want possible proper-noun checks.
WIKIDATA_LOOKUPS = True


# ============================================================
# LOAD AI MODEL
# ============================================================

print("\nLoading Whisper AI...")
print("The first launch may download approximately 500 MB.\n")

model = WhisperModel(
    MODEL_SIZE,
    device="cpu",
    compute_type="int8"
)

print("Whisper AI loaded successfully!")


# ============================================================
# RECORD AUDIO
# ============================================================

def record_audio():
    audio = pyaudio.PyAudio()
    stream = None
    frames = []
    stop_event = threading.Event()
    recording_errors = []

    def wait_for_enter():
        input()
        stop_event.set()

    try:
        stream = audio.open(
            format=pyaudio.paInt16,
            channels=CHANNELS,
            rate=RATE,
            input=True,
            frames_per_buffer=CHUNK_SIZE
        )

        print("\n🎤 Microphone connected!")
        print("🔴 Recording... Speak naturally.")
        print("Press ENTER when you have finished speaking.\n")

        input_thread = threading.Thread(
            target=wait_for_enter,
            daemon=True
        )
        input_thread.start()

        while not stop_event.is_set():
            try:
                data = stream.read(
                    CHUNK_SIZE,
                    exception_on_overflow=False
                )
                frames.append(data)
            except Exception as error:
                recording_errors.append(str(error))
                stop_event.set()

        print("\n⏳ Recording stopped.")

    except Exception as error:
        recording_errors.append(str(error))

    finally:
        if stream is not None:
            try:
                stream.stop_stream()
                stream.close()
            except Exception:
                pass

        audio.terminate()

    if recording_errors:
        raise RuntimeError(recording_errors[0])

    if not frames:
        raise RuntimeError("No audio was recorded.")

    return b"".join(frames)


# ============================================================
# TRANSCRIBE THE COMPLETE RECORDING
# ============================================================

def transcribe_audio(audio_bytes):
    print("\n🧠 Transcribing your complete recording...")
    print("This may take a little while for longer recordings.\n")

    samples = np.frombuffer(audio_bytes, dtype=np.int16)

    if len(samples) < RATE // 2:
        raise RuntimeError("The recording is too short.")

    audio_float = samples.astype(np.float32) / 32768.0

    segments, info = model.transcribe(
        audio_float,
        beam_size=BEAM_SIZE,
        language=None,
        vad_filter=True,
        condition_on_previous_text=True
    )

    # Consume the segments generator and join the complete result.
    transcript = " ".join(
        segment.text.strip()
        for segment in segments
        if segment.text.strip()
    ).strip()

    return transcript, info


# ============================================================
# OPTIONAL PROPER-NOUN LOOKUP
# ============================================================

def extract_possible_names(text):
    pattern = (
        r"\b[A-Z][a-zA-ZÀ-ÿ0-9'-]*"
        r"(?:\s+[A-Z][a-zA-ZÀ-ÿ0-9'-]*){0,2}\b"
    )

    matches = re.findall(pattern, text)

    ignored = {
        "The", "This", "That", "There", "When", "Where",
        "What", "How", "And", "But", "For", "With",
        "Yes", "No", "I", "We", "He", "She", "They",
        "It", "Today", "Tomorrow", "Yesterday"
    }

    results = []

    for name in matches:
        if name.split()[0] not in ignored and name not in results:
            results.append(name)

    return results[:3]


def lookup_proper_nouns(text):
    if not WIKIDATA_LOOKUPS:
        return

    names = extract_possible_names(text)

    if not names:
        return

    print("\n🔎 Possible proper-noun checks:")

    for name in names:
        try:
            response = requests.get(
                "https://www.wikidata.org/w/api.php",
                params={
                    "action": "wbsearchentities",
                    "search": name,
                    "language": "en",
                    "format": "json",
                    "limit": 3
                },
                headers={
                    "User-Agent": "SpeechTranscriber/1.0"
                },
                timeout=5
            )

            response.raise_for_status()
            results = response.json().get("search", [])

            if not results:
                continue

            best = results[0]
            similarity = difflib.SequenceMatcher(
                None,
                name.lower(),
                best["label"].lower()
            ).ratio()

            if similarity >= 0.85:
                description = best.get(
                    "description",
                    "No description available"
                )
                print(f"  • {name} → {best['label']} ({description})")

                if best["label"].lower() != name.lower():
                    print("    Possible match only; transcript was not changed.")

        except Exception:
            print(f"  • Could not verify: {name}")


# ============================================================
# OPTIONAL ENGLISH TRANSLATION
# ============================================================


def split_text(text, max_length=4000):
    """Split long text into smaller, translatable chunks."""
    sentences = re.split(r'(?<=[.!?。！？])\s+', text.strip())

    chunks = []
    current = ""

    for sentence in sentences:
        while len(sentence) > max_length:
            if current:
                chunks.append(current)
                current = ""

            chunks.append(sentence[:max_length])
            sentence = sentence[max_length:]

        if len(current) + len(sentence) + 1 <= max_length:
            current = (current + " " + sentence).strip()
        else:
            if current:
                chunks.append(current)
            current = sentence

    if current:
        chunks.append(current)

    return chunks


def translate_to_english(text, source_language="auto"):
    if not text.strip():
        return ""

    print("\n🌐 Translating into English...")

    chunks = split_text(text)
    translated_chunks = []

    # Try Google Translate first.
    for index, chunk in enumerate(chunks):
        result = None

        # Try Whisper's detected language first.
        sources = []

        if source_language and source_language != "auto":
            sources.append(source_language)

        sources.append("auto")

        for source in sources:
            try:
                result = GoogleTranslator(
                    source=source,
                    target="en"
                ).translate(chunk)

                if result and result.strip():
                    break

            except Exception as error:
                print(
                    f"Google Translate attempt "
                    f"({source}) failed: {error}"
                )

        # Fallback to MyMemory if Google fails.
        if not result or not result.strip():
            try:
                print(
                    f"Trying backup translator for "
                    f"section {index + 1}..."
                )

                # MyMemory accepts shorter requests.
                backup_parts = [
                    chunk[i:i + 450]
                    for i in range(0, len(chunk), 450)
                ]

                backup_results = []

                for part in backup_parts:
                    response = requests.get(
                        "https://api.mymemory.translated.net/get",
                        params={
                            "q": part,
                            "langpair": f"{source_language}|en"
                            if source_language != "auto"
                            else "autodetect|en"
                        },
                        timeout=15
                    )

                    response.raise_for_status()
                    data = response.json()

                    if data.get("responseStatus") != 200:
                        raise RuntimeError(
                            data.get(
                                "responseDetails",
                                "Backup translation failed"
                            )
                        )

                    translated_part = data.get(
                        "responseData", {}
                    ).get("translatedText", "")

                    if not translated_part:
                        raise RuntimeError(
                            "Empty backup translation."
                        )

                    backup_results.append(
                        html.unescape(translated_part)
                    )

                result = " ".join(backup_results)

            except Exception as error:
                print(f"Backup translation failed: {error}")
                return "[Translation unavailable]"

        translated_chunks.append(result.strip())

        print(
            f"  Translated section {index + 1}/{len(chunks)}"
        )

        time.sleep(0.3)

    return " ".join(translated_chunks)


# ============================================================
# MAIN
# ============================================================

def main():
    print("=" * 65)
    print("              🎙️ AI SPEECH TRANSCRIBER")
    print("=" * 65)

    print("\nFeatures:")
    print("  • Records until you press ENTER")
    print("  • Transcribes only after recording has finished")
    print("  • Automatically detects the spoken language")
    print("  • Optional translation into English")
    print("  • Optional proper-noun lookup")
    print("\nNo live transcription, live translation, or waveform.")

    while True:
        choice = input(
            "\nWould you like an English translation too? (y/n): "
        ).strip().lower()

        if choice in ("y", "yes"):
            translate = True
            break
        if choice in ("n", "no"):
            translate = False
            break

        print("Please enter y or n.")

    try:
        audio_bytes = record_audio()
        transcript, info = transcribe_audio(audio_bytes)

        language_code = info.language
        language_probability = info.language_probability

        print("\n" + "=" * 65)
        print("                  TRANSCRIPTION RESULTS")
        print("=" * 65)

        print(f"\n🌍 Detected language: {language_code}")
        print(f"🎯 Detection confidence: {language_probability:.1%}")

        print("\n📝 ORIGINAL TRANSCRIPTION:\n")
        print(transcript or "No speech was recognized.")

        if transcript:
            lookup_proper_nouns(transcript)

        if translate and transcript:
            if language_code == "en":
                translated = transcript
                print("\n🇬🇧 The detected speech is already in English.")
            else:
                translated = translate_to_english(
                                                    transcript,
                                                    source_language=language_code
                                                    )

            print("\n🇬🇧 ENGLISH TRANSLATION:\n")
            print(translated)

        elif not translate:
            print("\nℹ️ English translation was skipped.")

        print("\n" + "=" * 65)
        print("✅ Finished!")

    except KeyboardInterrupt:
        print("\n\nRecording cancelled.")

    except Exception as error:
        print(f"\n❌ Error: {error}")


if __name__ == "__main__":
    main()
