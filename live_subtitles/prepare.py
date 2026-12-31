"""Download and verify the installer-selected Whisper configuration."""
import argparse
import time

import numpy as np

from .recognition import Recognizer
from .storage import RUNTIME, atomic_json, read_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, choices=("base", "small", "large-v3-turbo", "large-v2"))
    parser.add_argument("--device", required=True, choices=("cpu", "cuda"))
    parser.add_argument("--save", action="store_true", help="Save after verification with the app closed")
    args = parser.parse_args()
    engine = Recognizer(args.model, args.device, status=print)
    try:
        samples = np.zeros(32000, dtype=np.float32)
        engine.transcribe(samples, vad=False)
        start = time.monotonic()
        engine.transcribe(samples, vad=False)
        elapsed = time.monotonic() - start
    finally:
        engine.cancel()
    print(f"OK: {args.model} / {args.device}, 2s synthetic silence: {elapsed:.3f}s")
    if args.save:
        path = RUNTIME / "settings.json"
        settings = read_json(path, {})
        settings.update(whisper=args.model, compute="CPU" if args.device == "cpu" else "GPU (CUDA)")
        atomic_json(path, settings)
        print("Saved Whisper settings.")


if __name__ == "__main__":
    main()
