"""Local environment checks. Never logs credentials or records system audio."""
import argparse
import json
import time
import threading

import numpy as np

from .audio import list_devices
from .recognition import Recognizer, enable_cuda_dlls


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--gpu-inference", action="store_true")
    parser.add_argument("--stop-check", action="store_true")
    args = parser.parse_args()
    enable_cuda_dlls()
    import ctranslate2
    devices, default = list_devices()
    print(json.dumps({"gpu_count": ctranslate2.get_cuda_device_count(), "default_loopback": default,
                      "loopbacks": [{k: d[k] for k in ("index", "name", "defaultSampleRate")} for d in devices]}, ensure_ascii=False))
    if args.gpu_inference or args.stop_check:
        recognizer = Recognizer(status=print)
        # Disable VAD so the GPU decoder is exercised even on synthetic silence.
        begin = time.monotonic()
        recognizer.transcribe(np.zeros(32000, np.float32), vad=False)
        print(json.dumps({"gpu_decoder_seconds": round(time.monotonic()-begin, 3),
                          "device": recognizer.device, "status": "passed"}))
        if args.stop_check:
            failure = []
            def inference():
                try:
                    recognizer.transcribe(np.zeros(12*16000, np.float32), vad=False)
                except Exception as exc:
                    failure.append(type(exc).__name__)
            worker = threading.Thread(target=inference)
            worker.start()
            time.sleep(.03)
            begin = time.monotonic()
            recognizer.cancel()
            worker.join(timeout=1)
            assert not recognizer.alive() and not worker.is_alive(), "Stop did not terminate inference"
            assert not failure, failure
            print(json.dumps({"stop_seconds": round(time.monotonic()-begin, 3), "status": "passed"}))
        else:
            recognizer.cancel()


if __name__ == "__main__":
    main()
