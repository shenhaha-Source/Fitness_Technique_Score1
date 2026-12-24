"""深蹲和俯卧撑共用的准备、下压、返回计数逻辑。"""
from dataclasses import dataclass
from math import dist, isfinite

import numpy as np


READY_SECONDS = 1.0
CONFIRM_SECONDS = 0.12
TRACKING_TIMEOUT = 0.8
MIN_CYCLE = 0.5
COOLDOWN = 0.3
MIN_VISIBILITY = 0.5


@dataclass
class Sample:
    angle: float
    height: float  # 图像中髋到踝或肩到腕的垂直距离
    support: tuple
    upright: bool
    confidence: float


def angle_at(a, b, c):
    u, v = a - b, c - b
    length = np.linalg.norm(u) * np.linalg.norm(v)
    if length < 1e-8:
        return None
    return np.degrees(np.arccos(np.clip(np.dot(u, v) / length, -1, 1)))


def measure(world, image, side, squat, aspect):
    # 世界坐标以髋部为原点，不能用于判断人是否在画面中走动。
    indices = (11, 23, 25, 27) if squat else (11, 23, 27, 13, 15)
    points = [world[i + side] for i in indices]
    confidence = min(p.visibility or 0 for p in points)
    if confidence < MIN_VISIBILITY:
        return None
    coords = np.array([(p.x, p.y, p.z) for p in points])
    base = image[indices[-1] + side]
    moving = image[(23 if squat else 11) + side]
    height = base.y - moving.y
    support = (base.x * aspect, base.y)
    if not np.isfinite(coords).all() or not all(map(isfinite, (*support, height))):
        return None
    shoulder, hip = coords[:2]
    if squat:
        angle = angle_at(*coords[1:])
        upright = hip[1] - shoulder[1] > 0.65 * dist(shoulder, hip)
    else:
        ankle, elbow, wrist = coords[2:]
        angle = angle_at(shoulder, elbow, wrist)
        body = angle_at(shoulder, hip, ankle)
        # 允许一定的视角倾斜和屈髋，排除站立摆臂、弯腰和起身。
        if (body is None or body < 135 or
                abs(ankle[1] - shoulder[1]) > 0.58 * dist(shoulder, ankle)):
            return None
        upright = wrist[1] - shoulder[1] > 0.6 * dist(shoulder, wrist)
    if angle is None or height <= 0:
        return None
    return Sample(angle, height, support, upright, confidence)


class MotionCounter:
    def __init__(self, squat):
        self.squat = squat
        self.low, self.high = (135, 155) if squat else (110, 145)
        self.count = 0
        self.pause()

    def pause(self):
        """放弃未完成的动作，保留已完成次数。"""
        self.state = "waiting"
        self.reference = {}
        self.last_seen = None
        self.pending = None
        self.cool_until = 0

    def update(self, world, image, aspect, now):
        if self.last_seen is not None and now - self.last_seen >= TRACKING_TIMEOUT:
            self.pause()
        samples = {}
        if len(world) >= 29 and len(image) >= 29:
            for side in (0, 1):
                sample = measure(world, image, side, self.squat, aspect)
                if sample:
                    samples[side] = sample

        prompt = ("请站直，双脚保持不动，肩到脚踝入镜。" if self.squat else
                  "请侧对镜头，身体伸直，双手撑起，全身入镜。")
        # 短时遮挡时不要把另一侧的支撑点当成原来的位置。
        if self.reference and not (self.reference.keys() & samples.keys()):
            samples.clear()
        if not samples:
            self.pending = None
            if self.state == "waiting" or (not self.squat and len(world) >= 29 and
                                           self._standing(world)):
                self.pause()
            return False, prompt
        self.last_seen = now
        if not self.squat:
            # 尽量沿用准备时清晰的手臂，避免远侧手臂遮挡导致角度跳变。
            side = next(iter(self.reference), None)
            if side not in samples:
                side = max(samples, key=lambda i: samples[i].confidence)
            samples = {side: samples[side]}

        # 只比较同侧的支撑点。按准备时的腿长或臂长缩放容差。
        common = self.reference.keys() & samples.keys()
        tolerance = 0.09 if self.state == "waiting" else 0.17
        if self.reference and any(
                dist(samples[i].support, self.reference[i].support) >
                tolerance * self.reference[i].height for i in common):
            self.pause()
            return True, prompt

        if self.state == "waiting":
            ready = all(s.upright and s.angle >= self.high for s in samples.values())
            if not ready or any(abs(samples[i].height / self.reference[i].height - 1)
                                > 0.10 for i in common):
                self.pause()
                return True, prompt
            if not self.reference:
                self.reference = samples
                self.ready_since = now
            if now - self.ready_since < READY_SECONDS:
                return True, "姿势确认中，请保持稳定 1 秒。"
            self.state = "top"
            self.last_top = now

        # 两条腿均可见时要求同步屈伸。俯卧撑优先采用清晰的一侧。
        side = max(common, key=lambda i: samples[i].confidence)
        ratio = samples[side].height / self.reference[side].height
        angles = [s.angle for s in samples.values()] if self.squat else [samples[side].angle]
        lowering = self.state == "top"
        if lowering:
            if min(angles) >= self.high:
                self.last_top = now
            margin = self.low - max(angles)
            valid = ratio <= (0.94 if self.squat else 0.88)
        else:
            margin = min(angles) - self.high
            # 回升途中可提前累计稳定时间，最终确认仍要求高度和角度同时恢复。
            valid = ratio >= (0.93 if self.squat else 0.86) and samples[side].upright

        # 容许阈值附近的小幅波动，但至少有一帧真正到位。
        # 快速撑起时相邻帧可能只拍到回升途中，仍须有一帧达到 145°。
        tolerance_degrees = 13 if not self.squat and not lowering else 8
        if not valid or margin < -tolerance_degrees:
            self.pending = None
        else:
            if self.pending is None:
                self.pending = now
                self.reached = False
            at_height = lowering or ratio >= (0.95 if self.squat else 0.90)
            self.reached |= bool(margin >= 0 and at_height)
            # 冷却期内可观察下一次下压，但冷却结束前不能确认，避免低帧率漏计。
            if (self.reached and now - self.pending >= CONFIRM_SECONDS
                    and now >= self.cool_until):
                if lowering:
                    self.state = "bottom"
                else:
                    if now - self.last_top >= MIN_CYCLE:
                        self.count += 1
                        self.cool_until = now + COOLDOWN
                    self.state = "top"
                    self.last_top = now
                self.pending = None

        if self.state == "bottom":
            return True, "下蹲已识别，请站起。" if self.squat else "下压已识别，请撑起。"
        return True, "准备就绪，请下蹲。" if self.squat else "准备就绪，请下压。"

    @staticmethod
    def _standing(world):
        for side in (0, 1):
            a, b = world[11 + side], world[27 + side]
            if min(a.visibility or 0, b.visibility or 0) >= MIN_VISIBILITY:
                if b.y - a.y > 0.7 * dist((a.x, a.y, a.z), (b.x, b.y, b.z)):
                    return True
        return False
