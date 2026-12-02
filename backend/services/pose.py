"""Pose estimation service backed by RTMPose ONNX (HalPE26 layout).

Drop-in replacement for the MediaPipe-based service: exposes the same
``get_pose_landmarks`` / ``draw_landmarks_on_image`` interface so
``main.py`` and ``analysis.py`` are unchanged.

RTMPose outputs 26 HalPE26 keypoints (COCO-compatible for the first 17).
Leg keypoints are mapped onto the slot indices ``analysis`` expects
(MediaPipe convention): right leg 24/26/28/30/32, left leg 23/25/27/29/31.

Models are the official OpenMMLab ONNX SDK exports mirrored on Hugging
Face (Tau-J/RTMPose); fetch them with ``scripts/download_models.sh``.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np

from .detector import PersonDetector
from .rtmpose import RTMPose

MODEL_DIR = Path(
    os.getenv("AGOS_MODEL_DIR",
              Path(__file__).resolve().parent.parent / "models"))

SLOT_RIGHT_HIP = 24
SLOT_RIGHT_KNEE = 26
SLOT_RIGHT_ANKLE = 28
SLOT_RIGHT_HEEL = 30
SLOT_RIGHT_FOOT = 32

SLOT_LEFT_HIP = 23
SLOT_LEFT_KNEE = 25
SLOT_LEFT_ANKLE = 27
SLOT_LEFT_HEEL = 29
SLOT_LEFT_FOOT = 31

HALPE_RIGHT_HIP = 12
HALPE_RIGHT_KNEE = 14
HALPE_RIGHT_ANKLE = 16
HALPE_RIGHT_HEEL = 25
HALPE_RIGHT_BIG_TOE = 21

HALPE_LEFT_HIP = 11
HALPE_LEFT_KNEE = 13
HALPE_LEFT_ANKLE = 15
HALPE_LEFT_HEEL = 24
HALPE_LEFT_BIG_TOE = 20

_SLOT_TO_HALPE = {
    SLOT_RIGHT_HIP: HALPE_RIGHT_HIP,
    SLOT_RIGHT_KNEE: HALPE_RIGHT_KNEE,
    SLOT_RIGHT_ANKLE: HALPE_RIGHT_ANKLE,
    SLOT_RIGHT_HEEL: HALPE_RIGHT_HEEL,
    SLOT_RIGHT_FOOT: HALPE_RIGHT_BIG_TOE,
    SLOT_LEFT_HIP: HALPE_LEFT_HIP,
    SLOT_LEFT_KNEE: HALPE_LEFT_KNEE,
    SLOT_LEFT_ANKLE: HALPE_LEFT_ANKLE,
    SLOT_LEFT_HEEL: HALPE_LEFT_HEEL,
    SLOT_LEFT_FOOT: HALPE_LEFT_BIG_TOE,
}

# skeleton edges (HalPE26 / COCO ids) used for the overlay
_SKELETON = [
    (15, 13), (13, 11), (16, 14), (14, 12), (11, 12), (5, 11), (6, 12),
    (5, 6), (5, 7), (6, 8), (7, 9), (8, 10), (1, 2), (0, 1), (0, 2),
    (1, 3), (2, 4), (17, 0), (18, 17), (20, 24), (21, 25),
]

MIN_KEYPOINT_CONFIDENCE = 0.5

# Leg chains (HalPE26 ids): hip, knee, ankle, heel, big toe.
_LEFT_CHAIN = (HALPE_LEFT_HIP, HALPE_LEFT_KNEE, HALPE_LEFT_ANKLE,
               HALPE_LEFT_HEEL, HALPE_LEFT_BIG_TOE)
_RIGHT_CHAIN = (HALPE_RIGHT_HIP, HALPE_RIGHT_KNEE, HALPE_RIGHT_ANKLE,
                HALPE_RIGHT_HEEL, HALPE_RIGHT_BIG_TOE)
# Largest plausible foot segments as a fraction of the same leg's shank
# (knee to ankle). On correctly detected sprint frames ankle-to-heel is
# about 0.1-0.3 and heel-to-toe about 0.1-0.6 of the shank; a heel or toe
# the model has misplaced (blur, the other leg, the background) is usually
# far longer.
MAX_ANKLE_HEEL_RATIO = 0.5
MAX_HEEL_TOE_RATIO = 0.9


def drop_implausible_feet(keypoints: np.ndarray, scores: np.ndarray):
    """Zero the heel and toe confidence of a foot with impossible proportions.

    The ankle angle of that leg is then reported as unclear instead of
    being measured from misplaced points; hip and knee are unaffected.
    Returns ``(scores, dropped)`` where ``dropped`` lists the sides
    ("left"/"right") whose foot was discarded.
    """
    scores = scores.copy()
    dropped = []
    for side, (_, knee, ankle, heel, toe) in (
        ("left", _LEFT_CHAIN), ("right", _RIGHT_CHAIN)
    ):
        shank = np.linalg.norm(keypoints[ankle] - keypoints[knee])
        if shank < 1e-6:
            continue
        ankle_heel = np.linalg.norm(keypoints[heel] - keypoints[ankle]) / shank
        heel_toe = np.linalg.norm(keypoints[toe] - keypoints[heel]) / shank
        if ankle_heel > MAX_ANKLE_HEEL_RATIO or heel_toe > MAX_HEEL_TOE_RATIO:
            scores[[heel, toe]] = 0.0
            dropped.append(side)
    return scores, dropped


@lru_cache(maxsize=1)
def _detector() -> PersonDetector:
    return PersonDetector(MODEL_DIR)


@lru_cache(maxsize=1)
def _rtmpose() -> RTMPose:
    return RTMPose(MODEL_DIR)


def get_pose_landmarks(image):
    """Run person detection + RTMPose estimation on one image.

    Returns ``(landmarks, pose_landmarks)``. ``landmarks`` is a
    MediaPipe-style list where the leg slots expected by
    ``analysis.analyze_angles`` are filled (see module docstring);
    ``pose_landmarks`` carries the raw keypoints for drawing. Returns
    ``(None, None)`` when no person is detected.
    """
    detector = _detector()
    rtmpose = _rtmpose()
    boxes = detector.detect(image)
    if not boxes:
        return None, None

    bbox = max(boxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
    keypoints, scores = rtmpose.estimate(image, bbox)
    scores, dropped_feet = drop_implausible_feet(keypoints, scores)

    info = {"keypoints": keypoints, "scores": scores,
            "dropped_feet": dropped_feet}

    landmarks = [None] * 33
    for slot, halpe in _SLOT_TO_HALPE.items():
        x, y = keypoints[halpe]
        landmarks[slot] = SimpleNamespace(
            x=float(x),
            y=float(y),
            visibility=float(scores[halpe]),
        )
    return landmarks, info


def draw_landmarks_on_image(image, pose_landmarks):
    """Draw the detected skeleton on a copy of ``image``."""
    keypoints = pose_landmarks["keypoints"]
    scores = pose_landmarks["scores"]
    image_with_landmarks = image.copy()

    for i, j in _SKELETON:
        if scores[i] < MIN_KEYPOINT_CONFIDENCE or \
                scores[j] < MIN_KEYPOINT_CONFIDENCE:
            continue
        pt1 = tuple(map(int, keypoints[i]))
        pt2 = tuple(map(int, keypoints[j]))
        cv2.line(image_with_landmarks, pt1, pt2, (0, 255, 0), 2)

    for halpe in _SLOT_TO_HALPE.values():
        if scores[halpe] < MIN_KEYPOINT_CONFIDENCE:
            continue
        pt = tuple(map(int, keypoints[halpe]))
        cv2.circle(image_with_landmarks, pt, 5, (0, 0, 255), -1)

    return image_with_landmarks
