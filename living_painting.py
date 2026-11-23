import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
AUTO_INSTALL_DEPS = False

if AUTO_INSTALL_DEPS:
    req_path = os.path.join(HERE, "requirements.txt")
    if os.path.exists(req_path):
        subprocess.run(
            [
                sys.executable, "-m", "pip", "install", "-q",
                "--disable-pip-version-check", "-r", req_path
            ],
            check=True
        )

import cv2
import numpy as np
import onnxruntime


# ---------------- SETTINGS ----------------

HALF = (320, 240)
PAINT_SIZE = 180
MATTE_SIZE = 224  # Multiple of 32

FONT = cv2.FONT_HERSHEY_SIMPLEX
WHITE = (255, 255, 255)

TARGET_FPS = 50
AI_INTERVAL = 0.12

# Temporal smoothing (0.0 = instant, higher = smoother)
MATTE_SMOOTH = 0.25
PAINT_SMOOTH = 0.25

# Display & runtime toggles
FULLSCREEN_RESULT = True   # True = full frame result, False = side-by-side split
FROZEN = False
SAVE_SIZE = (640, 480)


# ---------------- MODELS & ONNX SETUP ----------------

PAINTINGS = np.load(os.path.join(HERE, "style_vectors.npz"))

STYLES = (
    ["candy", "mosaic", "udnie", "rain-princess"]
    + list(PAINTINGS.files)
    + ["rules filter (no AI)"]
)

options = onnxruntime.SessionOptions()
options.intra_op_num_threads = 1
options.inter_op_num_threads = 1
options.execution_mode = onnxruntime.ExecutionMode.ORT_SEQUENTIAL
options.add_session_config_entry("session.intra_op.allow_spinning", "0")
options.graph_optimization_level = (
    onnxruntime.GraphOptimizationLevel.ORT_ENABLE_ALL
)

painters = [
    onnxruntime.InferenceSession(
        os.path.join(HERE, name + "_style.onnx"),
        options,
        providers=["CPUExecutionProvider"]
    )
    for name in STYLES[:4]
]

any_style = onnxruntime.InferenceSession(
    os.path.join(HERE, "any_style_transfer.onnx"),
    options,
    providers=["CPUExecutionProvider"]
)

cutter = onnxruntime.InferenceSession(
    os.path.join(HERE, "modnet.onnx"),
    options,
    providers=["CPUExecutionProvider"]
)

ANY_STYLE_CONTENT_NAME = any_style.get_inputs()[0].name
ANY_STYLE_VECTOR_NAME = any_style.get_inputs()[1].name
CUTTER_INPUT_NAME = cutter.get_inputs()[0].name
PAINTER_INPUT_NAMES = [p.get_inputs()[0].name for p in painters]


# ---------------- SHARED STATE ----------------

shared = {
    "source": None,
    "source_id": 0,

    "painted": None,
    "matte": None,

    "painted_id": -1,
    "matte_id": -1,

    "style": 0,
    "running": True,

    "paint_count": 0,
    "matte_count": 0,
}

lock = threading.Lock()


# ---------------- PAINTING ----------------

def paint(picture, style):
    style_name = STYLES[style]

    if style_name in PAINTINGS.files:
        x = (
            cv2.cvtColor(picture, cv2.COLOR_BGR2RGB)
            .astype(np.float32)[None] * (1.0 / 255.0)
        )

        y = any_style.run(
            None,
            {
                ANY_STYLE_CONTENT_NAME: x,
                ANY_STYLE_VECTOR_NAME: PAINTINGS[style_name]
            }
        )[0][0]

        result = cv2.cvtColor(
            (np.clip(y, 0.0, 1.0) * 255.0).astype(np.uint8),
            cv2.COLOR_RGB2BGR
        )

        if result.shape[1] != HALF[0] or result.shape[0] != HALF[1]:
            result = cv2.resize(result, HALF, interpolation=cv2.INTER_CUBIC)

        return result

    if style == len(STYLES) - 1:
        gray = cv2.cvtColor(picture, cv2.COLOR_BGR2GRAY)

        edges = cv2.adaptiveThreshold(
            cv2.medianBlur(gray, 5),
            255,
            cv2.ADAPTIVE_THRESH_MEAN_C,
            cv2.THRESH_BINARY,
            9,
            4
        )

        smooth = cv2.bilateralFilter(picture, 7, 60, 60)
        return cv2.bitwise_and(smooth, smooth, mask=edges)

    target_w = round(HALF[0] * PAINT_SIZE / HALF[1] / 4) * 4
    small = cv2.resize(
        picture,
        (target_w, PAINT_SIZE),
        interpolation=cv2.INTER_AREA
    )

    x = (
        cv2.cvtColor(small, cv2.COLOR_BGR2RGB)
        .astype(np.float32)
        .transpose(2, 0, 1)[None]
    )

    y = painters[style].run(
        None,
        {PAINTER_INPUT_NAMES[style]: x}
    )[0][0]

    result = cv2.cvtColor(
        np.clip(y, 0, 255).astype(np.uint8).transpose(1, 2, 0),
        cv2.COLOR_RGB2BGR
    )

    return cv2.resize(result, HALF, interpolation=cv2.INTER_CUBIC)


# ---------------- BACKGROUND REMOVAL ----------------

def cut_out(picture, size=MATTE_SIZE):
    target_w = round(HALF[0] * size / HALF[1] / 32) * 32
    small = cv2.resize(
        picture,
        (target_w, size),
        interpolation=cv2.INTER_AREA
    )

    x = (
        cv2.cvtColor(small, cv2.COLOR_BGR2RGB)
        .astype(np.float32) * (1.0 / 127.5) - 1.0
    ).transpose(2, 0, 1)[None]

    result = cutter.run(
        None,
        {CUTTER_INPUT_NAME: x}
    )[0][0, 0]

    return np.clip(
        cv2.resize(result, HALF, interpolation=cv2.INTER_LINEAR),
        0.0,
        1.0
    ).astype(np.float32)


# ---------------- AI WORKERS ----------------

def painting_worker():
    last_id = -1
    previous = None

    while True:
        with lock:
            if not shared["running"]:
                break
            source = shared["source"]
            source_id = shared["source_id"]
            style = shared["style"]

        if source is None or source_id == last_id:
            time.sleep(0.002)
            continue

        last_id = source_id

        try:
            result = paint(source, style)

            if (
                PAINT_SMOOTH > 0
                and previous is not None
                and previous.shape == result.shape
            ):
                result = cv2.addWeighted(
                    previous,
                    1.0 - PAINT_SMOOTH,
                    result,
                    PAINT_SMOOTH,
                    0
                )

            previous = result

            with lock:
                shared["painted"] = result
                shared["painted_id"] = source_id
                shared["paint_count"] += 1

        except Exception as e:
            print("Painting error:", e)


def matte_worker():
    last_id = -1
    previous = None

    while True:
        with lock:
            if not shared["running"]:
                break
            source = shared["source"]
            source_id = shared["source_id"]

        if source is None or source_id == last_id:
            time.sleep(0.002)
            continue

        last_id = source_id

        try:
            result = cut_out(source)

            if MATTE_SMOOTH > 0 and previous is not None:
                result = (
                    previous * (1.0 - MATTE_SMOOTH)
                    + result * MATTE_SMOOTH
                ).astype(np.float32)

            previous = result

            with lock:
                shared["matte"] = result
                shared["matte_id"] = source_id
                shared["matte_count"] += 1

        except Exception as e:
            print("Matte error:", e)


workers = [
    threading.Thread(target=painting_worker, daemon=True),
    threading.Thread(target=matte_worker, daemon=True),
]

for worker in workers:
    worker.start()


# ---------------- CAMERA ----------------

video = cv2.VideoCapture(0)
video.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
video.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
video.set(cv2.CAP_PROP_FPS, TARGET_FPS)
video.set(cv2.CAP_PROP_BUFFERSIZE, 1)

if not video.isOpened():
    with lock:
        shared["running"] = False
    raise RuntimeError("Could not open camera")


# ---------------- MAIN LOOP ----------------

frames = 0
counted_at = time.monotonic()

camera_rate = 0.0
paint_rate = 0
matte_rate = 0

message = ""
message_until = 0.0
last_ai_update = 0.0
display_frame = None

try:
    while True:
        loop_start = time.perf_counter()

        ok, frame = video.read()
        if not ok:
            break

        picture = cv2.resize(
            cv2.flip(frame, 1),
            HALF,
            interpolation=cv2.INTER_AREA
        )

        now = time.monotonic()

        with lock:
            if not FROZEN and (now - last_ai_update) >= AI_INTERVAL:
                shared["source"] = picture.copy()
                shared["source_id"] += 1
                last_ai_update = now

            painted = shared["painted"]
            matte = shared["matte"]
            style = shared["style"]

        if painted is not None and matte is not None:
            alpha = matte[:, :, None]
            comp = (
                picture.astype(np.float32) * alpha
                + painted.astype(np.float32) * (1.0 - alpha)
            )
            display_frame = np.clip(comp, 0, 255).astype(np.uint8)
        elif display_frame is None:
            display_frame = picture.copy()

        # ---------------- DISPLAY MODES ----------------

        if FULLSCREEN_RESULT:
            view = cv2.resize(
                display_frame,
                (640, 480),
                interpolation=cv2.INTER_CUBIC
            )
        else:
            left = cv2.resize(picture, (320, 480), interpolation=cv2.INTER_CUBIC)
            right = cv2.resize(display_frame, (320, 480), interpolation=cv2.INTER_CUBIC)
            view = np.hstack([left, right])

        frames += 1

        # ---------------- FPS COUNTER ----------------

        if (now - counted_at) >= 1.0:
            with lock:
                paint_rate = shared["paint_count"]
                matte_rate = shared["matte_count"]
                shared["paint_count"] = 0
                shared["matte_count"] = 0

            camera_rate = frames / (now - counted_at)
            frames = 0
            counted_at = now

        # ---------------- OVERLAY TEXT ----------------

        cv2.putText(
            view,
            f"Camera: {camera_rate:.0f} FPS",
            (10, 25),
            FONT,
            0.6,
            WHITE,
            2
        )

        cv2.putText(
            view,
            f"Painting: {paint_rate} | Cut-out: {matte_rate}",
            (10, 50),
            FONT,
            0.55,
            WHITE,
            2
        )

        cv2.putText(
            view,
            STYLES[style],
            (10, 75),
            FONT,
            0.6,
            WHITE,
            2
        )

        if FROZEN:
            cv2.putText(
                view,
                "FROZEN",
                (10, 100),
                FONT,
                0.6,
                (0, 255, 255),
                2
            )

        help_text = (
            message
            if now < message_until
            else "[ / ] style | F freeze | V view | S save | Q quit"
        )

        cv2.putText(
            view,
            help_text,
            (10, view.shape[0] - 15),
            FONT,
            0.45,
            WHITE,
            1
        )

        cv2.imshow("Living Painting", view)

        # ---------------- CONTROLS ----------------

        key = cv2.waitKey(1) & 0xFF
        if key == 255:
            key = -1

        if key in (ord("q"), 27):
            break

        if ord("1") <= key <= ord("9"):
            with lock:
                shared["style"] = min(key - ord("1"), len(STYLES) - 1)

        elif key == ord("0"):
            with lock:
                shared["style"] = len(STYLES) - 1

        elif key in (ord("["), ord("]")):
            with lock:
                delta = 1 if key == ord("]") else -1
                shared["style"] = (shared["style"] + delta) % len(STYLES)

        elif key == ord("f"):
            FROZEN = not FROZEN
            message = "Painting frozen" if FROZEN else "Painting resumed"
            message_until = now + 2.0
            if not FROZEN:
                last_ai_update = 0.0

        elif key == ord("v"):
            FULLSCREEN_RESULT = not FULLSCREEN_RESULT
            message = (
                "Final result view"
                if FULLSCREEN_RESULT
                else "Split-screen view"
            )
            message_until = now + 2.0

        elif key == ord("s"):
            name = time.strftime("painting_%H%M%S.jpg")
            save_frame = cv2.resize(
                display_frame,
                SAVE_SIZE,
                interpolation=cv2.INTER_LANCZOS4
            )
            cv2.imwrite(os.path.join(HERE, name), save_frame)
            message = "Saved " + name
            message_until = now + 2.0

        elapsed = time.perf_counter() - loop_start
        remaining = (1.0 / TARGET_FPS) - elapsed
        if remaining > 0:
            time.sleep(remaining)

finally:
    with lock:
        shared["running"] = False

    for worker in workers:
        worker.join()

    video.release()
    cv2.destroyAllWindows()
    PAINTINGS.close()