import asyncio
from collections import Counter
import ctypes
from datetime import datetime
import os
import queue
import re
import tempfile
import threading
import time
import edge_tts
import keyboard
import pyperclip

# Options: "en-US-AndrewNeural", "en-US-AriaNeural", "en-US-AvaNeural", "en-US-BrianNeural"
VOICE = "en-US-AndrewNeural"
HOTKEY = "ctrl+alt+s"
STOP_HOTKEY = "ctrl+alt+x"
KEYWORDS_FILE = "extracted_keywords.txt"

winmm = ctypes.windll.winmm
stop_event = threading.Event()
active_lock = threading.Lock()

STOPWORDS = {
    "a", "about", "above", "after", "again", "against", "all", "also", "am", "an",
    "and", "any", "are", "as", "at", "be", "because", "been", "before", "being",
    "below", "between", "both", "but", "by", "called", "can", "could", "did", "do",
    "does", "doing", "down", "during", "each", "few", "for", "from", "further",
    "had", "has", "have", "having", "he", "her", "here", "hers", "herself", "him",
    "himself", "his", "how", "i", "if", "in", "into", "is", "it", "its", "itself",
    "just", "me", "more", "most", "my", "myself", "no", "nor", "not", "now", "of",
    "off", "on", "once", "only", "or", "other", "our", "ours", "ourselves", "out",
    "over", "own", "same", "she", "should", "so", "some", "such", "than", "that",
    "the", "their", "theirs", "them", "themselves", "then", "there", "these",
    "they", "this", "those", "through", "to", "too", "under", "until", "up",
    "very", "was", "we", "were", "what", "when", "where", "which", "while", "who",
    "whom", "why", "will", "with", "would", "you", "your", "yours", "yourself",
    "yourselves", "etc", "using", "used", "use"
}


def mci_send(command):
    winmm.mciSendStringW(command, None, 0, None)


def extract_keywords(text, max_keywords=10):
    """Extracts important single keywords and two-word keyphrases from text."""
    # Find multi-word technical/concept phrases (e.g., "system programming", "computer hardware")
    clean_text = text.lower()
    words = re.findall(r"\b[a-z][a-z0-9\-]{2,}\b", clean_text)
    filtered_words = [w for w in words if w not in STOPWORDS]

    # Count single keyword frequency (preserving first-seen order on ties)
    word_counts = Counter(filtered_words)
    top_single = [word for word, _ in word_counts.most_common(max_keywords)]

    # Extract meaningful 2-word phrases where neither word is a stopword
    bigrams = []
    for i in range(len(words) - 1):
        w1, w2 = words[i], words[i + 1]
        if w1 not in STOPWORDS and w2 not in STOPWORDS and w1 != w2:
            phrase = f"{w1} {w2}"
            if phrase not in bigrams:
                bigrams.append(phrase)

    # Combine top keyphrases first, followed by top individual keywords
    combined = []
    for item in bigrams[:5] + top_single:
        if item not in combined:
            combined.append(item)

    return combined[:max_keywords]


def save_keywords_to_file(text, keywords, file_path=KEYWORDS_FILE):
    """Appends the extracted keywords and timestamp to a text file."""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    snippet = text.strip().replace("\n", " ")
    if len(snippet) > 80:
        snippet = snippet[:80] + "..."

    with open(file_path, "a", encoding="utf-8") as f:
        f.write(f"[{timestamp}]\n")
        f.write(f"Text: {snippet}\n")
        f.write(f"Keywords: {', '.join(keywords)}\n")
        f.write("-" * 50 + "\n")

    print(f"[Saved Keywords] -> {os.path.abspath(file_path)}")
    print(f"Keywords: {', '.join(keywords)}")


def split_into_chunks(text):
    """Splits text into sentences so the first sentence plays immediately."""
    chunks = re.split(r'(?<=[.!?])\s+', text.strip())
    return [c.strip() for c in chunks if c.strip()]


async def fetch_chunk_audio(text, output_path, semaphore):
    """Downloads a single sentence's audio while respecting concurrency limits."""
    async with semaphore:
        if stop_event.is_set():
            return None
        communicate = edge_tts.Communicate(text, VOICE)
        await communicate.save(output_path)
        return output_path


async def generate_all_chunks(chunks, temp_dir, ready_queue):
    """Fires off concurrent requests for all sentences and pushes completed files in order."""
    semaphore = asyncio.Semaphore(5)
    tasks = []

    for idx, chunk in enumerate(chunks):
        file_path = os.path.join(temp_dir, f"tts_chunk_{idx}.mp3")
        task = asyncio.create_task(fetch_chunk_audio(chunk, file_path, semaphore))
        tasks.append(task)

    for task in tasks:
        if stop_event.is_set():
            task.cancel()
            continue
        try:
            result_path = await task
            ready_queue.put(result_path)
        except Exception as e:
            print(f"TTS Error: {e}")
            ready_queue.put(None)

    ready_queue.put("DONE")


def play_audio_file(file_path, alias):
    """Plays a single MP3 chunk and monitors for interruption."""
    mci_send(f'close {alias}')
    mci_send(f'open "{file_path}" type mpegvideo alias {alias}')
    mci_send(f'play {alias}')

    status_buf = ctypes.create_unicode_buffer(128)
    while not stop_event.is_set():
        if keyboard.is_pressed(STOP_HOTKEY):
            stop_event.set()
            print("Stopped playback.")
            break
        winmm.mciSendStringW(f'status {alias} mode', status_buf, 128, None)
        if status_buf.value != 'playing':
            break
        time.sleep(0.05)

    mci_send(f'stop {alias}')
    mci_send(f'close {alias}')


def audio_player_worker(ready_queue):
    """Consumes audio files from the queue and plays them back-to-back."""
    chunk_index = 0
    while True:
        item = ready_queue.get()
        if item == "DONE":
            break
        if item is None or stop_event.is_set():
            if item and os.path.exists(item):
                os.remove(item)
            continue

        alias = f"tts_audio_{chunk_index}"
        play_audio_file(item, alias)

        if os.path.exists(item):
            try:
                os.remove(item)
            except OSError:
                pass
        chunk_index += 1


def process_tts_pipeline(text):
    """Coordinates parallel downloading, immediate playback, and post-audio keyword saving."""
    if not active_lock.acquire(blocking=False):
        print("Already reading! Press Ctrl+Alt+X to stop first.")
        return

    try:
        stop_event.clear()
        chunks = split_into_chunks(text)
        print(f"Reading ({VOICE}) in {len(chunks)} concurrent chunks: {text[:60]}...")

        ready_queue = queue.Queue()
        temp_dir = tempfile.gettempdir()

        player_thread = threading.Thread(
            target=audio_player_worker, args=(ready_queue,), daemon=True
        )
        player_thread.start()

        asyncio.run(generate_all_chunks(chunks, temp_dir, ready_queue))

        # Wait until audio playback completes
        player_thread.join()

        # Extract and save keywords once audio finishes
        keywords = extract_keywords(text)
        if keywords:
            save_keywords_to_file(text, keywords)

    finally:
        active_lock.release()


def read_highlighted_text():
    while keyboard.is_pressed('ctrl') or keyboard.is_pressed('alt') or keyboard.is_pressed('s'):
        time.sleep(0.03)

    previous_clipboard = pyperclip.paste()
    pyperclip.copy("")

    keyboard.send('ctrl+c')
    time.sleep(0.15)

    selected_text = pyperclip.paste()
    pyperclip.copy(previous_clipboard)

    if selected_text.strip():
        threading.Thread(
            target=process_tts_pipeline, args=(selected_text,), daemon=True
        ).start()
    else:
        print("No text was highlighted.")


keyboard.add_hotkey(HOTKEY, read_highlighted_text)

print(f"Ready! Highlight text and press [{HOTKEY.upper()}].")
print(f"Press [{STOP_HOTKEY.upper()}] to stop speaking, or [ESC] in terminal to quit.")

keyboard.wait('esc')
